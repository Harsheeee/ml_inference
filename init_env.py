"""Create local credentials once, leaving external service settings empty."""
import os
import secrets
from pathlib import Path


def initialize(root):
    generated = {"RABBITMQ_PASSWORD", "REDIS_PASSWORD", "API_KEY", "WORKER_SECRET", "GRAFANA_PASSWORD", "JWT_SECRET"}
    with open(root / ".env", "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as out:
        for line in (root / ".env.example").read_text().splitlines():
            if line.partition("=")[0] in generated:
                line += secrets.token_hex(32)
            print(line, file=out)


if __name__ == "__main__":
    initialize(Path(__file__).resolve().parent)
