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
        self.disk_limit = int(os.getenv("MODEL_CACHE_MB", "4096")) * 1024**2
        if self.disk_limit <= 0:
            raise ValueError("MODEL_CACHE_MB must be positive")
        if not cpu:
            import onnxruntime as ort
            import pynvml

            ort.preload_dlls()
            pynvml.nvmlInit()
            gpu_uuid = os.getenv("WORKER_GPU_UUID")
            device = (pynvml.nvmlDeviceGetHandleByUUID(gpu_uuid) if gpu_uuid
                      else pynvml.nvmlDeviceGetHandleByIndex(0))
            self.device = device
            self.memory = lambda: pynvml.nvmlDeviceGetMemoryInfo(device)

    def stats(self):
        if self.cpu:
            return {}
        import pynvml
        try:
            info = self.memory()
            return {"memory": round(info.used * 100 / info.total),
                    "compute": pynvml.nvmlDeviceGetUtilizationRates(self.device).gpu}
        except pynvml.NVMLError:
            return {}

    def prune(self, incoming):
        if incoming > self.disk_limit:
            raise ValueError("model exceeds disk budget")
        entries = []
        for path in self.root.glob("*.onnx"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if str(UUID(path.stem)) != path.stem:
                    continue
            except ValueError:
                continue
            stat = path.stat()
            entries.append((stat.st_mtime_ns, path, stat.st_size))
        total = incoming + sum(entry[2] for entry in entries)
        for _, path, size in sorted(entries):
            if total <= self.disk_limit:
                break
            path.unlink(missing_ok=True)
            total -= size

    def download(self, version):
        version = str(UUID(version))
        path = self.root / (version + ".onnx")
        if path.is_file() and not path.is_symlink() and path.stat().st_size:
            os.utime(path)
            return path
        response = requests.get(f"{self.url}/internal/models/{version}",
                                headers=self.headers, timeout=10, allow_redirects=False)
        response.raise_for_status()
        signed = response.json()["model.onnx"]
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temp:
            try:
                with requests.get(signed, stream=True, timeout=20, allow_redirects=False) as download:
                    download.raise_for_status()
                    if download.status_code != 200:
                        raise ValueError("unexpected storage response")
                    for block in download.iter_content(1024 * 1024):
                        if temp.tell() + len(block) > self.disk_limit:
                            raise ValueError("model exceeds disk budget")
                        temp.write(block)
                if not temp.tell():
                    raise ValueError("empty model download")
                temp.close()
                self.prune(Path(temp.name).stat().st_size)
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
        elif key in ("demo/local-double", "demo/remote-double", "demo/cpu-double"):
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
