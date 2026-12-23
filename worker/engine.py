"""Shared runtime for trusted, self-contained ONNX models."""
import gc
import os
import tempfile
from collections import OrderedDict
from pathlib import Path
from statistics import fmean
from uuid import UUID

import numpy as np
import requests


class Engine:
    def __init__(self, url, headers, cpu=False):
        self.url = url
        self.headers = headers
        self.cpu = cpu
        self.sessions = OrderedDict()
        self.root = Path(os.getenv("MODEL_CACHE", Path.home() / ".cache/ml-inference"))
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not cpu:
            import onnxruntime as ort
            import pynvml

            ort.preload_dlls()
            pynvml.nvmlInit()
            device = pynvml.nvmlDeviceGetHandleByIndex(0)
            self.memory = lambda: pynvml.nvmlDeviceGetMemoryInfo(device)

    def download(self, version):
        version = str(UUID(version))
        path = self.root / (version + ".onnx")
        if path.exists():
            return path
        response = requests.get(f"{self.url}/internal/models/{version}",
                                headers=self.headers, timeout=10, allow_redirects=False)
        response.raise_for_status()
        signed = response.json()["model.onnx"]
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temp:
            try:
                with requests.get(signed, stream=True, timeout=20) as download:
                    download.raise_for_status()
                    for block in download.iter_content(1024 * 1024):
                        temp.write(block)
                temp.close()
                os.replace(temp.name, path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return path

    def evict(self, estimate=0):
        while self.sessions:
            if self.cpu:
                if len(self.sessions) < 8:
                    break
            else:
                info = self.memory()
                if info.used + estimate <= info.total * .8:
                    break
            self.sessions.popitem(last=False)
            gc.collect()

    def session(self, job):
        import onnxruntime as ort

        key = job["version_id"] or job["model"]
        if key in self.sessions:
            self.sessions.move_to_end(key)
            return self.sessions[key]
        if key == "demo/digits":
            model = (Path(__file__).resolve().parents[1] / "benchmarks/digits.onnx").read_bytes()
        elif key in ("demo/local-double", "demo/remote-double"):
            from worker.fixture import model_bytes
            model = model_bytes()
        else:
            model = self.download(key).read_bytes()
        self.evict(job.get("vram_mb_estimate", 0) * 1024**2)
        provider = "CPUExecutionProvider" if self.cpu else "CUDAExecutionProvider"
        session = ort.InferenceSession(model, providers=[provider])
        if session.get_providers()[0] != provider:
            raise RuntimeError("requested execution provider unavailable")
        session.disable_fallback()
        print("Loaded", job["model"], provider, flush=True)
        self.sessions[key] = session
        if not self.cpu:
            self.evict()
        return session

    def run(self, jobs):
        if jobs[0]["model"] == "demo/mean":
            return [fmean(job["inputs"]) for job in jobs]
        try:
            session = self.session(jobs[0])
            inputs = np.asarray([j["inputs"] for j in jobs], dtype=np.float32)
            output = session.run(None, {session.get_inputs()[0].name: inputs})[0]
            if len(output) != len(jobs) or not np.isfinite(output).all():
                raise ValueError("invalid model output")
            return output.tolist()
        except Exception:
            self.sessions.clear()
            gc.collect()
            raise
