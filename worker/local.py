"""Native AMQP worker. Start the API before consuming."""
import json
import os
import re
import time
from collections import defaultdict

from dotenv import load_dotenv

from worker.engine import Engine


def worker_id(job):
    tier = job.get("tier", "gpu.small")
    framework = job.get("framework", "onnx")
    if framework == "onnx":
        return "local" if tier == "gpu.small" else tier
    return f"{tier}.{framework}"


def store_result(pipe, job, result=None, failed=False):
    job_id = job["job_id"]
    status = "failed" if failed else "completed"
    data = {"status": status}
    if not failed:
        data["result"] = result
    raw = json.dumps(data, allow_nan=False)
    pipe.set(f"done:{job_id}", 1, ex=86400)
    pipe.set(f"job:{job_id}", raw, ex=300)
    pipe.set(f"result:{job_id}", raw, ex=300)
    pipe.publish(f"result:{job_id}", raw)
    if job.get("version_id"):
        pipe.rpush("metrics", json.dumps({
            "id": job_id, "version": job["version_id"], "user_id": job["user_id"],
            "created": job["created_ms"], "finished": int(time.time()*1000),
            "worker": worker_id(job), "status": status,
        }))


def reject(channel, tag, cache, job):
    with cache.pipeline() as pipe:
        store_result(pipe, job, failed=True)
        pipe.execute()
    channel.basic_reject(delivery_tag=tag, requeue=False)


def process_batch(channel, deliveries, cache, engine):
    import pika

    groups = defaultdict(list)
    seen = set()
    for method, body in deliveries:
        try:
            job = json.loads(body)
            if (not isinstance(job, dict) or not isinstance(job.get("job_id"), str)
                    or not re.fullmatch("[0-9a-f]{32}", job["job_id"])
                    or not isinstance(job.get("model"), str)
                    or type(job.get("attempt", 0)) is not int
                    or not 0 <= job.get("attempt", 0) <= 3
                    or not isinstance(job.get("version_id", ""), str)
                    or (job.get("version_id") and (not isinstance(job.get("user_id"), str)
                        or type(job.get("created_ms")) is not int))):
                raise ValueError
        except (ValueError, TypeError):
            channel.basic_reject(delivery_tag=method.delivery_tag, requeue=False)
            continue
        job_id = job["job_id"]
        if job_id in seen or cache.exists("done:" + job_id) == 1:
            channel.basic_ack(delivery_tag=method.delivery_tag)
            continue
        seen.add(job_id)
        inputs = job.get("inputs")
        if job.get("input_kind") in ("text", "image") and job.get("version_id"):
            payload = job.get("payload")
            if not isinstance(payload, str) or not 1 <= len(payload) <= 60000:
                reject(channel, method.delivery_tag, cache, job)
                continue
            groups[job["version_id"], job["input_kind"]].append((method.delivery_tag, job))
            continue
        if (not isinstance(inputs, list) or not 1 <= len(inputs) <= 4096
                or any(type(x) not in (int, float) or not abs(x) <= 3.4028235e38 for x in inputs)
                or (job.get("model") not in ("demo/mean", "demo/local-double", "demo/digits") and not job.get("version_id"))):
            reject(channel, method.delivery_tag, cache, job)
            continue
        groups[job.get("version_id") or job["model"], len(inputs)].append((method.delivery_tag, job))

    for items in groups.values():
        with cache.pipeline() as pipe:
            for _, job in items:
                pipe.set("job:" + job["job_id"], '{"status":"processing"}', ex=86400)
            pipe.execute()
        try:
            results = engine.run([job for _, job in items])
        except Exception as exc:
            print("Inference failed", type(exc).__name__, flush=True)
            for tag, job in items:
                if job.get("attempt", 0) >= 3:
                    reject(channel, tag, cache, job)
                    continue
                job["attempt"] = job.get("attempt", 0) + 1
                cache.set("job:" + job["job_id"], '{"status":"queued"}', ex=86400)
                channel.basic_publish("inference.exchange", "infer." + engine.queue, json.dumps(job),
                                      pika.BasicProperties(delivery_mode=2, priority=job["attempt"]),
                                      mandatory=True)
                channel.basic_ack(delivery_tag=tag)
            continue
        # Commit the complete batch before acknowledging any delivery.
        with cache.pipeline() as pipe:
            for (_, job), result in zip(items, results, strict=True):
                store_result(pipe, job, result)
            pipe.execute()
        for tag, _ in items:
            channel.basic_ack(delivery_tag=tag)


