"""Each user sends three synchronous predictions within the default 60 RPM budget."""
import os

from dotenv import load_dotenv
from locust import HttpUser, task
from locust.exception import StopUser

load_dotenv(".env")


class Predict(HttpUser):
    tier = "remote" if os.getenv("PROBE_REMOTE") == "1" else "local"
    host = "http://127.0.0.1:8000"

    @task
    def predict(self):
        for _ in range(3):
            with self.client.post(f"/v1/models/demo/{self.tier}-double/predict?sync=true",
                                  headers={"Authorization": "Bearer " + os.environ["API_KEY"]},
                                  json={"inputs": [1, 2, 3]}, catch_response=True, timeout=20) as r:
                if r.status_code != 200 or r.json().get("result") != [2, 4, 6]:
                    r.failure("unexpected result")
        raise StopUser()
