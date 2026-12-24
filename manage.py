"""Local operator commands. Read credentials only from .env."""
import argparse
import hashlib
import re
from uuid import UUID
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

import psycopg
import redis
from dotenv import dotenv_values


def digest(env, name):
    if not re.fullmatch(r"[A-Z0-9_]*KEY[A-Z0-9_]*", name) or len(env.get(name) or "") < 24:
        raise ValueError("expected the name of a strong API key in .env")
    return hashlib.sha256(env[name].encode()).digest()


def change_key(db, env, name, replacement=None):
    old = digest(env, name)
    new = digest(env, replacement) if replacement else None
    if old == new:
        raise ValueError("replacement must differ")
    row = db.execute("""
        UPDATE api_keys SET is_active=false WHERE key_hash=%s AND is_active
        RETURNING user_id,rate_limit_rpm
    """, (old,)).fetchone()
    if not row:
        raise ValueError("active key not found")
    if new:
        db.execute("INSERT INTO api_keys(user_id,rate_limit_rpm,key_hash) VALUES (%s,%s,%s)",
                   (*row, new))
    return "auth:" + old.hex()


def change_version(db, slug, version, action):
    row = db.execute("""
        SELECT model_id,status,to_jsonb(v)->>'purge_requested_at' FROM model_versions v JOIN models m ON v.model_id=m.id
        WHERE m.slug=%s AND version=%s FOR UPDATE OF m,v
    """, (slug, version)).fetchone()
    if not row or row[1] == "uploading" or row[2] is not None:
        raise ValueError("expected a finalized model version")
    if action == "rollback":
        db.execute("""UPDATE model_versions SET status='archived'
                      WHERE model_id=%s AND version>%s AND status='ready'""", (row[0], version))
    db.execute("UPDATE model_versions SET status=%s WHERE model_id=%s AND version=%s",
               ("archived" if action == "archive" else "ready", row[0], version))
    return "model:" + slug


def purge(db, cache, env, slug, version, expected_id):
    """Mark an archive unrestorable before deleting its files. Safe to resume."""
    endpoint = env.get("R2_ENDPOINT") or ""
    parsed = urlsplit(endpoint)
    if (env.get("R2_ENABLED") != "true" or parsed.scheme != "https"
            or not (parsed.hostname or "").endswith(".r2.cloudflarestorage.com")):
        raise ValueError("purge requires enabled Cloudflare R2")
    row = db.execute("""
        SELECT v.id,r2_prefix,files FROM model_versions v JOIN models m ON v.model_id=m.id
        WHERE m.slug=%s AND version=%s AND v.id=%s AND status='archived' FOR UPDATE OF m,v
    """, (slug, version, expected_id)).fetchone()
    if not row or row[1] != f"models/{expected_id}/":
        raise ValueError("expected matching archived version and prefix")
    if not row[2] or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", name)
                         for name in row[2]):
        raise ValueError("missing or unsafe manifest")
    client = boto3.client("s3", endpoint_url=endpoint, region_name="auto",
                          aws_access_key_id=env["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
                          config=Config(retries={"total_max_attempts": 1},
                                        connect_timeout=5, read_timeout=10))
    db.execute("""UPDATE model_versions SET purge_requested_at=coalesce(purge_requested_at,now())
                  WHERE id=%s""", (expected_id,))
    db.commit()
    cache.delete("model:" + slug)
    for name in row[2]:
        client.delete_object(Bucket=env["R2_BUCKET"], Key=row[1] + name)
    db.execute("UPDATE model_versions SET files='{}' WHERE id=%s", (expected_id,))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("revoke").add_argument("key")
    rotate = commands.add_parser("rotate")
    rotate.add_argument("key")
    rotate.add_argument("replacement")
    commands.add_parser("versions").add_argument("slug")
    for action in ("archive", "restore", "rollback", "purge"):
        sub = commands.add_parser(action)
        sub.add_argument("slug")
        sub.add_argument("version", type=int)
        if action == "purge":
            sub.add_argument("--confirm-id", required=True, type=UUID)
    args = parser.parse_args()
    env = dotenv_values(".env")
    with redis.Redis(password=env["REDIS_PASSWORD"], socket_timeout=3) as cache:
        cache.ping()
        with psycopg.connect(env["DATABASE_URL"], connect_timeout=5) as db:
            if args.action == "purge":
                purge(db, cache, env, args.slug, args.version, args.confirm_id)
                return
            if args.action == "versions":
                for row in db.execute("""SELECT version,CASE
                                         WHEN cardinality(files)=0 THEN 'purged'
                                         WHEN to_jsonb(v)->>'purge_requested_at' IS NOT NULL THEN 'purging'
                                         ELSE status END,v.id FROM model_versions v
                                         JOIN models m ON m.id=v.model_id WHERE slug=%s
                                         ORDER BY version DESC""", (args.slug,)):
                    print(*row)
                return
            if args.action in ("revoke", "rotate"):
                key = change_key(db, env, args.key, getattr(args, "replacement", None))
            else:
                key = change_version(db, args.slug, args.version, args.action)
        try:
            cache.delete(key)
        except redis.RedisError:
            raise SystemExit("Committed. Cache invalidation failed, allow five minutes.") from None
    print("Change committed")


if __name__ == "__main__":
    try:
        main()
    except (psycopg.Error, redis.RedisError, BotoCoreError, ClientError) as exc:
        raise SystemExit(type(exc).__name__) from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
