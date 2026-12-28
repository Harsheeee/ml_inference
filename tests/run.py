"""Run the full suite with disposable services, random loopback ports and local fixtures."""
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

import psycopg


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def service(stack, image, port, **settings):
    flags = []
    for key, value in settings.items():
        flags.extend(["-e", f"{key}={value}"])
    cid = docker("run", "--rm", "-d", "-p", f"127.0.0.1::{port}", *flags, image)
    stack.callback(docker, "rm", "-f", cid)
    return docker("port", cid, f"{port}/tcp")


def run():
    os.chdir(Path(__file__).resolve().parents[1])
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(16)
        pg = service(stack, "postgres:17-alpine", 5432, POSTGRES_PASSWORD=password)
        rabbit = service(stack, "rabbitmq:4-management", 5672,
                         RABBITMQ_DEFAULT_USER="tester", RABBITMQ_DEFAULT_PASS=password)
        cache = service(stack, "redis:7-alpine", 6379)
        dsn = f"postgres://postgres:{password}@{pg}/postgres?sslmode=disable"
        env = dict(os.environ, TEST_PYTHON=sys.executable, DATABASE_URL=dsn, REDIS_ADDR=cache, REDIS_PASSWORD="",
                   RABBITMQ_ADDR=rabbit, RABBITMQ_USER="tester", RABBITMQ_PASSWORD=password,
                   WORKER_SECRET=secrets.token_hex(), API_KEY=secrets.token_hex(),
                   MODEL_CACHE=str(temp / "models"), R2_ENABLED="false",
                   R2_ENDPOINT="http://127.0.0.1:1", R2_BUCKET="fixture",
                   R2_ACCESS_KEY_ID="fixture", R2_SECRET_ACCESS_KEY="fixture",
                   LIVE_ADMIN_TEST="1", LIVE_ANALYTICS_TEST="1", LIVE_BROKER_TEST="1",
                   LIVE_REDIS_TEST="1", ISOLATED_STACK="1", REQUIRE_ONLINE_WORKER="false",
                   COVERAGE_FILE=str(temp / ".coverage"))
        for _ in range(90):
            try:
                with psycopg.connect(dsn, connect_timeout=2, autocommit=True) as db:
                    for migration in sorted(Path("db").glob("*.sql")):
                        db.execute(migration.read_text())
                    db.execute("INSERT INTO users(email,password_hash) VALUES ('test@example.com','!')")
                    db.execute("INSERT INTO api_keys(user_id,key_hash) SELECT id,sha256(%s) FROM users",
                               (env["API_KEY"].encode(),))
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise RuntimeError("Postgres did not start")
        import pika
        host, port = rabbit.split(":")
        params = pika.ConnectionParameters(host, int(port),
                    credentials=pika.PlainCredentials("tester", password), socket_timeout=2)
        for _ in range(90):
            try:
                pika.BlockingConnection(params).close()
                break
            except pika.exceptions.AMQPError:
                time.sleep(1)
        else:
            raise RuntimeError("RabbitMQ did not start")

        def check(*args):
            subprocess.run(args, env=env, check=True, timeout=600)

        profile = str(temp / "go.out")
        check("go", "test", "-p", "1", "-count=1", "-race", "-v", "-coverpkg=./...",
              "-coverprofile="+profile, "./...")
        output = subprocess.check_output(["go", "tool", "cover", "-func="+profile], text=True)
        print(output.splitlines()[-1], flush=True)
        check("go", "vet", "./...")
        cov = [sys.executable, "-m", "coverage"]
        check(*cov, "run", "--source=.", "--omit=.venv/*,tests/*,*/test_*,benchmarks/*",
              "-m", "unittest", "discover", "-v")
        check(*cov, "report", "-m")
        check(sys.executable, "-m", "unittest", "-v", "benchmarks.test_r2_stress", "benchmarks.test_distributed")


if __name__ == "__main__":
    run()
