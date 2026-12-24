"""Read-only connectivity checks for optional cloud services."""
import os
import sys
from urllib.parse import urlparse

from dotenv import load_dotenv


def postgres():
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
        conn.execute("SELECT 1").fetchone()


def r2():
    if os.getenv("R2_ENABLED") != "true":
        raise RuntimeError("R2 disabled")
    import boto3
    from botocore.config import Config

    endpoint = os.environ["R2_ENDPOINT"]
    if urlparse(endpoint).scheme != "https":
        raise ValueError("HTTPS required")
    client = boto3.client(
        "s3", endpoint_url=endpoint, region_name="auto",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 0}),
    )
    from r2_budget import reserve
    reserve(os.environ, 0, 1)
    client.head_bucket(Bucket=os.environ["R2_BUCKET"])


if __name__ == "__main__":
    load_dotenv(".env")
    failed = False
    for check, keys in [
        (postgres, ["DATABASE_URL"]),
        (r2, ["R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"]),
    ]:
        if check is r2 and os.getenv("R2_ENABLED") != "true":
            print("r2 skipped (disabled)")
            continue
        missing = [key for key in keys if not os.getenv(key)]
        if missing:
            print("Missing", ", ".join(missing))
            failed = True
            continue
        try:
            check()
            print(check.__name__, "OK")
        except Exception as exc:
            print(check.__name__, "failed", type(exc).__name__)
            failed = True
    sys.exit(int(failed))
