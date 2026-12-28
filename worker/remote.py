"""Run a trusted worker via HTTPS with no database or R2 credentials."""
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

from worker.engine import Engine


def validate_origin(url):
    parsed = urlsplit(url)
    if url == "http://127.0.0.1:8000":
        return
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment or "\\" in url):
        raise ValueError("Expected an HTTPS origin without a path or credentials")


def preflight(engine):
    sample = {"version_id": "", "model": "demo/remote-double", "inputs": [2, 4]}
    if engine.run([sample]) != [[4, 8]]:
        raise RuntimeError("Worker self-test returned an unexpected result")


def main():
    load_dotenv(".env")
    url = os.environ["CONTROL_URL"].rstrip("/")
    validate_origin(url)
    minutes = int(os.getenv("WORKER_MINUTES", "0"))
    deadline = time.monotonic() + 60 * minutes if minutes else None
    tier = os.getenv("WORKER_TIER", "gpu.t4")
    if tier not in ("gpu.t4", "cpu.remote"):
        raise ValueError("Invalid remote worker tier")
    headers = {"X-Worker-Tier": tier, "X-Worker-Secret": os.environ["WORKER_SECRET"],
               "X-Worker-ID": str(uuid.uuid4())}
    engine = Engine(url, headers, cpu=tier == "cpu.remote" or os.getenv("WORKER_CPU") == "1")

    preflight(engine)
    sessions = threading.local()

    def post(path, body=None):
        if not hasattr(sessions, "client"):
            sessions.client = requests.Session()
        response = sessions.client.post(url + "/internal/" + path, headers=headers,
                                 json=body, timeout=10, allow_redirects=False)
        if response.status_code in (401, 403):
            raise SystemExit("Worker authentication rejected. Check WORKER_SECRET.")
        if not 200 <= response.status_code < 300:
            raise RuntimeError(response.status_code)
        return response

    for attempt in range(5):
        try:
            post("workers/heartbeat", engine.stats())
            print("Worker online", headers["X-Worker-ID"], flush=True)
            break
        except (requests.RequestException, RuntimeError):
            if attempt == 4:
                raise SystemExit("Control plane unreachable. Check Internet and tunnel URL.") from None
            time.sleep(2 ** attempt)

    active = []

    def renew():
        while True:
            time.sleep(8)
            leases = active.copy()
            if leases:
                try:
                    post("jobs/renew", leases)
                except (requests.RequestException, RuntimeError):
                    print("Lease renewal failed", flush=True)

    threading.Thread(target=renew, daemon=True).start()

    def heartbeat():
        while True:
            time.sleep(15)
            try:
                post("workers/heartbeat", engine.stats())
            except (requests.RequestException, RuntimeError):
                print("Heartbeat failed", flush=True)

    threading.Thread(target=heartbeat, daemon=True).start()
    failures = 0
    while deadline is None or time.monotonic() < deadline:
        try:
            jobs = post(f"jobs/pull?queue={tier}&max_batch=8").json()
            failures = 0
            if not jobs:
                time.sleep(.25)
                continue
            batch = [{"job_id": j["job_id"], "lease": j["lease"]} for j in jobs]
            active[:] = [item.copy() for item in batch]
            try:
                for item, result in zip(batch, engine.run(jobs), strict=True):
                    item["result"] = result
            except Exception as exc:
                print("Inference failed", type(exc).__name__, flush=True)
                for item in batch:
                    item["failed"] = True
            post("jobs/complete", batch)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            print("Bridge error", type(exc).__name__, flush=True)
            failures += 1
            if deadline and failures >= 8:
                raise SystemExit("Tunnel unavailable. Restart with a verified origin.") from None
            time.sleep(min(15, 2 ** min(failures, 4)))
        finally:
            active.clear()


if __name__ == "__main__":
    main()