def main():
    load_dotenv(".env")
    size = int(os.getenv("MAX_BATCH", "8"))
    window_ms = int(os.getenv("BATCH_WINDOW_MS", "3"))
    if not 1 <= window_ms <= 100:
        raise ValueError("BATCH_WINDOW_MS must be 1-100")
    if not 1 <= size <= 8:
        raise ValueError("MAX_BATCH must be 1-8")
    framework = os.getenv("WORKER_FRAMEWORK", "onnx")
    tier = os.getenv("WORKER_TIER", "gpu.small" if framework == "onnx" else "cpu.local")
    if tier not in ("cpu.local", "gpu.small"):
        raise ValueError("unsupported local tier")
    engine = Engine("http://127.0.0.1:8000", {
        "X-Worker-Secret": os.environ["WORKER_SECRET"], "X-Worker-ID": "local",
    }, cpu=tier == "cpu.local" or os.getenv("WORKER_CPU") == "1")
    if framework != "onnx":
        from worker.backends import LOADERS
        from importlib import import_module
        if framework not in LOADERS or (tier == "gpu.small" and framework not in ("pytorch", "transformers")):
            raise ValueError("unsupported local runtime")
        for package in {"sklearn": ["skops.io"], "xgboost": ["xgboost"],
                        "pytorch": ["torch", "safetensors.torch"],
                        "transformers": ["torch", "safetensors.torch", "transformers", "PIL"],
                        "llamacpp": ["llama_cpp"]}[framework]:
            import_module(package)
        if tier == "gpu.small" and (engine.cpu or not import_module("torch").cuda.is_available()):
            raise ValueError("CUDA required for GPU runtime")
    engine.queue = tier if framework == "onnx" else tier + "." + framework
    if framework == "llamacpp":
        size = 1
    print("Consuming", engine.queue, flush=True)
    import pika
    import redis

    while True:
        try:
            consume(engine, size, window_ms)
        except (pika.exceptions.AMQPError, redis.RedisError, OSError) as exc:
            print("Worker disconnected", type(exc).__name__, flush=True)
        time.sleep(3)


def consume(engine, size, window_ms, stop=None):
    import pika
    import redis

    cache = redis.Redis(host="127.0.0.1", password=os.environ["REDIS_PASSWORD"])
    cache.ping()
    credentials = pika.PlainCredentials(os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"])
    connection = pika.BlockingConnection(pika.ConnectionParameters("127.0.0.1", credentials=credentials))
    try:
        channel = connection.channel()
        channel.confirm_delivery()
        channel.basic_qos(prefetch_count=size)
        batch = []
        heartbeat = 0
        deadline = 0
        for method, _, body in channel.consume(engine.queue, inactivity_timeout=min(.005, window_ms / 1000)):
            if stop is not None and stop.is_set():
                break
            if time.monotonic() >= heartbeat:
                cache.set("worker:" + ("local" if engine.queue == "gpu.small" else engine.queue),
                          json.dumps(engine.stats()), ex=30)
                heartbeat = time.monotonic() + 10
            if method:
                if not batch:
                    deadline = time.monotonic() + window_ms / 1000
                batch.append((method, body))
            if batch and (len(batch) >= size or time.monotonic() >= deadline):
                process_batch(channel, batch, cache, engine)
                batch = []
    finally:
        if connection.is_open:
            connection.close()


if __name__ == "__main__":
    main()
