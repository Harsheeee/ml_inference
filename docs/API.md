# Inference API guide

Discover a model’s inputs, retrieve a prediction or publish your own model. This guide covers the public API. The worker relay and monitoring service use separate interfaces.

[Sign up](#accounts-and-sign-in) · [First prediction](#first-prediction) · [Endpoints](#endpoints) · [Python client](#python-client) · [Publish a model](#publish-a-model) · [Analytics](#owner-analytics) · [Errors](#errors-and-retries)

Import [openapi.yaml](openapi.yaml) into Postman or Swagger Editor to explore the request and response schemas. Set your server URL and bearer token in your client. Keep credentials out of shared collections.

## Accounts and sign-in

Use the operator's HTTPS base URL ending in `/v1`. For local development, use `http://127.0.0.1:8000/v1`. Existing API key holders can skip to [First prediction](#first-prediction). Operator-provisioned accounts remain key-only. A signup or reset request cannot claim one.

### Register and verify your email

Use Bash, curl and jq. The commands read passwords and codes interactively. Run them in the same terminal. Choose a password of at least 12 characters and at most 256 UTF-8 bytes.

```bash
BASE_URL=http://127.0.0.1:8000/v1
post_auth() {
  curl -fsS -H 'Content-Type: application/json' --data-binary @- "$BASE_URL/auth/$1"
}
read -rp 'Email: ' email
read -rsp 'Password: ' password; echo
credentials() {
  printf '%s' "$password" | jq -Rs --arg email "$email" '{email:$email,password:.}'
}
credentials | post_auth register
```

HTTP 202 means the request was accepted. Eligible addresses receive an eight-digit one-time code valid for 10 minutes. Send it as a string to preserve leading zeros, together with the same email and original password. If it expires, repeat registration. A 503 may mean the operator has not configured email delivery.

```bash
read -rsp 'Verification code: ' code; echo
printf '%s' "$password" | jq -Rs --arg email "$email" --arg otp "$code" '{email:$email,otp:$otp,password:.}' | post_auth verify-email
unset code
```

Successful verification returns HTTP 204 with an empty body. Now sign in.

```bash
session=$(credentials | post_auth login)
unset password
access=$(jq -er '.access_token' <<<"$session")
account() {
  curl -fsS -H "Authorization: Bearer $access" -H 'Content-Type: application/json' "$@"
}
account "$BASE_URL/users/me"
account -X PATCH "$BASE_URL/users/me" -d '{"display_name":"Alice"}'
```

Login returns `access_token`, `refresh_token`, `token_type` (`Bearer`) and `expires_in` (seconds). Use the access token for interactive requests. The profile includes `id`, `email`, `display_name`, `created_at` and `account_rpm`. Only the display name can be changed, up to 80 characters.

### Create an application key

```bash
created=$(account "$BASE_URL/api-keys" -d '{"name":"prediction-service"}')
key_id=$(jq -er '.id' <<<"$created")
API_KEY=$(jq -er '.api_key' <<<"$created")
unset created
account "$BASE_URL/api-keys" | jq .
```

Save the secret in your application's private `.env` as `API_KEY` or use a secret manager. It is returned **only once**. The list shows `id`, `name`, `created_at`, `rate_limit_rpm` and `is_active`. Key names must contain 1–80 characters. New accounts share 60 prediction submissions per minute across all sessions and keys. Model visibility, ownership and job access follow the account.

### Refresh, sign out and revoke keys

Access tokens last up to 15 minutes. Refresh before expiry or after a 401. Each successful refresh replaces both tokens and immediately invalidates the previous pair. Serialize refresh requests. Sign in again seven days after login.

```bash
next=$(jq '{refresh_token}' <<<"$session" | post_auth refresh) && session=$next
access=$(jq -er '.access_token' <<<"$session")
unset next
```

To revoke an application key, use `account -X DELETE "$BASE_URL/api-keys/$key_id"`. To end the current login session, use `account -X POST "$BASE_URL/auth/logout"` and clear `session` and `access`. Both operations return 204. API keys remain active until revoked, including after logout and password reset.

### Recover a password

Send `{"email":"alice@example.org"}` to `POST /auth/forgot-password`. The server returns 202 regardless of account existence. Verified accounts receive an eight-digit reset code. Within 10 minutes, send `{"email":"alice@example.org","otp":"01234567","password":"<new password>"}` to `POST /auth/reset-password`. HTTP 204 ends all login sessions and invalidates outstanding reset codes. Sign in again and review the account's API keys.

### Account endpoints

Send JSON bodies up to 8 KiB. The first six routes need no Authorization header. All other account routes require an access JWT. API keys cannot change accounts or manage keys.

| Method and path under `/v1` | Body fields | Success |
| --- | --- | --- |
| POST `/auth/register` | email, password | 202 · Request accepted |
| POST `/auth/verify-email` | email, otp, password | 204 · Account verified |
| POST `/auth/login` | email, password | 200 · Token pair |
| POST `/auth/refresh` | refresh_token | 200 · Replacement pair |
| POST `/auth/forgot-password` | email | 202 · Request accepted |
| POST `/auth/reset-password` | email, otp, password | 204 · Password changed |
| POST `/auth/logout` | None | 204 · Session ended |
| GET `/users/me` | None | 200 · Profile |
| PATCH `/users/me` | display_name | 200 · Updated profile |
| POST `/api-keys` | name | 201 · Metadata and secret |
| GET `/api-keys` | None | 200 · Metadata array |
| DELETE `/api-keys/{id}` | None | 204 · Revoked |

Invalid or expired codes return 400. Five incorrect attempts invalidate a code. Requesting a new code replaces the previous one for that email and purpose. The API never returns the code in its response. Invalid credentials and expired session tokens return 401. Login allows five attempts per email per minute. Follow `Retry-After` on 429.

## First prediction

Use your new key or a key supplied by the operator. Use HTTPS outside localhost. For a local installation, follow [Setup](../README.md#setup), provision the key and start the API and a local worker. The worker can run on CPU with `WORKER_CPU=1 .venv/bin/python -m worker.local`. The example needs no model upload or R2 access.

These Bash examples use curl and jq. Replace the local URL with your operator's URL ending in `/v1` if needed. From the repository root, the following snippet loads only `API_KEY` from your private, untracked `.env`. If you're using a hosted API without a repository checkout, replace the `API_KEY=...` line with `read -rs -p 'API key: ' API_KEY` and enter your key at the prompt.

```bash
BASE_URL=http://127.0.0.1:8000/v1
API_KEY=$(.venv/bin/python -c 'from dotenv import dotenv_values; print(dotenv_values(".env")["API_KEY"])')
api() {
  curl --silent --show-error --fail-with-body --max-time 60 \
    -H "Authorization: Bearer $API_KEY" -H 'Content-Type: application/json' "$@"
}
api "$BASE_URL/models/demo/local-double/predict?sync=true" -d '{"inputs":[1,3]}'
```

A successful HTTP 200 response looks like this.

```json
{"status":"completed","result":[2,6]}
```

**If you receive HTTP 202, keep the job ID.** The server accepted the request. Poll that job instead of submitting the same prediction again.

## Endpoints

All paths below start at `/v1`. Every model and job request requires `Authorization: Bearer <API_KEY>` or `Authorization: Bearer <access_token>`, including requests to public models. Send JSON bodies with `Content-Type: application/json`. A model named `alice/double` uses `alice` for `{owner}` and `double` for `{slug}`. Keep the slash between them.

| Method | Path | Success |
| --- | --- | --- |
| GET | `/models` | 200 · Latest visible ready versions |
| GET | `/models/{owner}/{slug}/schema` | 200 · Current input format and example request |
| POST | `/models/{owner}/{slug}/predict` | 202 · Accepted, or 200 · Result available |
| GET | `/jobs/{job_id}` | 200 · Current job state |
| POST | `/models` | 201 · New version and upload URLs |
| POST | `/models/{version_id}/finalize` | 200 · Version ready |
| GET | `/models/{owner}/{slug}/analytics` | 200 · Summary |
| GET | `/models/{owner}/{slug}/analytics/timeseries` | 200 · Time buckets |
| GET | `/models/{owner}/{slug}/analytics/versions` | 200 · Per-version metrics |

### Find a model

```bash
api "$BASE_URL/models" | jq .
api "$BASE_URL/models" --get --data-urlencode 'after=alice/double' | jq .
```

The response is an array of up to 100 registered models ordered by slug. It includes public models and your private ones. For the next page, pass the last full slug as `after`. Stop when fewer than 100 entries return. The `id` identifies a version.

```json
[{"slug":"alice/double","id":"ba7387b5-355f-4114-988e-3a96c9ff21ee","version":1,"hardware_tier":"gpu.small","framework":"onnx","task_type":"regression","is_public":false}]
```

Built-in demos are callable directly and are omitted from the list.

| Model | Input and output | Requires |
| --- | --- | --- |
| `demo/mean` | `[1,2,3]` → `2` | Local worker |
| `demo/local-double` | `[1,3]` → `[2,6]` | Local worker |
| `demo/cpu-double` | `[1,3]` → `[2,6]` | [Remote CPU worker](aws-cpu-design.md) |
| `demo/remote-double` | `[1,3]` → `[2,6]` | Online T4 worker |
| `demo/digits` | 64 normalized pixel values → classifier output | Local worker and [prepared fixture](../README.md#sustained-cuda-stress-test) |

### Discover the request format

Fetch the input format first. The schema endpoint enforces the same visibility as prediction and makes no R2 requests.

```bash
model="$BASE_URL/models/demo/local-double"
schema=$(api "$model/schema")
jq . <<<"$schema"
api "$model/predict?sync=true" -d "$(jq -c .example <<<"$schema")"
```

### Submit and track a prediction

For [named inputs](model-inputs.md), supply exactly the declared fields under `inputs` in any order. Fields with defaults may be omitted. Without a schema, send one flat array of 1–4,096 finite float32-compatible numbers matching the configured width. Requests are limited to 64 KiB. The API selects the latest ready version.

```bash
job=$(api "$BASE_URL/models/demo/mean/predict" -d '{"inputs":[1,2,3]}' | jq -er '.job_id')
api "$BASE_URL/jobs/$job"
```

By default submission returns HTTP 202 with a 32-character hexadecimal ID, for example `{"job_id":"0123456789abcdef0123456789abcdef"}`. Adding `?sync=true` waits up to 15 seconds. Both modes can return 202. Use a client timeout longer than 15 seconds for synchronous calls.

| Job response | Client action |
| --- | --- |
| `{"status":"queued"}` | Wait and poll again. Check that a worker is available if this persists. |
| `{"status":"processing"}` | Wait and poll again. A retry may return the job to the queue. |
| `{"status":"completed","result":2}` | Save the result. Its shape depends on the model. |
| `{"status":"failed"}` | Stop polling and report the job ID to the operator. |

Check the JSON status even on HTTP 200. Only the submitting account can read a job. Save terminal results within five minutes. A missing, expired or inaccessible job returns 404.

### Try the remote CPU queue

Start the [loopback worker](../README.md#try-the-cpu-queue-locally) or coordinate an [EC2 session](aws-cpu-design.md) with the operator. Reuse the Bash `api` helper from [First prediction](#first-prediction). Submit once and repeat only the GET while the status is queued or processing.

```bash
job=$(api "$BASE_URL/models/demo/cpu-double/predict" -d '{"inputs":[3,-7,0.5]}' | jq -er '.job_id')
api "$BASE_URL/jobs/$job"
```

Expect `{"status":"completed","result":[6,-14,1]}`. No upload is needed. A 202 confirms acceptance even if EC2 is still booting. With offline queueing enabled, the job can remain queued until a CPU worker connects. Submitting a job never launches EC2 by itself. With online admission enabled, an offline tier returns 429.

## Python client

Install `requests` and `python-dotenv` in your virtual environment. Run this example from the directory containing `.env`. Set `BASE_URL` there for a hosted deployment. The example handles both submission modes and stops polling after one minute.

```python
import time
import requests
from dotenv import dotenv_values

config = dotenv_values(".env")
base = config.get("BASE_URL", "http://127.0.0.1:8000/v1").rstrip("/")
with requests.Session() as client:
    client.headers["Authorization"] = "Bearer " + config["API_KEY"]
    response = client.post(f"{base}/models/demo/mean/predict",
                           json={"inputs": [1, 2, 3]}, timeout=25)
    response.raise_for_status()
    data = response.json()
    if response.status_code == 202:
        job_id = data["job_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            time.sleep(1)
            response = client.get(f"{base}/jobs/{job_id}", timeout=5)
            response.raise_for_status()
            data = response.json()
            if data["status"] in ("completed", "failed"):
                break
        else:
            raise TimeoutError(f"Resume polling job {job_id}")
    if data["status"] != "completed":
        raise RuntimeError("Prediction failed")
    print(data["result"])  # 2
```

## Publish a model

Publishing requires operator-enabled R2 storage and consumes storage operations. Only use trusted models. For ONNX, prepare a self-contained `model.onnx` with one float32 matrix input shaped `[batch, features]` and a numeric first output with the same dynamic batch dimension. See [supported model files](model-inputs.md#supported-model-files) for each runtime. Finalization checks uploaded files, so run a prediction to confirm compatibility.

### 1. Create a version

Choose a unique slug. This example assumes a two-feature model running locally. Change the metadata to match your model.

```bash
version=$(api "$BASE_URL/models" -d '{
  "slug":"alice/double",
  "framework":"onnx",
  "hardware_tier":"gpu.small",
  "filenames":["model.onnx"],
  "task_type":"regression",
  "input_width":2,
  "vram_mb_estimate":32,
  "is_public":false
}')
```

The 201 response contains a version UUID in `id`, an integer `version` and an `uploads` object mapping each filename to a signed PUT URL. Keep these URLs private. The registration body has a 64 KiB limit.

| Field | Rules |
| --- | --- |
| `slug` | Required. Two slash-separated parts, each 1–63 lowercase letters, digits or hyphens. Start each part with a letter or digit. Built-in names are reserved. |
| `framework` | Required. Choose `onnx`, `sklearn`, `xgboost`, `pytorch`, `transformers` or `llamacpp`. |
| `hardware_tier` | Required. Use `cpu.local` for local CPU, `gpu.small` for local GPU, `cpu.remote` for remote CPU or `gpu.t4` for remote GPU. |
| `filenames` | Required. Include the files for the selected framework. Up to 16 unique names of 1–96 ASCII characters. Start with a letter or digit, then use letters, digits, dots, underscores or hyphens. |
| `task_type` | Optional string describing the task. Defaults to an empty string. |
| `input_schema` | Ordered [fields with examples](model-inputs.md). Required for Transformers and llama.cpp. |
| `input_width` | Optional. Default 0 allows variable widths. Values 1–4,096 enforce an exact length. |
| `vram_mb_estimate` | Optional. Estimated GPU memory in MB, 0–16,384. Defaults to 0. |
| `is_public` | Optional. Defaults to false. True allows other authenticated accounts to predict. |

To publish another version, repeat registration with the same account, slug, tier, task type, width and visibility. Each successful registration creates a new version.

### 2. Upload every file

Use the signed URLs within ten minutes. Send raw bytes directly to storage. **Never send your platform bearer key to the storage URL.** Repeat for every declared file and check each PUT succeeds before continuing.

```bash
upload=$(jq -er '.uploads["model.onnx"]' <<<"$version")
curl --fail --silent --show-error --upload-file model.onnx "$upload"
```

### 3. Finalize and test

```bash
id=$(jq -er '.id' <<<"$version")
api -X POST "$BASE_URL/models/$id/finalize"
api "$BASE_URL/models/alice/double/predict?sync=true" -d '{"inputs":[1,3]}'
```

Finalization takes no body and returns `{"status":"ready"}`. Only the owner can finalize an uploading version. If a request times out, check the model list before repeating it.

### Fix an invalid prediction

For the [delivery example](model-inputs.md#publish-named-inputs), sending a zero package count returns HTTP 400.

```json
{"error":"invalid inputs: inputs.packages must be >= 1","schema":"/v1/models/alice/delivery/schema"}
```

Fetch the schema path from the server root, correct the field and resubmit. The path already includes `/v1`. The server also rejects duplicate keys in the prediction body, including equivalent escaped names. Malformed requests may return plain text. Validation failures produce no job ID. A private model returns 404 to other accounts.

## Owner analytics

Replace `alice/double` with a registered model you own. Analytics remain private even for public models. Built-in demos have no analytics.

```bash
report="$BASE_URL/models/alice/double/analytics"
api "$report?window=7d" | jq '.summary'
api "$report/timeseries?window=7d" | jq '.series[] | {start,total,p95_ms}'
api "$report/versions?window=7d" | jq '.versions[] | {version,total,failed}'
```

Use one `window` parameter. Choose `1h` (one-minute buckets), `24h` (default, hourly), `7d` (six-hourly) or `30d` (daily). Each response includes `model`, `window`, inclusive UTC `start` and exclusive UTC `end`.

- The summary adds `version_count` and `summary`.
- The time series adds `bucket_seconds` and chronological `series` entries with a bucket `start`, including empty buckets.
- The version view adds `versions` entries with a numeric `version`, including archived and unused versions.

Each statistics object has the following shape.

```json
{
  "total": 3600, "successful": 3564, "failed": 36,
  "requests_per_second": 1, "success_percent": 99,
  "avg_ms": 25, "p50_ms": 20, "p95_ms": 52, "p99_ms": 93,
  "last_completed_at": "2026-01-01T12:59:58Z"
}
```

Counts include all callers' persisted terminal jobs by completion time. Retries count once. Latency includes queueing, retries and execution for both outcomes. For example, a p95 of 52 ms means roughly 95% of jobs finished within 52 ms. Rates average over the full window or bucket. Empty periods have zero counts and rate, with null percentages, latencies and last completion. Allow about a minute for persistence and caching.

## Errors and retries

Errors usually have plain-text bodies. Check the HTTP status before parsing JSON.

| HTTP | What to do |
| --- | --- |
| 400 | Check field names, numeric inputs, model width, body size or analytics window. |
| 401 | Check the `Bearer ` prefix and ask the operator to verify the key. |
| 404 | Check the path, ownership, version state and job expiry. Private resources are hidden from other accounts. |
| 405 | Use the method listed in the endpoint table. |
| 409 | Check conflicting registration metadata or missing and empty uploads. |
| 429 | Prediction limits, queue pressure or offline-worker checks can trigger this. Honor `Retry-After` in seconds. For a monthly storage budget error, stop and contact the operator. |
| 500, 502, 503 | Check service availability. A disabled R2 integration returns 503 for registration and finalization. Retry reads with bounded backoff. |

Provisioned keys default to 60 predictions per minute per key. Self-service accounts also have a shared account limit. There is no client idempotency key. Repeating a POST after a network timeout may duplicate work. Keep any returned job ID and poll it first.
