"""Closed-loop synchronous HTTP benchmark on localhost with a short-lived key."""
import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
import hashlib
import itertools
import json
import math
from pathlib import Path
import secrets
import time

import aiohttp
from dotenv import dotenv_values
import psycopg
import redis

ROOT = Path(__file__).parent
URL = "http://127.0.0.1:8000/v1/models/demo/digits/predict?sync=true"


@contextmanager
def benchmark_key():
    env = dotenv_values(".env")
    if env.get("R2_ENABLED") != "false":
        raise SystemExit("Disable R2 before benchmarking")
    token = secrets.token_hex(32)
    digest = hashlib.sha256(token.encode()).digest()
    cache = redis.Redis(password=env["REDIS_PASSWORD"], host="127.0.0.1")
    cache.ping()
    with psycopg.connect(env["DATABASE_URL"], autocommit=True) as db:
        with db.transaction():
            uid, = db.execute("INSERT INTO users(email,password_hash) VALUES (%s,'!') RETURNING id",
                              (f"benchmark-{secrets.token_hex(12)}@localhost",)).fetchone()
            kid, = db.execute("""INSERT INTO api_keys(user_id,key_hash,rate_limit_rpm)
                                 VALUES (%s,%s,120000) RETURNING id""", (uid, digest)).fetchone()
        try:
            yield token
        finally:
            try:
                with db.transaction():
                    db.execute("DELETE FROM api_keys WHERE id=%s", (kid,))
                    db.execute("DELETE FROM users WHERE id=%s", (uid,))
            finally:
                cache.delete("auth:"+digest.hex(), "rpm:"+str(kid))


def matches(data, expected):
    actual = data.get("result")
    return (data.get("status") == "completed" and isinstance(actual, list)
            and len(actual) == len(expected)
            and all(math.isclose(a, b, rel_tol=.002, abs_tol=.0002)
                    for a, b in zip(actual, expected)))


async def measure(session, cases, clients, seconds):
    latencies, errors = [], Counter()
    start = time.perf_counter()
    stream = itertools.cycle(cases)

    async def send():
        while time.perf_counter() - start < seconds:
            payload, expected = next(stream)
            before = time.perf_counter()
            try:
                async with session.post(URL, data=payload, allow_redirects=False) as r:
                    raw = await r.read()
                    elapsed = (time.perf_counter()-before)*1000
                    if r.status != 200:
                        errors[str(r.status)] += 1
                    elif not matches(json.loads(raw), expected):
                        errors["mismatch"] += 1
                    else:
                        latencies.append(elapsed)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError) as exc:
                errors[type(exc).__name__] += 1
            if sum(errors.values()) >= 10:
                break

    await asyncio.gather(*(send() for _ in range(clients)))
    duration = time.perf_counter() - start
    latencies.sort()
    total = len(latencies)
    result = dict(clients=clients, elapsed_s=round(duration, 3), completed=total,
                  errors=dict(errors), rps=round(total/duration, 2))
    for q in [50, 95, 99, 100]:
        result[f"p{q}_ms"] = round(latencies[math.ceil(q*total/100)-1], 3) if total else None
    return result


async def run(args):
    sample = json.loads((ROOT/"digits_cases.json").read_text())
    if hashlib.sha256((ROOT/"digits.onnx").read_bytes()).hexdigest() != sample["sha256"]:
        raise SystemExit("Model differs from reference fixture")
    cases = [(json.dumps({"inputs": x}).encode(), y)
             for x, y in zip(sample["inputs"], sample["expected"], strict=True)]
    report = dict(model_sha256=sample["sha256"], runs=[])
    with benchmark_key() as key:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=max(args.clients)),
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"Authorization": "Bearer "+key, "Content-Type": "application/json"}
        ) as session:
            for clients in args.clients:
                warmup = await measure(session, cases, clients, 2)
                if warmup["errors"] or not warmup["completed"]:
                    raise SystemExit(f"Warmup failed: {warmup}")
                result = await measure(session, cases, clients, args.seconds)
                print(json.dumps(result), flush=True)
                report["runs"].append(result)
                args.output.write_text(json.dumps(report, indent=2)+"\n")
                if result["errors"]:
                    raise SystemExit("Errors during load test")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--clients", nargs="+", type=int, default=[1, 8, 32, 64])
    parser.add_argument("--seconds", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.seconds <= 300 or not all(1 <= n <= 256 for n in args.clients):
        parser.error("Expected 1–300 seconds and 1–256 clients")
    asyncio.run(run(args))
