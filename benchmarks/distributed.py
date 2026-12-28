"""Closed-loop, validated traffic for benchmarks.fleet_probe."""
import asyncio
from collections import Counter
import itertools
import json
import math
import os
from pathlib import Path
import sys
import time

import aiohttp

from benchmarks.stress import benchmark_key

BASE = "http://127.0.0.1:8000/v1/"
REPORT = Path(__file__).with_name("distributed.json")


def summary(samples, duration):
    values = sorted(samples)
    return dict(completed=len(values), elapsed_s=round(duration, 3),
                rps=round(len(values)/duration, 2),
                **{f"p{q}_ms": round(values[math.ceil(q*len(values)/100)-1]*1000, 2)
                   for q in (50, 95, 99, 100)})


async def measure(client, probe, tiers, seconds, chaos=False):
    probe.events.clear()
    seq = itertools.count(1)
    samples = {tier: [] for tier in tiers}
    polled = {}
    errors = Counter()
    start = time.monotonic()

    async def send(tier):
        while time.monotonic()-start < seconds and not errors:
            n = next(seq)
            before = time.monotonic()
            try:
                async with client.post(BASE + f"models/demo/{tier}-double/predict?sync=true",
                                       json={"inputs": [n, -n]}) as response:
                    response.raise_for_status()
                    data = await response.json()
                if response.status == 202:
                    job = data["job_id"]
                    while data.get("status") not in ("completed", "failed"):
                        if time.monotonic()-before > 90:
                            raise TimeoutError()
                        await asyncio.sleep(.2)
                        async with client.get(BASE + "jobs/" + job) as reply:
                            reply.raise_for_status()
                            data = await reply.json()
                    polled[job] = time.monotonic()
                if data.get("status") != "completed" or data.get("result") != [2*n, -2*n]:
                    raise ValueError("incorrect output")
                samples[tier].append(time.monotonic()-before)
            except Exception as exc:
                errors[type(exc).__name__] += 1

    async def interrupt():
        await asyncio.sleep(5)
        probe.arm = True

    tasks = [send(t) for t, count in tiers.items() for _ in range(count)]
    if chaos:
        tasks.append(interrupt())
    await asyncio.gather(*tasks)
    duration = time.monotonic()-start
    if errors:
        raise RuntimeError(dict(errors))
    result = dict(clients=tiers, batch=probe.batch, remote_gpus=probe.gpus if "remote" in tiers else 0,
                  **summary(sum(samples.values(), []), duration), polled=len(polled),
                  remote_batches=dict(Counter(len(items) for _, items in probe.events)),
                  remote_deliveries=dict(Counter(w for w, items in probe.events for _ in items)))
    if seconds > 4 and len(result["remote_deliveries"]) != result["remote_gpus"]:
        raise RuntimeError("Unexpected active worker count")
    if len(tiers) > 1:
        result["tiers"] = {t: summary(v, duration) for t, v in samples.items()}
    if chaos:
        recovered = {job for w, items in probe.events if w != probe.victim
                     for job, attempt in items if attempt == 1 and job in probe.lost}
        if not probe.confirmed or recovered != probe.lost or not recovered <= polled.keys():
            raise RuntimeError("Incomplete failure recovery")
        result.update(killed=True, recovered=len(recovered),
                      recovery_s=round(max(polled[j] for j in recovered)-probe.start, 3))
    print(result, flush=True)
    return result


async def run(probe):
    results = []
    with benchmark_key() as key:
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer "+key},
                                         timeout=aiohttp.ClientTimeout(total=22)) as client:
            for batch in (1, 8):
                probe.batch = batch
                local = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "worker.local",
                    env=dict(os.environ, MAX_BATCH=str(batch), WORKER_CPU="0"))
                try:
                    await measure(client, probe, {"local": 1, "remote": 4}, 4)
                    smoke = await asyncio.create_subprocess_exec(
                        sys.executable, "-m", "locust", "-f", "benchmarks/locustfile.py",
                        "--headless", "-u", "8", "-r", "1000", "-t", "12s", "--only-summary",
                        env=dict(os.environ, PROBE_REMOTE="1", API_KEY=key))
                    if await smoke.wait():
                        raise RuntimeError("Locust smoke failed")
                    plan = [(1, {"remote": 8}), (2, {"remote": 8}),
                            (2, {"local": 16}), (2, {"local": 16, "remote": 8})]
                    if batch == 8:
                        plan.extend([(1, {"remote": 32}), (2, {"remote": 32}),
                                     (2, {"local": 16, "remote": 32})])
                    for gpus, tiers in plan:
                        probe.gpus = gpus
                        await asyncio.sleep(1)
                        if local.returncode is not None:
                            raise RuntimeError("Local worker exited")
                        results.append(await measure(client, probe, tiers, 20))
                        REPORT.write_text(json.dumps(results, indent=2)+"\n")
                finally:
                    if local.returncode is None:
                        local.terminate()
                        await local.wait()
            results.append(await measure(client, probe, {"remote": 32}, 45, True))
            REPORT.write_text(json.dumps(results, indent=2)+"\n")


async def local_comparison():
    """Collect an independent baseline when Kaggle GPUs are unavailable."""
    import redis
    from dotenv import dotenv_values
    from benchmarks.fleet_probe import Probe, require_idle

    require_idle()
    cache = redis.Redis(host="127.0.0.1", password=dotenv_values(".env")["REDIS_PASSWORD"])
    probe = Probe()
    results = []
    with benchmark_key() as key:
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer "+key},
                                         timeout=aiohttp.ClientTimeout(total=22)) as client:
            for size in (1, 8):
                probe.batch = size
                worker = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "worker.local",
                    env=dict(os.environ, MAX_BATCH=str(size), WORKER_CPU="0"))
                try:
                    for seconds in (5, 20):
                        task = asyncio.create_task(measure(client, probe, {"local": 16}, seconds))
                        while not task.done():
                            if cache.exists("remote_workers") or worker.returncode is not None:
                                task.cancel()
                                raise RuntimeError("Worker fleet changed during local test")
                            await asyncio.sleep(.25)
                        result = await task
                    results.append(result)
                finally:
                    if worker.returncode is None:
                        worker.terminate()
                        await worker.wait()
    REPORT.with_name("local_double.json").write_text(json.dumps(results, indent=2)+"\n")


if __name__ == "__main__":
    asyncio.run(local_comparison())
