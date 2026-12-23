"""Publish a tiny dynamic-batch ONNX model to the configured registry."""
import argparse

import requests
from dotenv import dotenv_values
from worker.fixture import model_bytes


def register(tier):
    if dotenv_values(".env").get("R2_ENABLED") != "true":
        raise SystemExit("R2 disabled. Use demo/local-double or demo/remote-double.")
    root = "http://127.0.0.1:8000/v1/models"
    headers = {"Authorization": "Bearer " + dotenv_values(".env")["API_KEY"]}
    slug = "demo/double-" + tier.split(".")[1]
    response = requests.post(root, headers=headers, json={
        "slug": slug, "framework": "onnx", "hardware_tier": tier,
        "filenames": ["model.onnx"], "task_type": "regression", "vram_mb_estimate": 32,
    }, timeout=15)
    if response.status_code != 201:
        raise SystemExit(f"Registration failed {response.status_code}: {response.text[:60]}")
    version = response.json()
    try:
        upload = requests.put(version["uploads"]["model.onnx"], data=model_bytes(), timeout=20)
        upload.raise_for_status()
    except requests.RequestException:
        raise SystemExit("Upload failed") from None
    response = requests.post(f"{root}/{version['id']}/finalize", headers=headers, timeout=45)
    if response.status_code != 200:
        raise SystemExit(f"Finalize failed {response.status_code}: {response.text[:60]}")
    print(slug, "ready, version", version["version"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tier", choices=["gpu.small", "gpu.t4"], default="gpu.small")
    register(parser.parse_args().tier)
