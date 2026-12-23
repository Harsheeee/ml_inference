# Distributed ML inference

The Go API runs on loopback port 8000. RabbitMQ routes requests to a local Python worker or to an authenticated HTTPS worker. Redis holds job state, results, leases and buffered metrics. Prisma Postgres stores users, hashed keys, model versions and job history. Cloudflare R2 holds model files.

## Setup

Use Go 1.25+, Python 3.12, Docker Compose and an NVIDIA driver compatible with the installed CUDA libraries. Run from the repository root.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-cuda.txt
go mod download
# Only on first setup, if .env is absent
python init_env.py
```

Set DATABASE_URL in `.env` to a direct TLS Postgres URL. Leave R2_ENABLED=false for development. Keep all credentials private. The initializer refuses to overwrite an existing file. A CPU worker can use `requirements.txt` and `WORKER_CPU=1`.

```bash
docker compose up -d --wait
python check_cloud.py
python provision.py
go run ./cmd/api
```

Provisioning creates the schema in an empty public database and registers the SHA-256 digest of `API_KEY`. Run it once per account. For another account, generate a random token in a separate variable in .env and use `python provision.py --email alice@example.org --key-name ALICE_KEY --rpm 60`. Provisioning an existing key updates its rate. Cached key status can take five minutes to refresh.

In another terminal, start the local worker with `.venv/bin/python -m worker.local`. In a third terminal run `.venv/bin/python smoke.py` to verify the built-in arithmetic demo. Stop processes with Ctrl+C and use `docker compose down` to retain data volumes. The management UI is at http://127.0.0.1:15672.

## Model uploads and predictions

**R2 is disabled by default.** The built-in demo/local-double and demo/remote-double generate the ONNX model in memory. Smoke tests, benchmarks, and the chaos test require no R2 calls. Registered models already in the local disk cache can still run. Cache misses cannot obtain new download URLs while R2 is disabled.

### Optional storage access

Only enable storage if you accept usage-based billing. Use bucket-scoped read/write credentials, an S3 endpoint without the bucket name, and Standard storage. Setting R2_ENABLED=true and restarting the API allows uploads, finalization and signing. The cloud check then sends a HeadBucket request. Each invocation of [register_fixture.py](register_fixture.py) adds another version. Each file uses a PUT, HEAD, COPY and staging DELETE. Workers download on cache misses. Turning storage off and restarting prevents new signed URLs. Existing links may remain valid for up to ten minutes.

[Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/) includes 10 GB-month, one million Class A operations and ten million Class B operations per month for Standard storage. The switch cannot cap account-wide usage, remove stored objects or prevent charges from other clients. Avoid Infrequent Access for free-tier use.

### API reference

Use bearer authentication on all public routes.

| Request | Behavior |
| --- | --- |
| POST /v1/models | Accept slug, framework, hardware_tier, filenames, task_type, vram_mb_estimate and is_public. Return a version ID and 10-minute PUT URLs. |
| POST /v1/models/{id}/finalize | Check uploaded files, copy them to the version prefix, mark ready and invalidate cached routing. |
| GET /v1/models | List up to 100 visible ready models. Pass the last slug as the after query parameter for another page. |
| POST /v1/models/{owner}/{slug}/predict | Submit 1–4096 numbers as inputs. Return HTTP 202 and a job ID. Add ?sync=true to wait up to 15 seconds. |
| GET /v1/jobs/{id} | Poll with an API key belonging to the submitting user. Results expire after five minutes. |

```bash
.venv/bin/python - <<'PY'
from smoke import request, load_dotenv
load_dotenv(".env")
print(request("models/demo/local-double/predict?sync=true", b'{"inputs":[1,3]}'))
PY
```

The expected result is [2, 6]. The default prediction limit is 60 per minute per key. At 1,000 queued messages the API also returns HTTP 429 with Retry-After. Metrics flush every 30 seconds or at 50 jobs. Built-in demos have no version and skip database logging.

## Remote workers

Start a temporary tunnel with `.venv/bin/cloudflared tunnel --url http://127.0.0.1:8000`. This exposes the authenticated API publicly. Stop it after testing. Open [remote_worker.ipynb](remote_worker.ipynb) in Kaggle or Colab with GPU and Internet enabled. Supply the HTTPS URL and WORKER_SECRET at the prompts. Keep the full .env on the laptop. Regenerate the notebook with `.venv/bin/python -m worker.notebook` after worker changes.

For a laptop-only test, run `CONTROL_URL=http://127.0.0.1:8000 .venv/bin/python -m worker.remote` and predict with demo/remote-double. The worker sends heartbeats every 15 seconds, pulls batches of up to eight jobs and posts results with unique lease tokens. After 30 seconds an expired lease becomes eligible for recovery. The sweeper checks every five seconds. After three retries a failed job enters inference.dlq.

## Verification and benchmarks

```bash
docker compose config --quiet
go test -race ./...
go vet ./...
.venv/bin/python -m unittest discover
.venv/bin/python -m pip check
```

For the live backpressure test, stop the local consumer, ensure gpu.small is empty and run `LIVE_BROKER_TEST=1 go test -count=1 ./internal/broker`. Restart the worker to drain the single demo job. With gpu.t4 empty and all remote workers stopped, run `.venv/bin/python benchmarks/chaos.py`. This deliberately creates one failed record and one dead letter. Use development services only.

### Sustained CUDA stress test

Use the repository root with the local API and one RTX 2050 worker. The worker defaults to MAX_BATCH=8 and BATCH_WINDOW_MS=3. Restart the worker after regenerating weights to clear the session cache.

