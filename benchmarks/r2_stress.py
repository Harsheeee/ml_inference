"""Run with python -m benchmarks.r2_stress on an idle local development stack."""
import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import tempfile
import threading
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import boto3
from botocore.config import Config
from dotenv import load_dotenv
import pika

from benchmarks.stress import ROOT, URL, benchmark_key, matches, measure
from worker import local
from worker.engine import Engine

CAP = {"PUT": 1, "GET": 301, "DELETE": 1}
EXTENDED_CAP = {"PUT": 1, "GET": 3000, "DELETE": 1}


class Budget:
    def __init__(self, limits):
        self.limits = limits
        self.used = Counter()
        self.lock = threading.Lock()

    def before_send(self, request, **kwargs):
        with self.lock:
            method = request.method
            if self.used[method] >= self.limits.get(method, 0):
                raise RuntimeError("R2 operation budget exhausted")
            self.used[method] += 1


def stats(times):
    ordered = sorted(times)
    return {f"p{q}_ms": round(ordered[math.ceil(len(times)*q/100)-1], 2)
            for q in (50, 95, 99, 100)}


def summary(times, start, clients):
    seconds = perf_counter()-start
    return dict(clients=clients, completed=len(times), elapsed_s=round(seconds, 3),
                rps=round(len(times)/seconds, 2), **stats(times))


def record(report, tag, value):
    report[tag] = value
    filename = "r2_extended.json" if report["limits"] == EXTENDED_CAP else "r2_results.json"
    (ROOT/filename).write_text(json.dumps(report, indent=2)+"\n")
    print(tag, value, flush=True)


