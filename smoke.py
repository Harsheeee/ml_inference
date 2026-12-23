"""Submit one demo job and verify its result through the public API."""
import json
import os
import time
from urllib.request import Request, urlopen

from dotenv import load_dotenv


def request(path, data=None):
    req = Request("http://127.0.0.1:8000/v1/" + path, data=data, headers={
        "Authorization": "Bearer " + os.environ["API_KEY"],
        "Content-Type": "application/json",
    })
    with urlopen(req, timeout=10) as response:
        return json.load(response)


if __name__ == "__main__":
    load_dotenv(".env")
    job = request("models/demo/mean/predict", b'{"inputs":[1,2,3]}')
    for _ in range(30):
        result = request("jobs/" + job["job_id"])
        if result["status"] == "completed" and result["result"] == 2:
            print("Demo passed", result)
            break
        if result["status"] not in ("queued", "processing"):
            raise SystemExit(f"Unexpected response {result}")
        time.sleep(0.5)
    else:
        raise SystemExit("Job still queued after 15 seconds. Check the worker.")
