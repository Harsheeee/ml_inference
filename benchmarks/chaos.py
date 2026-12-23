"""Exclusive integration test. Use an idle gpu.t4 queue with no active workers."""
import multiprocessing
import os
import time

import pika
import requests
from dotenv import load_dotenv

URL = "http://127.0.0.1:8000"
load_dotenv(".env")
USER = {"Authorization": "Bearer " + os.environ["API_KEY"]}
WORKER = {"X-Worker-ID": "test", "X-Worker-Secret": os.environ["WORKER_SECRET"]}


def submit():
    response = requests.post(URL + "/v1/models/demo/remote-double/predict",
                             headers=USER, json={"inputs": [2, 4]}, timeout=10)
    response.raise_for_status()
    return response.json()["job_id"]


def pull():
    response = requests.post(URL + "/internal/jobs/pull?queue=gpu.t4&max_batch=8",
                             headers=WORKER, timeout=5)
    response.raise_for_status()
    return response.json()


def complete(jobs, failed=False):
    batch = [{"job_id": job["job_id"], "lease": job["lease"],
              "failed": failed, "result": [4, 8]} for job in jobs]
    return requests.post(URL + "/internal/jobs/complete", headers=WORKER, json=batch, timeout=5)


def status(job_id):
    return requests.get(URL + "/v1/jobs/" + job_id, headers=USER, timeout=5).json()["status"]


def collect_eight():
    # The 25 ms window can split a burst into several valid batches.
    jobs = []
    until = time.monotonic() + 5
    while len(jobs) < 8 and time.monotonic() < until:
        batch = pull()
        jobs.extend(batch)
        if not batch:
            time.sleep(.05)
    assert len(jobs) == 8, f"expected eight deliveries, got {len(jobs)}"
    return jobs


def hang(pipe):
    pipe.send(collect_eight())
    time.sleep(90)


def run():
    creds = pika.PlainCredentials(os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"])
    connection = pika.BlockingConnection(pika.ConnectionParameters("127.0.0.1", credentials=creds))
    ch = connection.channel()
    depth = lambda q: ch.queue_declare(q, passive=True).method.message_count
    assert depth("gpu.t4") == 0
    before = depth("inference.dlq")
    ids = {submit() for _ in range(8)}
    receiver, sender = multiprocessing.Pipe(False)
    worker = multiprocessing.Process(target=hang, args=(sender,))
    worker.start()
    try:
        assert receiver.poll(10)
        original = receiver.recv()
        assert {j["job_id"] for j in original} == ids
    finally:
        worker.kill()
        worker.join()
    start = time.monotonic()
    while depth("gpu.t4") < len(ids) and time.monotonic() - start < 42:
        time.sleep(.5)
    recovered = collect_eight()
    assert {j["job_id"] for j in recovered} == ids
    assert complete(original).status_code == 409
    assert complete(recovered).status_code == 204
    assert all(status(i) == "completed" for i in ids)
    print("Recovered 8/8 after", round(time.monotonic()-start, 1), "seconds, rejected stale batch")
    bad = submit()
    for attempt in range(4):
        batch = pull()
        assert batch[0]["job_id"] == bad and batch[0]["attempt"] == attempt
        assert complete(batch, failed=True).status_code == 204
    assert depth("inference.dlq") == before+1 and status(bad) == "failed"
    print("Three retries, one dead letter")
    connection.close()


if __name__ == "__main__":
    run()