def check_queue():
    creds = pika.PlainCredentials(os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"])
    conn = pika.BlockingConnection(pika.ConnectionParameters("127.0.0.1", credentials=creds))
    try:
        q = conn.channel().queue_declare("gpu.small", passive=True).method
        if q.consumer_count or q.message_count:
            raise SystemExit("Stop local workers and drain gpu.small before running")
    finally:
        conn.close()


class TestEngine(Engine):
    """Substitute the temporary R2 object for the digits fixture only."""
    def __init__(self, fetch, root):
        super().__init__("http://127.0.0.1:8000",
                         {"X-Worker-Secret": os.environ["WORKER_SECRET"], "X-Worker-ID": "local"})
        self.file = Path(root)/"digits.onnx"
        self.fetch = fetch
        self.reads = []
        self.version = str(uuid4())
        self.cold = True

    def download(self, version):
        if version != self.version:
            return super().download(version)
        data, ms = self.fetch()
        self.reads.append(ms)
        self.file.write_bytes(data)
        return self.file

    def session(self, job):
        if job["model"] != "demo/digits":
            return super().session(job)
        if self.cold:
            self.sessions.pop(self.version, None)
        return super().session(dict(job, version_id=self.version))


@contextmanager
def consumer(engine, size):
    stop = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(local.consume, engine, size, 3, stop)
        try:
            yield
        finally:
            stop.set()
            running.result(timeout=10)


async def predict(session, cases, clients, count):
    stream = iter(itertools.islice(itertools.cycle(cases), count))
    timings = []

    async def send():
        for payload, expected in stream:
            start = perf_counter()
            async with session.post(URL, data=payload, allow_redirects=False) as response:
                body = await response.read()
                elapsed = (perf_counter()-start)*1000
                if response.status != 200 or not matches(json.loads(body), expected):
                    raise RuntimeError("Prediction failed validation")
                timings.append(elapsed)

    start = perf_counter()
    await asyncio.gather(*(send() for _ in range(clients)))
    return summary(timings, start, clients)


async def run(extended=False):
    load_dotenv(".env")
    check_queue()
    weights = (ROOT/"digits.onnx").read_bytes()
    sample = json.loads((ROOT/"digits_cases.json").read_text())
    endpoint = os.environ["R2_ENDPOINT"]
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname.endswith(".r2.cloudflarestorage.com"):
        raise SystemExit("Expected a Cloudflare R2 HTTPS endpoint")
    if len(weights) > 100_000 or hashlib.sha256(weights).hexdigest() != sample["sha256"]:
        raise SystemExit("Unexpected model size or digest")
    cases = [(json.dumps({"inputs": x}).encode(), y)
             for x, y in zip(sample["inputs"], sample["expected"], strict=True)]
    client = boto3.client("s3", endpoint_url=endpoint, region_name="auto",
                          aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                          config=Config(max_pool_connections=16, connect_timeout=5, read_timeout=10,
                                        retries={"total_max_attempts": 1}))
    budget = Budget(EXTENDED_CAP if extended else CAP)
    from r2_budget import reserve
    reserve(os.environ, 1, budget.limits["GET"])
    client.meta.events.register("before-send.s3", budget.before_send)
    obj = dict(Bucket=os.environ["R2_BUCKET"], Key=f"benchmark/{uuid4()}.onnx")
    report = dict(model_bytes=len(weights), sha256=sample["sha256"], limits=budget.limits)

    def fetch():
        start = perf_counter()
        with client.get_object(**obj)["Body"] as body:
            data = body.read(len(weights)+1)
        elapsed = (perf_counter()-start)*1000
        if data != weights:
            raise ValueError("R2 bytes differ from local model")
        return data, elapsed

    with benchmark_key() as token, tempfile.TemporaryDirectory() as root:
        engine = TestEngine(fetch, root)
        start = perf_counter()
        try:
            client.put_object(**obj, Body=weights, StorageClass="STANDARD")
            record(report, "put_ms", round((perf_counter()-start)*1000, 2))
            reads = [(8, 1024), (16, 1024)] if extended else [(1, 32), (8, 64), (16, 104)]
            for clients, count in reads:
                with ThreadPoolExecutor(clients) as pool:
                    if extended:
                        list(pool.map(lambda _: fetch()[1], range(clients*2)))
                    start = perf_counter()
                    times = list(pool.map(lambda _: fetch()[1], range(count)))
                    record(report, f"get_{clients}", summary(times, start, clients))
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                    headers={"Authorization": "Bearer "+token, "Content-Type": "application/json"}) as session:
                if extended:
                    # Bypass the ONNX session cache once per dynamic batch.
                    with consumer(engine, 8):
                        await predict(session, cases, 8, 16)
                        offset = len(engine.reads)
                        result = await predict(session, cases, 8, 800)
                        reads = engine.reads[offset:]
                        if not 100 <= len(reads) <= 800:
                            raise RuntimeError("Unexpected batch count")
                        result["get_count"] = len(reads)
                        result["get_latency"] = stats(reads)
                        record(report, "batch_cold_8", result)
                    return
                with consumer(engine, 1):
                    for clients, count in [(1, 32), (4, 68)]:
                        before = len(engine.reads)
                        result = await predict(session, cases, clients, count)
                        reads = engine.reads[before:]
                        if len(reads) != count:
                            raise RuntimeError("Expected one GET per prediction")
                        result["get_latency"] = stats(reads)
                        record(report, f"cold_{clients}", result)
                engine.cold = False
                engine.sessions.clear()
                with consumer(engine, 8):
                    record(report, "cache_fill", await predict(session, cases, 1, 1))
                    for clients in [8, 64]:
                        warm = await measure(session, cases, clients, 2)
                        if warm["errors"]:
                            raise RuntimeError("Warmup failed")
                        result = await measure(session, cases, clients, 20)
                        record(report, f"cached_{clients}", result)
                        if result["errors"] or len(engine.reads) != 101:
                            raise RuntimeError("Cached inference failed")
        finally:
            try:
                client.delete_object(**obj)
                report["deleted"] = True
            finally:
                record(report, "operations", dict(budget.used))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--extended", action="store_true",
                        help="Warm connections and measure one load per batch, max 3000 GETs")
    asyncio.run(run(parser.parse_args().extended))
