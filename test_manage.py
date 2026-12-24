import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from dotenv import dotenv_values
import psycopg

from manage import change_key, change_version, digest, purge


class ManagementTest(unittest.TestCase):
    def test_same_key_rejected_before_revocation(self):
        db = Mock()
        with self.assertRaises(ValueError):
            change_key(db, {"API_KEY": "a"*32}, "API_KEY", "API_KEY")
        db.execute.assert_not_called()

    @patch("manage.boto3.client")
    def test_purge_requires_archive_and_committed_marker(self, client):
        db, cache = Mock(), Mock()
        key = uuid4()
        env = dict(R2_ENABLED="true", R2_ENDPOINT="https://test.r2.cloudflarestorage.com",
                   R2_ACCESS_KEY_ID="test", R2_SECRET_ACCESS_KEY="test", R2_BUCKET="test")
        db.execute.return_value.fetchone.return_value = None
        with self.assertRaises(ValueError):
            purge(db, cache, env, "test/model", 1, key)
        client.assert_not_called()
        prefix = f"models/{key}/"
        db.execute.return_value.fetchone.return_value = (key, prefix, ["model.onnx"])
        db.commit.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            purge(db, cache, env, "test/model", 1, key)
        client.return_value.delete_object.assert_not_called()
        db.commit.side_effect = None
        purge(db, cache, env, "test/model", 1, key)
        client.return_value.delete_object.assert_called_once_with(
            Bucket="test", Key=prefix + "model.onnx")

    @unittest.skipUnless(os.getenv("LIVE_ADMIN_TEST") == "1", "requires development Postgres")
    def test_management_in_temporary_tables(self):
        env = {"OLD_KEY": "x"*32, "NEW_KEY": "y"*32}
        with psycopg.connect(os.getenv("DATABASE_URL") or dotenv_values(".env")["DATABASE_URL"]) as db:
            db.execute("SET LOCAL search_path TO pg_temp")
            db.execute("""CREATE TEMP TABLE api_keys(user_id int,rate_limit_rpm int,
                       key_hash bytea UNIQUE,is_active boolean DEFAULT true)""")
            db.execute("INSERT INTO api_keys VALUES (1,60,%s,true)", (digest(env, "OLD_KEY"),))
            change_key(db, env, "OLD_KEY", "NEW_KEY")
            change_key(db, env, "NEW_KEY")
            self.assertEqual(db.execute("SELECT count(*) FROM api_keys WHERE is_active").fetchone()[0], 0)
            db.execute("CREATE TEMP TABLE models(id int,slug text)")
            db.execute("CREATE TEMP TABLE model_versions(model_id int,version int,status text)")
            db.execute("INSERT INTO models VALUES(1,'test/model')")
            db.execute("INSERT INTO model_versions VALUES(1,1,'archived'),(1,2,'ready')")
            change_version(db, "test/model", 1, "rollback")
            self.assertEqual(db.execute("SELECT version FROM model_versions WHERE status='ready'").fetchall(), [(1,)])
            change_version(db, "test/model", 2, "restore")
            change_version(db, "test/model", 1, "archive")
            self.assertEqual(db.execute("SELECT version FROM model_versions WHERE status='ready'").fetchall(), [(2,)])
            db.rollback()
