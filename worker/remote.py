"""Run a trusted worker via HTTPS with no database or R2 credentials."""
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

from worker.engine import Engine


def main():
    load_dotenv(".env")
    url = os.environ["CONTROL_URL"].rstrip("/")
    if urlsplit(url).scheme != "https" and url != "http://127.0.0.1:8000":
        raise ValueError("HTTPS required outside loopback")
    headers = {"X-Worker-Secret": os.environ["WORKER_SECRET"],
               "X-Worker-ID": str(uuid.uuid4())}
    engine = Engine(url, headers, cpu=os.getenv("WORKER_CPU") == "1")

    def post(path, body=None):
        response = requests.post(url + "/internal/" + path, headers=headers,
                                 json=body, timeout=10, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise RuntimeError(response.status_code)
        return response

    def heartbeat():
        while True:
            try:
                post("workers/heartbeat")
            except (requests.RequestException, RuntimeError):
                print("Heartbeat failed", flush=True)
            time.sleep(15)

    threading.Thread(target=heartbeat, daemon=True).start()
    while True:
        try:
            jobs = post("jobs/pull?queue=gpu.t4&max_batch=8").json()
            if not jobs:
                time.sleep(.25)
                continue
            batch = [{"job_id": j["job_id"], "lease": j["lease"]} for j in jobs]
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
            time.sleep(2)


if __name__ == "__main__":
    main()
