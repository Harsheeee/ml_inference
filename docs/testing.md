# Testing model registration and inference

Run commands from the repository root. Use Go 1.25+, Python 3.12 and Docker for the full suite. The [test runner](../tests/run.py) creates disposable PostgreSQL, RabbitMQ and Redis services on random loopback ports. Storage requests go to a local fixture. The remote worker test uses a local TLS relay. No application credentials, live R2 bucket or EC2 instance are needed.

## Run the isolated suite

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python tests/run.py
```

The runner applies every migration, runs Go tests with race detection and vet, reports statement coverage, then runs the offline benchmark unit tests. It removes the containers on exit. Running plain `go test ./...` or Python discovery alone skips integration cases that require this environment.

## Include optional adapters

For a CPU-only PyTorch environment, install these packages before running the suite. Keep a CUDA-enabled PyTorch installation if you already have one. The llama.cpp package may require a compiler and CMake.

```bash
.venv/bin/python -m pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv/bin/python -m pip install -r requirements-backends.txt
.venv/bin/python -m pip install llama-cpp-python
.venv/bin/python -m pip check
OMP_NUM_THREADS=1 HF_HUB_OFFLINE=1 .venv/bin/python -m unittest -v worker.test_backends
```

The tests generate small synthetic models in temporary directories. They exercise scikit-learn, XGBoost, PyTorch, DistilBERT, ViT and GGUF. Review the verbose output for dependency skips. The fixtures exercise CPU inference. They do not measure throughput or accuracy on trained models.

For the ONNX CUDA check, install `requirements-cuda.txt` with a compatible driver and run the suite with the following environment.

```bash
TEST_CUDA=1 OMP_NUM_THREADS=1 HF_HUB_OFFLINE=1 .venv/bin/python tests/run.py
```

## Target a change

| Area | Command | What it checks |
| --- | --- | --- |
| Request format | `go test -cover ./internal/contract` | Required fields, defaults, enum order, numeric limits, text length, image headers and file manifests |
| HTTP parsing | `go test ./internal/api` | Duplicate keys, invalid JSON, request size and status codes |
| Runtime loading | `.venv/bin/python -m unittest -v worker.test_engine worker.test_backends` | Cached sessions, atomic downloads, mixed batches and invalid results |
| Local delivery | `.venv/bin/python -m unittest -v worker.test_local` | Batch grouping, retry routing, duplicate delivery and acknowledgments |
| Remote enrollment | `.venv/bin/python -m unittest -v worker.test_enroll worker.test_gateway` | Origin checks, ticket exchange, rejected requests and relay permissions |
| Schema lifecycle | `.venv/bin/python tests/run.py` | Public and private access, publishing another version, queue selection, leases and dead letters |

When changing the [engine](../worker/engine.py), regenerate the packaged notebook with `.venv/bin/python -m worker.notebook`. Run `.venv/bin/python aws_worker.py plan` to check the EC2 bundle size offline. The [model guide](model-inputs.md) includes an example with a known prediction. Only its upload and prediction steps need a running platform with storage enabled.

## Recorded verification

The December 2026 local run passed 26 top-level Go tests and 102 Python tests, including the offline benchmark checks. Statement coverage reached 81.8% for Go, 100% for the input contract package and 82% for Python. The ONNX hardware fixture ran on an RTX 2050. The remaining runtime fixtures ran on CPU.

Separate live checks covered [R2 uploads and EC2 replay](../benchmarks/aws_r2_smoke.md) and [ONNX CPU throughput](../benchmarks/aws_cpu_engine.md). The isolated suite above never launches these cloud tests.
