"""Exchange a short-lived enrollment code and start the CPU worker."""
import os
import sys

import requests

from worker import remote


def main():
    origin = os.environ["CONTROL_URL"]
    remote.validate_origin(origin)
    response = requests.post(origin + "/enroll", timeout=12, allow_redirects=False,
                             headers={"X-Enrollment-Code": sys.stdin.readline().strip()})
    if response.status_code != 200:
        raise SystemExit("Worker enrollment failed")
    os.environ.update(WORKER_SECRET=response.json()["token"], WORKER_TIER="cpu.remote",
                      WORKER_CPU="1", WORKER_MINUTES="9", MODEL_CACHE_MB="256")
    remote.main()


if __name__ == "__main__":
    main()
