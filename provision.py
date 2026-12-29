"""Initialize an empty database and provision an API key from .env."""
import argparse
import hashlib
from pathlib import Path

import psycopg
from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", default="owner@localhost")
    parser.add_argument("--key-name", default="API_KEY")
    parser.add_argument("--rpm", type=int, default=60)
    args = parser.parse_args()
    env = dotenv_values(".env")
    key = env[args.key_name]
    if not key:
        raise SystemExit("Missing key")
    with psycopg.connect(env["DATABASE_URL"], autocommit=True) as conn:
        if not conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public'").fetchone()[0]:
            conn.execute(Path("db/001_init.sql").read_text())
        conn.execute(Path("db/004_accounts.sql").read_text())
        conn.execute(Path("db/005_email_otp.sql").read_text())
        conn.execute(Path("db/007_model_inputs.sql").read_text())
        with conn.transaction():
            user = conn.execute("""
                INSERT INTO users(email,password_hash) VALUES (%s,'!')
                ON CONFLICT(email) DO UPDATE SET email=excluded.email WHERE users.verified_at IS NULL RETURNING id
            """, (args.email,)).fetchone()
            if not user:
                raise SystemExit("Cannot provision a self-service account")
            uid, = user
            row = conn.execute("""
                INSERT INTO api_keys(user_id,key_hash,rate_limit_rpm) VALUES (%s,%s,%s)
                ON CONFLICT(key_hash) DO UPDATE SET rate_limit_rpm=excluded.rate_limit_rpm
                WHERE api_keys.user_id=excluded.user_id RETURNING id
            """, (uid, hashlib.sha256(key.encode()).digest(), args.rpm)).fetchone()
            if row is None:
                raise SystemExit("Key belongs to another user")
    print("Database and key provisioned")


if __name__ == "__main__":
    main()
