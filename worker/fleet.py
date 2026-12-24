"""Run isolated CUDA worker processes in a notebook, one per visible GPU."""
import os
import subprocess
import sys
import time


def devices():
    rows = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=uuid,name", "--format=csv,noheader"], text=True)
    cards = [row.split(", ", 1) for row in rows.splitlines() if row]
    visible = os.getenv("CUDA_VISIBLE_DEVICES")
    if visible is not None:
        ids = visible.split(",")
        cards = [(uid, name) for i, (uid, name) in enumerate(cards)
                 if str(i) in ids or uid in ids]
    if not cards:
        raise RuntimeError("Enable a GPU accelerator in notebook settings")
    return cards


def launch(url, secret, minutes=30, max_gpus=2):
    if not 1 <= minutes <= 180 or max_gpus not in (1, 2):
        raise ValueError("Expected 1-180 minutes and one or two GPUs")
    if not secret or not url.startswith("https://"):
        raise ValueError("Missing worker secret or HTTPS origin")
    children = []
    try:
        for i, (uid, name) in enumerate(devices()[:max_gpus]):
            print("Starting GPU", i, name, flush=True)
            # CUDA sees one card as device 0. NVML requires the physical UUID.
            env = dict(os.environ, CONTROL_URL=url, WORKER_SECRET=secret,
                       CUDA_VISIBLE_DEVICES=uid, WORKER_GPU_UUID=uid, WORKER_CPU="0",
                       WORKER_MINUTES=str(minutes), MODEL_CACHE=f"/tmp/ml-inference-{uid}")
            children.append(subprocess.Popen([sys.executable, "-u", "-m", "worker.remote"],
                                             env=env))
        while any(child.poll() is None for child in children):
            if any(child.poll() not in (None, 0) for child in children):
                raise RuntimeError("GPU worker exited early. Check CUDA and tunnel readiness.")
            time.sleep(1)
        if any(child.returncode for child in children):
            raise RuntimeError("GPU worker failed")
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
