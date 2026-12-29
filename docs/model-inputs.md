# Define a model's request format

The owner can attach an ordered `input_schema.fields` list when creating a model version. Order these fields exactly as the training features. Callers can send the keys in any order. Only the latest ready version is served. Keep examples synthetic because every account that can predict can read the schema.

## Publish named inputs

Use the [API guide](API.md#publish-a-model) to register, upload and finalize a version. For a model trained on four columns, save the following JSON as `registration.json` and send it to `POST /v1/models`.

```json
{
  "slug": "alice/delivery",
  "framework": "sklearn",
  "hardware_tier": "cpu.local",
  "task_type": "regression",
  "filenames": ["model.skops"],
  "input_schema": {
    "fields": [
      {"name":"distance","type":"number","description":"Distance in km","minimum":0,"example":4.5},
      {"name":"packages","type":"integer","minimum":1,"maximum":20,"example":2},
      {"name":"service","type":"string","enum":["standard","express"],"example":"express"},
      {"name":"weekend","type":"boolean","default":false,"example":false}
    ]
  }
}
```

Each of the 1–128 fields needs a unique name, type and valid example. Start names with an ASCII letter and use up to 64 letters, digits or underscores. Descriptions are optional and limited to 512 bytes. A non-null default makes a field optional. Explicit nulls, nested values, missing required fields and unknown keys are rejected. Numeric limits are inclusive. Integer values must be exactly representable in float32.

### Create a matching local fixture

With the [optional CPU dependencies](#start-local-workers) installed, generate a small regression model from synthetic data. This step makes no storage requests. Run it in the directory containing `registration.json`.

```python
from pathlib import Path

import numpy as np
import skops.io
from sklearn.linear_model import LinearRegression

# Columns follow the schema order. Express is 1 and standard is 0.
features = np.array([[1,1,0,0], [2,1,0,0], [1,2,0,0], [1,1,1,0], [1,1,0,1]])
cost = [7, 9, 8, 10, 12]
model = LinearRegression().fit(features, cost)
with Path("model.skops").open("xb") as output:
    output.write(skops.io.dumps(model))
```

The next commands use the [authenticated API helper](API.md#first-prediction) and consume R2 operations. Start the scikit-learn worker first. Stop if any step fails.

```bash
(
  set -e
  version=$(api "$BASE_URL/models" --data-binary @registration.json)
  upload=$(jq -er '.uploads["model.skops"]' <<<"$version")
  curl -fsS --upload-file model.skops "$upload"
  id=$(jq -er .id <<<"$version")
  api -X POST "$BASE_URL/models/$id/finalize"
)
```

### Discover and call the model

Use the authenticated `api` helper from the [API guide](API.md#first-prediction).

```bash
model="$BASE_URL/models/alice/delivery"
schema=$(api "$model/schema")
jq '{version_id, framework, required, input_schema, example}' <<<"$schema"
api "$model/predict?sync=true" -d "$(jq -c .example <<<"$schema")"
```

This request also works with that schema.

```json
{"inputs":{"service":"express","packages":2,"distance":4.5}}
```

The worker receives `[4.5,2,1,0]`. The synthetic fixture predicts approximately 18. If the API returns 202, [poll the job ID](API.md#submit-and-track-a-prediction). Enum positions start at zero, booleans become 0 or 1, and the API supplies the default for `weekend`. Train with these encodings. There is no implicit normalization. A value of zero for `packages` returns HTTP 400 with the field name and a link to the schema before queueing.

A version without named fields still takes a numeric array. For variable widths, the discovery endpoint supplies a one-value illustration. Confirm the expected length with the publisher. Fetch the schema again after a version change. A queued job retains its original version and normalized input.

## Supported model files

| Framework | Files | Execution |
| --- | --- | --- |
| `onnx` | `model.onnx` | Self-contained float32 matrix input, numeric first output. All tiers. |
| `sklearn` | `model.skops` | CPU, estimator `predict`. Only types accepted by skops without extra trust. No pickle or joblib. |
| `xgboost` | `model.ubj` | CPU, native Booster predictions. |
| `pytorch` | `model.safetensors`, `config.json` | CPU or CUDA. Use `{"architecture":"linear"}` and a state dict with `weight` and optional `bias`, up to 4096 inputs and outputs. |
| `transformers` | `model.safetensors`, `config.json`, `tokenizer.json` | CPU or CUDA, DistilBERT sequence classification. Tokenizer must include special-token processing. Truncates at the smaller of 512 tokens and the position limit. |
| `transformers` | `model.safetensors`, `config.json`, `preprocessor_config.json` | CPU or CUDA, ViT image classification. |
| `llamacpp` | `model.gguf` | Local CPU generation, one prompt at a time, 1024-token context, up to 128 generated tokens, no streaming. |

For text and image models supply exactly one field, omit `input_width` and set `max_length` from 1 to 60,000 characters. Text generation and text classification accept this example.

```json
{"input_schema":{"fields":[{"name":"review","type":"text","max_length":500,"example":"Arrived early."}]}}
```

For ViT, use type `image` and standard base64 PNG or JPEG without a data URL prefix. Supply a valid example image. Images are limited to four million pixels. Both registration and prediction bodies must fit within 64 KiB. Classifiers return a label and score. Generation returns a string. Upload every listed file using its own signed URL. Finalization checks file presence and size. Run a prediction to check model compatibility.

## Start local workers

Apply [migration 007](../db/007_model_inputs.sql) before restarting the API on existing databases. New installations use `provision.py`. Install the base requirements and any desired optional packages inside your venv. The following example targets CPU inference on Linux.

```bash
.venv/bin/python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/bin/python -m pip install -r requirements-backends.txt
# Optional GGUF support
.venv/bin/python -m pip install llama-cpp-python
WORKER_TIER=cpu.local WORKER_FRAMEWORK=sklearn .venv/bin/python -m worker.local
```

Run one process for each required framework and tier. Set `WORKER_FRAMEWORK` to the registration value. CUDA workers require a CUDA-capable PyTorch installation, `WORKER_TIER=gpu.small` and `WORKER_CPU=0`. Remote tiers remain ONNX-only. An unconfigured local worker continues to consume `gpu.small` for ONNX. Set `REQUIRE_ONLINE_WORKER=true` to reject submissions without a compatible consumer. Keep uploads limited to trusted publishers. Workers run in the host process and model files can consume substantial memory.

To exercise the adapters without R2, install the test and optional dependencies, then run `.venv/bin/python -m unittest -v worker.test_backends`. Missing optional libraries cause skips.
