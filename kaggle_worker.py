"""Stage or launch a private Kaggle notebook and verify an idle remote queue."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time

from dotenv import dotenv_values
import requests

from worker.notebook import build


SLUG = "ml-inference-t4-worker"


def package(folder, username, origin="", ticket=""):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", username):
        raise ValueError("Invalid Kaggle handle")
    if origin and not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", origin):
        raise ValueError("Expected a fresh Quick Tunnel URL")
    metadata = dict(id=f"{username}/{SLUG}", title="ML Inference T4 Worker",
                    code_file="remote_worker.ipynb", language="python", kernel_type="notebook",
                    is_private=True, enable_gpu=True, enable_internet=True)
    build(folder / metadata["code_file"], origin, int(time.time()) + 900 if origin else 0, ticket)
    (folder / "kernel-metadata.json").write_text(json.dumps(metadata))


def cli(env, *args):
    exe = Path(sys.executable).with_name("kaggle")
    if not exe.exists():
        raise SystemExit("Install requirements-kaggle.txt in the virtual environment")
    # Pass the token only to the CLI. No CLI secrets in arguments or uploaded files.
    result = subprocess.run([str(exe), "kernels", *args],
                            env=dict(os.environ, KAGGLE_API_TOKEN=env["KAGGLE_API_TOKEN"]),
                            text=True, capture_output=True, timeout=120)
    output = result.stdout + result.stderr
    if result.returncode or (args[0] == "push" and "successfully" not in output):
        raise SystemExit("Kaggle CLI failed. Check the account token, permissions and GPU quota.")
    message = output.replace(env["KAGGLE_API_TOKEN"], "[redacted]").strip()
    print(message, flush=True)
    return message


def push(env, origin="", ticket=""):
    with tempfile.TemporaryDirectory() as temp:
        package(Path(temp), env["KAGGLE_USERNAME"], origin, ticket)
        flags = ["--timeout", "3000"] if origin else ["--no-run"]
        cli(env, "push", "-p", temp, "--accelerator", "NvidiaTeslaT4", *flags)


@contextmanager
def relay():
    ticket = secrets.token_urlsafe(32)
    proc = subprocess.Popen([sys.executable, "-m", "worker.gateway"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        proc.stdin.write(ticket + "\n")
        proc.stdin.close()
        port = proc.stdout.readline().strip()
        if not port.isdigit():
            raise SystemExit("Worker relay failed to start")
        yield port, ticket
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@contextmanager
def tunnel(port):
    proc = subprocess.Popen([sys.executable, "tunnel.py", "--port", port], stdout=subprocess.PIPE, text=True)
    try:
        for line in proc.stdout:
            if line.startswith("https://"):
                yield line.strip(), proc
                return
        raise SystemExit("Could not establish a verified HTTPS tunnel")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def online():
    response = requests.get("http://127.0.0.1:9108/metrics", timeout=6)
    response.raise_for_status()
    metrics = response.text
    if 'inference_queue_ready{queue="gpu.t4"} 0\n' not in metrics:
        raise SystemExit("Remote queue must be empty for this check")
    match = re.search(r'inference_workers\{tier="gpu.t4"\} (\d+)', metrics)
    if not match:
        raise SystemExit("Worker metrics unavailable")
    return int(match[1])


def check(env):
    if not online():
        raise SystemExit("No remote worker heartbeat yet")
    url = "http://127.0.0.1:8000/v1/"
    headers = {"Authorization": "Bearer " + env["API_KEY"]}
    resp = requests.post(url + "models/demo/remote-double/predict", headers=headers,
                         json={"inputs": [2, 4]}, timeout=10)
    resp.raise_for_status()
    job = resp.json()["job_id"]
    for _ in range(45):
        resp = requests.get(url + "jobs/" + job, headers=headers, timeout=5)
        resp.raise_for_status()
        record = resp.json()
        if record["status"] == "completed" and record.get("result") == [4, 8]:
            print("Remote prediction verified", flush=True)
            return
        if record["status"] not in ("queued", "processing"):
            raise SystemExit("Remote inference failed")
        time.sleep(1)
    raise SystemExit("Prediction still pending after 45 polls")


def wait_for_heartbeat(env, proc):
    deadline = time.monotonic() + 900
    next_status = time.monotonic() + 45
    while not online():
        now = time.monotonic()
        if proc.poll() is not None or now >= deadline:
            raise SystemExit("No worker. Check the Kaggle run logs and attached secret.")
        if now >= next_status:
            next_status = now + 60
            try:
                message = cli(env, "status", env["KAGGLE_USERNAME"] + "/" + SLUG)
            except (SystemExit, subprocess.TimeoutExpired):
                print("Kaggle status unavailable. Still watching for heartbeats.", flush=True)
            else:
                if re.search(r"KernelWorkerStatus\.(ERROR|CANCEL_REQUESTED|CANCEL_ACKNOWLEDGED|COMPLETE)\b",
                             message) and not online():
                    raise SystemExit("Notebook ended before a heartbeat. Check its execution logs.")
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["stage", "run", "status", "check"])
    args = parser.parse_args()
    env = dotenv_values(".env")
    if args.action == "check":
        return check(env)
    for key in ("KAGGLE_USERNAME", "KAGGLE_API_TOKEN"):
        if not env.get(key):
            raise SystemExit(f"Set {key} in .env")
    if args.action == "stage":
        return push(env)
    if args.action == "status":
        return cli(env, "status", env["KAGGLE_USERNAME"] + "/" + SLUG)
    if online():
        raise SystemExit("Wait for previous remote heartbeats to expire before verification")
    with relay() as (port, ticket), tunnel(port) as (url, proc):
        push(env, url, ticket)
        print("Waiting for a remote GPU heartbeat", flush=True)
        wait_for_heartbeat(env, proc)
        check(env)
        print("Tunnel active. Ctrl+C closes the tunnel. Stop the Kaggle session separately.",
              flush=True)
        deadline = time.monotonic() + 3000
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(15)
            response = requests.get("http://127.0.0.1:9108/metrics", timeout=6)
            if 'inference_workers{tier="gpu.t4"} 0\n' in response.text:
                break


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
