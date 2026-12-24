# Contributing

Use Go 1.25 or later, Python 3.12 and Docker with Compose. Run commands from the repository root. You can work on the platform without a Kaggle account, a cloud database or R2 credentials.

## Development checks

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python tests/run.py
```

The test runner uses disposable services on loopback. For a quick check while iterating, run `go test ./...` or `.venv/bin/python -m unittest discover`. The full runner also exercises database migrations, real message delivery and lease recovery. See the [verification guide](README.md#verification-and-benchmarks) for the optional GPU check.

## Making changes

- Keep API routing in `cmd/api`, Go services in `internal/`, and Python inference and worker code in `worker/`.
- Run `gofmt` on changed Go files. Use four spaces and snake_case for Python functions.
- Add a regression test for each bug fix. Keep Go tests beside the package and Python tests in `test_*.py` files.
- Regenerate the clean notebook with `.venv/bin/python -m worker.notebook` after editing embedded worker code. Never commit an executed notebook or a deployment copy containing an enrollment code.
- Keep credentials in the ignored `.env`. Add blank entries or safe defaults to `.env.example`. Replace model weights with small synthetic fixtures in tests.
- Document changes to public routes, job behavior, migrations and configuration in the README.

## Pull requests

Use a short imperative commit subject. Explain the change, link relevant issues and list the checks run. Flag migrations, changes to retry behavior and any operation that could incur cloud charges. Remove secrets, signed URLs and request payloads from logs before sharing them.