```bash
.venv/bin/python -m pip install -r requirements-benchmark.txt
OPENBLAS_NUM_THREADS=1 .venv/bin/python benchmarks/prepare.py
.venv/bin/python benchmarks/stress.py --clients 1 8 32 64 128 --seconds 20 --output /tmp/stress.json
.venv/bin/python benchmarks/stress.py --clients 8 --seconds 60 --output /tmp/sustained.json
```

Preparation trains a 64→128→64→10 multilayer perceptron on scikit-learn's digits data and exports a self-contained ONNX file. POST /v1/models/demo/digits/predict accepts a flattened 8×8 image with 64 pixels divided by 16. The reference classifier achieved 97.8% test accuracy on 360 images. The optional preparation flag `--r2-roundtrip` explicitly authorizes a separate Standard PUT, GET and DELETE of a temporary object up to 1 MB, even with the API's R2 switch off. Omit this flag for entirely local weights.

Run the load client only against development services. It creates a temporary Postgres account and 120,000 RPM key and removes both on normal exit or a handled error. It needs working Postgres and Redis access. Your regular key keeps its configured limit. The benchmark rejects an enabled R2 setting in .env. The digits route reads local weights, with no R2 access or per-job SQL writes. Redis retains results for five minutes and ownership records for a day.

The client uses persistent localhost HTTP connections with one request outstanding per client, two seconds of warm-up per level and no think time. The measured duration includes draining the last requests. Throughput counts successful predictions per elapsed second. Nearest-rank percentiles cover submission through response body receipt, including authentication, queuing and inference. Every response must return HTTP 200 and match all ten reference probabilities within numerical tolerance. Failures stop the run. The client shares the laptop with the API and worker.

| Clients | Completed | Errors | Predictions/s | p50 ms | p95 ms | p99 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1,878 | 0 | 93.8 | 10.5 | 12.7 | 15.5 |
| 8 | 11,060 | 0 | 552.6 | 14.1 | 23.5 | 30.8 |
| 32 | 12,064 | 0 | 602.1 | 46.1 | 99.9 | 131.9 |
| 64 | 16,324 | 0 | 813.7 | 71.5 | 125.6 | 199.3 |
| 128 | 12,823 | 0 | 635.8 | 174.9 | 364.4 | 404.1 |

The 60-second follow-ups completed 30,844 predictions at [eight clients](benchmarks/sustained.json) and 44,637 at [64 clients](benchmarks/sustained64.json), with zero errors. Eight clients sustained 514 predictions/s at 25.4 ms p95 and 34.7 ms p99. At 64 clients, throughput reached 743 predictions/s with 146.0 ms p95 and 197.6 ms p99.

The [20-second runs](benchmarks/stress.json) peaked at 64 clients. Increasing concurrency to 128 increased p95 and reduced throughput. The [10-second baseline](benchmarks/baseline.json) at 32 clients measured 459.7 predictions/s and 128.0 ms p95 before concurrent publisher confirmations, shared Redis subscriptions, batched result writes and the shorter local batching window. Single-machine results vary with host load and model size.

For the shorter Locust smoke test, use `.venv/bin/locust -f benchmarks/locustfile.py --headless -u 8 -r 1000 -t 3s --only-summary`. It sends 24 predictions to demo/local-double with the normal key. A separate recovery test reclaimed eight interrupted HTTP leases, rejected stale completions and dead-lettered an exhausted job.

### Live Cloudflare R2 benchmark

These optional tests contact R2 directly even while the ordinary API has R2_ENABLED=false. Keep that setting disabled. Stop the local consumer, leave the API running and use an idle development queue. Prepare the digits fixture first. Start the normal worker again after the tests.

```bash
.venv/bin/python -m unittest benchmarks.test_r2_stress
.venv/bin/python -m benchmarks.r2_stress
.venv/bin/python -m benchmarks.r2_stress --extended
```

Each invocation uploads one temporary Standard object up to 100 KB, compares every download to the original bytes and attempts to delete the object on exit. Each invocation has its own operation counters, enforced before SDK transmission. The default run permits 301 GETs, the extended run 3,000 GETs. Both permit one PUT and one DELETE each. There are no automatic retries. These per-run controls do not account for other applications or previous billing activity.

The [default report](benchmarks/r2_results.json) includes direct reads, single-item predictions with a fresh download and ONNX session per job, and two 20-second cached runs after a single cache fill. The [extended report](benchmarks/r2_extended.json) warms the connection pool with two reads per thread before measuring 1,024 reads per level. It also exercises dynamic batching with one fresh download per batch of up to eight predictions. All prediction timings include synchronous loopback HTTP, Redis, RabbitMQ and local RTX 2050 execution. The temporary worker uses boto3 for the test object in place of the registry's signed download URL. The first uncached prediction includes GPU initialization. Read percentiles include the full response body. Results depend on object size and network conditions.

## Operating limits

- Run one control plane and use trusted uploaders and workers. Each worker secret grants access to all ready model downloads. ONNX sessions run on the host without isolation.
- Use a self-contained model.onnx with one dynamic-batch float32 matrix input and a numeric first output with the same batch dimension. The worker consumes only model.onnx. Sidecar files are stored. The disk cache defaults to ~/.cache/ml-inference and requires manual pruning.
- GPU eviction uses device 0 memory and model estimates with an 80% target. This is a soft limit. Size models to fit the device and finish remote downloads plus inference within a lease.
- RabbitMQ delivery is at least once. A crash between publishing and acknowledgment can duplicate work. Restart the API and workers after broker connection loss. Clean up abandoned staging uploads in R2.
