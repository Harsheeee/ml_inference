# Distributed ML Inference

Serve ONNX models from a local GPU and remote Kaggle workers through one Go API. Clients can wait for a prediction or poll for a result. Model owners can query usage, latency percentiles and failures by version.

[Setup](#setup) · [API guide](docs/API.md) · [OpenAPI](docs/openapi.yaml) · [Kaggle](#private-kaggle-deployment) · [Monitoring](#run-with-monitoring) · [Tests](#full-isolated-test-suite)

```mermaid
flowchart LR
    Client --> API[Go API]
    API --> MQ[RabbitMQ]
    MQ --> Local[Local Python worker]
    Remote[Kaggle workers] <-->|HTTPS relay| API
    API --> Redis[(Redis)]
    Local --> Redis
    API --> DB[(Postgres)]
    Local --> R2[Optional R2 storage]
    Remote --> R2
    Grafana --> Prometheus --> API
```

The API uses port 8000. RabbitMQ routes jobs by hardware tier. Redis holds leases, short-lived results and buffered metrics. Postgres stores accounts, model versions and job history. The monitoring listener stays separate from the public API.

## Try the tests without cloud credentials

With Go 1.25+, Python 3.12 and Docker installed, run the isolated suite from the repository root. It creates temporary services and needs no GPU or application credentials.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python tests/run.py
```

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

## Self-service accounts

Follow the [account guide](docs/API.md#accounts-and-sign-in) to register, verify an email address, sign in and issue application keys. Existing provisioned keys keep working. Their accounts stay key-only. Keep this service restricted to trusted users because workers execute uploaded models on the host.

New installations get a random `JWT_SECRET` from `init_env.py` and the account schema from `provision.py`. For existing installations, apply [004_accounts.sql](db/004_accounts.sql) and [005_email_otp.sql](db/005_email_otp.sql) in order before updating the API. Generate a unique random secret once if missing.

```bash
.venv/bin/python - <<'PYTHON'
from pathlib import Path
import secrets
from dotenv import dotenv_values
import psycopg

env = dotenv_values(".env")
with psycopg.connect(env["DATABASE_URL"], autocommit=True) as db:
    db.execute(Path("db/004_accounts.sql").read_text())
    db.execute(Path("db/005_email_otp.sql").read_text())
if not env.get("JWT_SECRET"):
    with open(".env", "a") as out:
        out.write("\nJWT_SECRET=" + secrets.token_hex(32) + "\n")
PYTHON
```

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` and `SMTP_FROM` in the private `.env`. Use a verified sender and an SMTP account supporting AUTH PLAIN over STARTTLS (587) or implicit TLS (465). Restart the API after changes. For the monitored stack run `docker compose -f docker-compose.yml -f compose.monitor.yml up -d --build api`. Without mail configuration, signup and forgot-password return 503. Delivery runs asynchronously. Check API logs for failed deliveries and repeat the request if needed.

The API uses Argon2id password hashes, signed access JWTs and database-backed sessions. Refresh tokens and API keys are stored as digests. Email verification and password reset use eight-digit codes stored as keyed digests. Codes expire after 10 minutes or five failed attempts. Authentication limits use Redis and the direct peer IP, so clients behind a shared proxy may share an IP allowance. Use HTTPS for client traffic and avoid logging credentials or request bodies.

## Model uploads and predictions

**R2 is disabled by default.** The built-in demo/local-double and demo/remote-double generate the ONNX model in memory. The smoke test, local benchmarks and chaos test use no R2 calls. The optional live R2 benchmarks contact storage even with this switch off. Registered models already in the local disk cache can still run. Cache misses cannot obtain new download URLs while R2 is disabled.

### Optional storage access

Only enable storage if you accept usage-based billing. Use bucket-scoped read/write credentials, an S3 endpoint without the bucket name, and Standard storage. Setting R2_ENABLED=true and restarting the API allows uploads, finalization and signing. The cloud check then sends a HeadBucket request. Each invocation of [register_fixture.py](register_fixture.py) adds another version. Each file uses a PUT, HEAD, COPY and staging DELETE. Workers download on cache misses. Turning storage off and restarting prevents new signed URLs. Existing links may remain valid for up to ten minutes.

[Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/) includes 10 GB-month, one million Class A operations and ten million Class B operations per month for Standard storage. The switch cannot cap account-wide usage, remove stored objects or prevent charges from other clients. Avoid Infrequent Access for free-tier use.

### API reference

Start with the [API guide](docs/API.md) for runnable curl and Python examples, or import the [OpenAPI specification](docs/openapi.yaml) into your API client.

Use a bearer access token or API key on all model and job routes.

| Request | Behavior |
| --- | --- |
| POST /v1/models | Accept slug, framework, hardware_tier, filenames, task_type, vram_mb_estimate, input_width and is_public. Return a version ID and 10-minute PUT URLs. |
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

### Owner analytics

Use the same bearer key as prediction. Only the registered model owner can read these aggregates, including when the model is public. Missing models and other owners' models return 404. Missing or invalid credentials return 401.

| GET path under `/v1/models/{owner}/{slug}` | Response |
| --- | --- |
| `/analytics` | Summary across all versions and version count |
| `/analytics/timeseries` | Chronological series including empty buckets |
| `/analytics/versions` | Summary for each registered version, including archived and unused versions |

Use `?window=1h`, `24h` (default), `7d` or `30d`. Buckets span one minute, one hour, six hours or one day respectively. Windows roll from the report's UTC start time inclusive to its end time exclusive.

```bash
.venv/bin/python - <<'END'
from smoke import load_dotenv, request
load_dotenv(".env")
print(request("models/demo/double-small/analytics?window=7d"))
END
```

Counts cover persisted completed and failed jobs from all callers by completion time. Retries count once per final job. Built-in demos, pending jobs and rejected requests are excluded. Latencies include queueing, retries and execution for both outcomes. Percentiles use linear interpolation. Rates divide total jobs by seconds in the window or bucket. Empty periods have zero counts and null percentages, latency and last completion. No caller IDs, inputs or outputs are returned.

Allow about a minute for the metrics flush and 30-second owner-specific cache. During database outages the delay can be longer. Existing installations can apply `db/003_analytics.sql` outside a transaction to index completed jobs. Run `LIVE_ANALYTICS_TEST=1 go test -count=1 ./internal/registry -run Analytics` with development Postgres and Redis to verify isolation and aggregates.

## Remote workers

### Private Kaggle deployment

Keep the [monitored Compose stack](#run-with-monitoring) running. Install [cloudflared](https://github.com/cloudflare/cloudflared/releases) for your platform and make it executable at `.venv/bin/cloudflared`. The launcher also uses `curl` for its DNS fallback. Install the CLI in the existing venv with `.venv/bin/python -m pip install -r requirements-kaggle.txt`. Add your Kaggle profile handle as KAGGLE_USERNAME and a [Kaggle API token](https://www.kaggle.com/settings/api) as KAGGLE_API_TOKEN to the laptop's ignored .env.

1. Start with an idle gpu.t4 queue and no other remote workers. Run `.venv/bin/python kaggle_worker.py run`. This creates or updates the private `ml-inference-t4-worker` notebook. Save personal edits separately. Keep this process and the laptop online.
2. The launcher opens a loopback relay and a temporary HTTPS tunnel. It pushes a timed GPU run, waits for a heartbeat and checks one in-memory prediction. Kaggle editor secrets are unnecessary for CLI runs. A private run contains a single-use enrollment code valid for up to 15 minutes. Treat the private notebook as sensitive. The worker exchanges the code over HTTPS for an in-memory token limited to this relay. The relay forwards worker operations and restricts downloads to model versions assigned through its pull route. WORKER_SECRET stays on the laptop.
3. Use `.venv/bin/python kaggle_worker.py status` for Kaggle's run state and `.venv/bin/python kaggle_worker.py check` for a single test against online remote workers. Inspect worker heartbeats and GPU readings in Grafana. A saved notebook alone does not indicate an online worker.
4. Stop the Kaggle session when finished and close the local tunnel with Ctrl+C. This invalidates the relay token. Closing the tunnel alone does not cancel a Kaggle session.

The automatic notebook must start within 15 minutes of packaging. Start a fresh deployment if the tunnel changes or that interval expires. Each visible device (up to two) runs an independent worker with its own GPU, heartbeat, disk cache and CUDA self-test. Workers stop pulling after 30 minutes and finish the current batch. The CLI requests a 50-minute session timeout. Adjust the launch parameters in worker/notebook.py and regenerate with `.venv/bin/python -m worker.notebook` after source changes. Two GPU processes can each download a model on their first cache miss. The default check uses in-memory weights and requires no R2 access.

### Verified Kaggle behavior

A private run on 24 December 2026 registered two T4 workers through the temporary relay. Both completed predictions for the registered demo/double-t4 model while the laptop processed demo/local-double. Six registered predictions succeeded with two Class B reservations and no Class A reservations. Grafana's Prometheus data source reported two remote workers and one local worker. This was a functional check. The earlier benchmark tables describe local hardware.

New Kaggle sessions start with empty caches. With R2_ENABLED=false, use demo/remote-double for verification. Registered models require a cached copy on every eligible worker or temporary storage access. A successful in-memory check alone does not verify a registered model.

### Manual and local operation

Run `.venv/bin/python tunnel.py` for an interactive session or add `--check` to verify HTTPS and close it. The helper checks for an unauthenticated 401, falling back to public DNS and curl with TLS verification if local DNS fails. Only use a current tunnel you control. The tunnel exposes the authenticated API publicly. Upload [remote_worker.ipynb](remote_worker.ipynb) manually or use `.venv/bin/python kaggle_worker.py stage` to save it without running. For interactive Kaggle sessions only, enable GPU and Internet, attach WORKER_SECRET under [Add-ons → Secrets](https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels.md#using-secrets-in-kernels) and paste your current tunnel URL when prompted. Outside Kaggle, the notebook uses a masked secret prompt.

For laptop-only verification, run `CONTROL_URL=http://127.0.0.1:8000 .venv/bin/python -m worker.remote`. The worker sends heartbeats every 15 seconds, pulls up to eight jobs and renews active leases every eight seconds. A lease expires after 30 seconds without renewal or 15 minutes total. The sweeper checks every five seconds. After three retries a failed job enters inference.dlq.

## Run with monitoring

The Compose overlay runs a containerized API instead of the host Go process. Keep the Python worker on the GPU host. Provision the database first. Configure a random GRAFANA_PASSWORD in .env if upgrading an older installation.

```bash
docker compose -f docker-compose.yml -f compose.monitor.yml up -d --build
.venv/bin/python -m worker.local
```

Open [Inference](http://127.0.0.1:3000/d/ml-inference/inference) with username `admin` and GRAFANA_PASSWORD. Grafana applies this initial password when creating its volume. [Prometheus](http://127.0.0.1:9090) scrapes [private metrics](http://127.0.0.1:9108/metrics) every 15 seconds. Only port 8000 belongs on the tunnel. Dashboard request rates and p95 are grouped by HTTP status. A 202 measures submission latency. GPU readings are device-wide samples. Use the same two Compose files with `down` to stop the stack and retain data.

Set REQUIRE_ONLINE_WORKER=true to reject new submissions with 429 and Retry-After when the selected tier lacks a local consumer or recent remote heartbeat. The default preserves offline queues. Jobs remain on their requested hardware tier.

## Operator commands

Run these against an idle development stack. The CLI has direct database privileges. Drain jobs before archiving versions. Rollback restores the target and archives newer ready versions. Archiving preserves objects and history.

```bash
.venv/bin/python manage.py versions alice/example
.venv/bin/python manage.py rollback alice/example 1
.venv/bin/python manage.py restore alice/example 2
.venv/bin/python manage.py archive alice/example 2
```

Permanent deletion is optional. On existing installations apply `db/002_purge.sql` once before the first purge. Drain workers, archive the version and verify its UUID with `versions`. With R2 enabled, `.venv/bin/python manage.py purge alice/example 2 --confirm-id VERSION_UUID` permanently removes the archived version's R2 files and preserves audit history. The version becomes unrestorable before deletion begins. Repeat a failed purge to finish cleanup. Local caches and staging objects are separate.

For rotation, put a fresh random token in .env under a new name. Run `.venv/bin/python manage.py rotate OLD_KEY NEW_KEY` to preserve the account and RPM. Update clients to use NEW_KEY. Use `.venv/bin/python manage.py revoke OLD_KEY` for revocation alone. Both invalidate the old cached digest after commit. A failed invalidation can leave cached permissions active for five minutes.

### Monthly storage guard

Redis stores UTC monthly reservations in `r2:reserved:YYYY-MM` with append-only persistence. Defaults are 10,000 Class A and 100,000 Class B. The guard rejects configurations above 190,000 and 1,900,000 respectively. Lower R2_MONTHLY_A and R2_MONTHLY_B in .env as needed. Restart the API after configuration changes. Missing Redis or invalid limits block storage operations.

Each issued PUT or GET URL counts once. Finalization reserves a HEAD and COPY per file. Utilities reserve planned operations before contacting R2. Reservations include failed attempts and unused URLs. Counters begin at deployment. Reused URLs, lost Redis volumes, older usage, other clients and stored bytes can affect billing independently. Keep R2 disabled when unnecessary.

### Import and input shape

Set optional `input_width` during registration to require a fixed number of values (1–4096) before queueing. Omit it or use 0 for variable width. All versions of a slug share this setting.

Install `requirements-import.txt` in the venv for `.venv/bin/python import_weights.py linear.safetensors model.onnx`. A .gguf source also works. The converter supports one dense layer with finite float16/float32 `weight` shaped [outputs, inputs] and optional `bias`. It refuses to overwrite the destination. Quantized weights, tokenizers and general transformer architectures require separate export support. Register the conversion as ONNX.

## Verification and benchmarks

### Full isolated test suite

Run from the repository root with Docker running. No application credentials are required.

```bash
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python tests/run.py
```

The runner creates disposable Postgres, Redis and RabbitMQ containers on random loopback ports. It runs the migrations, Go tests with race detection, vet, Python unit and integration tests, and offline benchmark checks. The S3 fixture runs on loopback. Tests do not start Kaggle jobs, issue real R2 requests or run load benchmarks. The runner prints statement coverage and removes its containers on exit. Python coverage includes application and operator modules and excludes benchmarks and tests.

For a CUDA-capable installation with requirements-cuda.txt installed, use `TEST_CUDA=1 .venv/bin/python tests/run.py` to include the hardware inference check. The default run uses CPU inference and skips that check. CI uses the default run.

### Individual checks against development services

```bash
docker compose config --quiet
LIVE_REDIS_TEST=1 go test -race ./...
go vet ./...
.venv/bin/python -m unittest discover
.venv/bin/python -m unittest benchmarks.test_r2_stress
LIVE_ADMIN_TEST=1 .venv/bin/python -m unittest test_manage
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

### Distributed CUDA and worker recovery benchmark

Use an exclusive development stack with both queues drained and workers stopped. Wait 30 seconds for old heartbeats to expire. Keep R2 disabled. Install the benchmark and Kaggle requirements, configure the tunnel as described above and run from the repository root.

```bash
.venv/bin/python -m benchmarks.fleet_probe
```

This consumes Kaggle GPU quota. The benchmark permits 30 minutes for one-time enrollment while Kaggle allocates GPUs. The regular worker keeps the 15-minute window. It pushes a separate private notebook named `ml-inference-t4-benchmark`, starts temporary local CUDA workers, and uses the short-lived benchmark key. Only the temporary notebook contains fault injection. The relay can pause one GPU and limit each pull to one or eight jobs. Each batching mode includes a short eight-user Locust check. The timed runs use closed-loop HTTP clients and validate every doubled vector. Requests that return 202 are polled to completion. Latency includes queueing, transport and polling. Percentiles use nearest rank, and throughput includes draining outstanding requests.

The 45-second recovery run interrupts one worker after five seconds of traffic. The supervisor checks for SIGKILL and confirms the interruption with a one-time value from that batch. The test checks that the surviving GPU takes the same job IDs on retry and that the clients receive the correct results. The separate `benchmarks/chaos.py` test exercises retry exhaustion and the dead-letter queue.

#### Local comparison and recovery results

Run `.venv/bin/python -m benchmarks.distributed` under the same idle conditions for a local-only comparison. The [RTX 2050 results](benchmarks/local_double.json) use 16 clients on `demo/local-double`, a five-second warmup per setting and 20 seconds of measured traffic. All 24,267 measured outputs passed validation.

| Maximum batch | Completed | Requests/s | p50 ms | p95 ms | p99 ms |
|---:|---:|---:|---:|---:|---:|
| 1 | 6,833 | 340.82 | 42.90 | 80.00 | 98.79 |
| 8 | 17,434 | 871.19 | 17.08 | 29.39 | 42.69 |

An isolated rehearsal with two CPU worker processes over loopback completed 16,247 requests, including all eight interrupted jobs recovered in 32.43 seconds. The separate lease test rejected stale completions and sent one deliberately exhausted job to the dead-letter queue. Live T4 performance and recovery remain unverified. A successful live run writes `benchmarks/distributed.json`. Check for the final `killed` and `recovered` fields before treating a report as complete.

### Live Cloudflare R2 benchmark

These optional tests contact R2 directly even while the ordinary API has R2_ENABLED=false. Keep that setting disabled. Stop the local consumer, leave the API running and use an idle development queue. Prepare the digits fixture first. Start the normal worker again after the tests.

```bash
.venv/bin/python -m unittest benchmarks.test_r2_stress
.venv/bin/python -m benchmarks.r2_stress
.venv/bin/python -m benchmarks.r2_stress --extended
```

Each invocation uploads one temporary Standard object up to 100 KB, compares every download to the original bytes and attempts to delete the object on exit. Each invocation reserves the entire per-run allowance against the shared monthly budget upfront. Each invocation also has its own operation counters, enforced before SDK transmission. The default run permits 301 GETs, the extended run 3,000 GETs. Both permit one PUT and one DELETE each. There are no automatic retries. These per-run controls do not account for other applications or previous billing activity.

The [default report](benchmarks/r2_results.json) includes direct reads, single-item predictions with a fresh download and ONNX session per job, and two 20-second cached runs after a single cache fill. The [extended report](benchmarks/r2_extended.json) warms the connection pool with two reads per thread before measuring 1,024 reads per level. It also exercises dynamic batching with one fresh download per batch of up to eight predictions. All prediction timings include synchronous loopback HTTP, Redis, RabbitMQ and local RTX 2050 execution. The temporary worker uses boto3 for the test object in place of the registry's signed download URL. The first uncached prediction includes GPU initialization. Read percentiles include the full response body. Results depend on object size and network conditions.

## Operating limits

- Run one control plane and use trusted uploaders and workers. Each worker secret grants access to all ready model downloads. ONNX sessions run on the host without isolation.
- Use a self-contained model.onnx with one dynamic-batch float32 matrix input and a numeric first output with the same batch dimension. The worker consumes only model.onnx. Sidecar files are stored. The disk cache defaults to ~/.cache/ml-inference and prunes old UUID-named ONNX files on insertion according to MODEL_CACHE_MB (4096 by default). Allow additional space for one temporary download.
- GPU eviction uses device 0 memory and model estimates with an 80% target. This is a soft limit. Size models to fit the device and finish remote downloads plus inference within a lease.
- RabbitMQ delivery is at least once. A crash between publishing and acknowledgment can duplicate work. The API reconnects on demand and the local worker retries after three seconds. The local worker suppresses completed redeliveries for 24 hours. Use one local consumer. Clean up abandoned staging uploads in R2.
