# AWS and R2 functional test

On 29 December 2026, all seven synthetic model configurations passed both stages. The local API returned 14 correct predictions and rejected seven invalid requests before queueing. A temporary EC2 environment reproduced all 14 predictions and verified the SHA-256 digests of 12 artifacts.

## What ran

1. **Local API with live R2.** An isolated Go API used disposable PostgreSQL, Redis and RabbitMQ services. The test registered a named schema for each model, uploaded and finalized its files in R2, read the schema back, and checked validation and routing. The local CPU worker processed each model twice. Numeric cases also exercised defaults.
2. **EC2 replay with live R2.** A single On-Demand `c7i-flex.large` in Mumbai ran the same engine and adapters with a temporary dependency bundle. It replayed the normalized jobs using short-lived signed URLs. For each model it compared the first and cached predictions with the local result and verified every downloaded file.

The EC2 replay bypassed the HTTPS relay and enrollment. The [standard EC2 worker](../docs/aws-cpu-design.md) still serves ONNX only. Cloudflare Quick Tunnel DNS failures prevented a full remote API benchmark.

## Observed EC2 timings

| Synthetic model | Files verified | First call (ms) | Cached call (ms) |
| --- | ---: | ---: | ---: |
| ONNX double | 1 | 1,067.58 | 0.049 |
| scikit-learn regression | 1 | 6,296.53 | 0.141 |
| XGBoost | 1 | 1,091.29 | 0.139 |
| PyTorch linear | 2 | 1,290.10 | 0.046 |
| DistilBERT text | 3 | 6,710.95 | 0.602 |
| ViT image | 3 | 455.70 | 1.089 |
| llama.cpp GGUF | 1 | 262.29 | 13.612 |

Each column has one observation per model. The first call includes R2 downloads, any remaining imports, model initialization and prediction. The second reuses the session. Models ran in table order in one process, so later cases could reuse imported libraries. These measurements exclude API, queue and provisioning time. They cannot establish throughput, tail latency or relative framework performance.

## Cleanup and budget

Launch through termination took 107.3 seconds. Cleanup confirmed zero project instances, volumes and schedules, destroyed the supporting Terraform resources and verified that all 25 temporary R2 keys were absent. The project reserved 30 Class A and 80 Class B operations as a conservative allowance. These reservations do not measure account-wide usage or final charges.

See the [raw results](aws_r2_smoke.json), [separate ONNX engine benchmark](aws_cpu_engine.md) and [offline testing instructions](../docs/testing.md).
