"""Shared runtime for versioned model artifacts."""
import gc
import json
import os
import shutil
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
        self.queue = "gpu.small"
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
        for path in self.root.iterdir():
            if path.suffix == ".bundle" and path.is_dir() and not path.is_symlink():
                try:
                    if str(UUID(path.stem)) == path.stem:
                        entries.append((path.stat().st_mtime_ns, path, sum(f.stat().st_size for f in path.iterdir())))
                except ValueError:
                    pass
                continue
            if path.suffix != ".onnx":
                continue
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
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            total -= size

    def download(self, version, files=None):
        version = str(UUID(version))
        path = self.root / (version + (".bundle" if files else ".onnx"))
        if path.is_symlink():
            raise ValueError("unexpected cache link")
        if path.exists():
            entries = [path / f for f in files] if files else [path]
            if not all(f.is_file() and not f.is_symlink() and f.stat().st_size for f in entries):
                raise ValueError("invalid cache entry")
            os.utime(path)
            return path
        response = requests.get(f"{self.url}/internal/models/{version}",
                                headers=self.headers, timeout=10, allow_redirects=False)
        response.raise_for_status()
        urls = response.json()
        total = 0
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            staging = Path(temp) / "artifacts"
            staging.mkdir()
            for name in files or ("model.onnx",):
                if Path(name).name != name or name in ("", ".", ".."):
                    raise ValueError("invalid filename")
                with requests.get(urls[name], stream=True, timeout=20, allow_redirects=False) as download:
                    download.raise_for_status()
                    if download.status_code != 200:
                        raise ValueError("unexpected storage response")
                    with (staging / name).open("xb") as output:
                        for block in download.iter_content(1024 * 1024):
                            total += len(block)
                            if total > self.disk_limit:
                                raise ValueError("model exceeds disk budget")
                            output.write(block)
                        if not output.tell():
                            raise ValueError("empty model download")
            self.prune(total)
            os.replace(staging if files else staging / "model.onnx", path)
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
        key = job["version_id"] or job["model"]
        if key in self.sessions:
            self.sessions.move_to_end(key)
            return self.sessions[key]
        framework = job.get("framework", "onnx")
        if framework != "onnx":
            from worker.backends import LOADERS, files
            load = LOADERS[framework]
            kind = job.get("input_kind")
            folder = self.download(key, files(framework, kind))
            self.evict(job.get("vram_mb_estimate", 0) * 1024**2)
            session = load(folder, self.cpu, kind)
            self.sessions[key] = session
            if not self.cpu:
                self.evict()
            return session
        import onnxruntime as ort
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
        if not jobs:
            raise ValueError("empty batch")

        def signature(job):
            return (job["model"], job.get("version_id"), job.get("framework", "onnx"),
                    job.get("input_kind"), len(job.get("inputs") or []))

        expected = signature(jobs[0])
        if any(signature(job) != expected for job in jobs[1:]):
            raise ValueError("incompatible batch")
        if jobs[0]["model"] == "demo/mean":
            return [fmean(job["inputs"]) for job in jobs]
        try:
            session = self.session(jobs[0])
            framework = jobs[0].get("framework", "onnx")
            inputs = ([j["payload"] for j in jobs] if jobs[0].get("input_kind") else
                      np.asarray([j["inputs"] for j in jobs], dtype=np.float32))
            if framework != "onnx":
                output = session(inputs)
                if isinstance(output, np.ndarray):
                    output = output.tolist()
                if not isinstance(output, list) or len(output) != len(jobs) or any(x is None for x in output):
                    raise ValueError("invalid model output")
                json.dumps(output, allow_nan=False)
                return output
            output = session.run(None, {session.get_inputs()[0].name: inputs})[0]
            if len(output) != len(jobs) or not np.isfinite(output).all():
                raise ValueError("invalid model output")
            return output.tolist()
        except Exception:
            self.sessions.clear()
            gc.collect()
            raise
