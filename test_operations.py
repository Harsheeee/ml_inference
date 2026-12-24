"""Offline CLI and cost-control tests. Storage and tunnel calls are mocked."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from dotenv import dotenv_values

import check_cloud
from init_env import initialize
import kaggle_worker
import manage
import provision
import r2_budget
import register_fixture
import smoke
import tunnel


class OperationsTest(unittest.TestCase):
    def test_initialization_preserves_existing_env(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copy(".env.example", root)
            initialize(root)
            file = root/".env"
            first = file.read_bytes()
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            env = dotenv_values(file)
            self.assertTrue(env["API_KEY"] and env["WORKER_SECRET"])
            self.assertNotEqual(env["API_KEY"], env["WORKER_SECRET"])
            self.assertEqual(env["R2_ENABLED"], "false")
            with self.assertRaises(FileExistsError):
                initialize(root)
            self.assertEqual(first, file.read_bytes())

    @patch("provision.dotenv_values", return_value={"DATABASE_URL":"test", "API_KEY":"dummy"})
    @patch("provision.psycopg.connect")
    @patch.object(sys, "argv", ["provision.py"])
    def test_provision_hashes_key_and_rejects_owner_conflict(self, connect, env):
        db = connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.side_effect = [(1,), ("uid",), None]
        with self.assertRaisesRegex(SystemExit, "another user"):
            provision.main()
        values = db.execute.call_args.args[1]
        self.assertEqual(len(values[1]), 32)
        self.assertNotIn("dummy", values)

    @patch("manage.dotenv_values", return_value={"REDIS_PASSWORD":"", "DATABASE_URL":"test"})
    @patch("manage.redis.Redis")
    @patch("manage.psycopg.connect")
    def test_model_cache_invalidation(self, connect, redis, env):
        db = connect.return_value.__enter__.return_value
        db.execute.return_value.fetchone.return_value = (1, "ready", None)
        with patch.object(sys, "argv", ["manage.py", "archive", "user/test", "1"]):
            manage.main()
        redis.return_value.__enter__.return_value.delete.assert_called_once_with("model:user/test")
        for row in [None, (1, "uploading", None), (1, "archived", "purging")]:
            db.execute.return_value.fetchone.return_value = row
            with self.assertRaises(ValueError):
                manage.change_version(db, "user/test", 1, "restore")

    @patch("r2_budget.redis.Redis")
    def test_budget_failure_blocks_storage(self, redis):
        cache = redis.return_value.__enter__.return_value
        cache.eval.return_value = 0
        with self.assertRaises(RuntimeError):
            r2_budget.reserve({"REDIS_PASSWORD": "fake"}, 1, 2)
        args = cache.eval.call_args.args
        self.assertTrue(args[2].startswith("r2:reserved:"))
        self.assertEqual(args[3:], (1, 2, "10000", "100000"))
        cache.eval.return_value = 1
        r2_budget.reserve({"REDIS_PASSWORD":"fake", "R2_MONTHLY_A":"3"}, 1, 1)
        self.assertEqual(cache.eval.call_args.args[-2], "3")

    @patch("boto3.client")
    @patch("r2_budget.reserve", side_effect=RuntimeError("quota"))
    def test_cloud_check_never_spends_after_denial(self, reserve, client):
        with patch.dict(os.environ, clear=True):
            with self.assertRaisesRegex(RuntimeError, "disabled"):
                check_cloud.r2()
            os.environ.update(R2_ENABLED="true", R2_ENDPOINT="http://test")
            with self.assertRaises(ValueError):
                check_cloud.r2()
            os.environ.update(R2_ENDPOINT="https://test", R2_ACCESS_KEY_ID="fake",
                              R2_SECRET_ACCESS_KEY="fake", R2_BUCKET="test")
            with self.assertRaisesRegex(RuntimeError, "quota"):
                check_cloud.r2()
        client.return_value.head_bucket.assert_not_called()

    @patch("register_fixture.requests.post")
    @patch("register_fixture.requests.put")
    @patch("register_fixture.dotenv_values")
    def test_upload_disabled_then_signed(self, env, put, post):
        env.return_value = {"R2_ENABLED": "false"}
        with self.assertRaises(SystemExit):
            register_fixture.register("gpu.t4")
        post.assert_not_called()
        env.return_value = {"R2_ENABLED": "true", "API_KEY": "secret"}
        create = Mock(status_code=201)
        create.json.return_value = {"id":"version", "version":1, "uploads":{"model.onnx":"https://objects.test/file"}}
        post.side_effect = [create, Mock(status_code=200)]
        register_fixture.register("gpu.t4")
        self.assertNotIn("headers", put.call_args.kwargs)
        self.assertTrue(post.call_args.args[0].endswith("/version/finalize"))

    @patch.dict(os.environ, API_KEY="test")
    @patch("smoke.urlopen")
    def test_smoke_request(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
        self.assertEqual(smoke.request("models"), {"ok":True})
        self.assertEqual(urlopen.call_args.args[0].get_header("Authorization"), "Bearer test")

    @patch("tunnel.subprocess.run")
    @patch("tunnel.requests.get")
    def test_dns_fallback_filters_private_addresses(self, get, curl):
        dns = Mock()
        dns.json.return_value = {"Answer":[{"type":1,"data":"127.0.0.1"},
                                            {"type":1,"data":"1.1.1.1"}]}
        get.side_effect = [requests.ConnectionError(), dns]
        curl.return_value = Mock(returncode=0, stdout="unauthorized\n401")
        self.assertTrue(tunnel.probe("https://test.trycloudflare.com"))
        self.assertIn("test.trycloudflare.com:443:1.1.1.1", curl.call_args.args[0])
        self.assertNotIn("-k", curl.call_args.args[0])

    @patch("tunnel.requests.get")
    def test_probe_needs_api_signature(self, get):
        get.return_value = Mock(status_code=401, text="unauthorized")
        self.assertTrue(tunnel.probe("https://test"))
        get.return_value.status_code = 200
        self.assertFalse(tunnel.probe("https://test"))

    @patch("kaggle_worker.requests.get")
    def test_kaggle_queue_guard(self, get):
        get.return_value.text = 'inference_queue_ready{queue="gpu.t4"} 2\n'
        with self.assertRaisesRegex(SystemExit, "empty"):
            kaggle_worker.online()
        get.return_value.text = ('inference_queue_ready{queue="gpu.t4"} 0\n'
                                 'inference_workers{tier="gpu.t4"} 2\n')
        self.assertEqual(kaggle_worker.online(), 2)

    @patch("kaggle_worker.requests.get")
    @patch("kaggle_worker.requests.post")
    @patch("kaggle_worker.online", return_value=2)
    def test_remote_check_compares_values(self, online, post, get):
        post.return_value.json.return_value = {"job_id":"id"}
        get.return_value.json.return_value = {"status":"completed", "result":[4, 8]}
        kaggle_worker.check({"API_KEY":"test"})
        get.return_value.json.return_value["result"] = [4, 7]
        with self.assertRaisesRegex(SystemExit, "failed"):
            kaggle_worker.check({"API_KEY":"test"})

    @patch.object(Path, "exists", return_value=True)
    @patch("kaggle_worker.subprocess.run")
    def test_kaggle_token_redaction(self, run, exists):
        run.return_value = Mock(returncode=0, stdout="secret-token", stderr="")
        out = io.StringIO()
        with redirect_stdout(out):
            kaggle_worker.cli({"KAGGLE_API_TOKEN":"secret-token"}, "status", "owner/worker")
        self.assertNotIn("secret-token", out.getvalue())
        self.assertNotIn("secret-token", run.call_args.args[0])

    @patch("tunnel.requests.get")
    @patch("tunnel.subprocess.Popen")
    @patch("tunnel.time.sleep")
    @patch.object(sys, "argv", ["tunnel.py", "--check"])
    def test_tunnel_check_cleans_up(self, sleep, popen, get):
        def spawn(*args, **kwargs):
            kwargs["stdout"].write(b"https://fixture.trycloudflare.com\n")
            return proc
        proc = Mock()
        proc.poll.return_value = None
        popen.side_effect = spawn
        get.return_value = Mock(status_code=401, text="unauthorized")
        tunnel.main()
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()

    @patch("kaggle_worker.subprocess.Popen")
    def test_enrollment_relay_shutdown(self, popen):
        proc = popen.return_value
        proc.stdout.readline.return_value = "8080\n"
        with kaggle_worker.relay() as (port, ticket):
            self.assertEqual(port, "8080")
            self.assertNotIn(ticket, popen.call_args.args[0])
            proc.stdin.write.assert_called_once_with(ticket + "\n")
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once()

    @patch("kaggle_worker.subprocess.Popen")
    def test_tunnel_exit_without_url(self, popen):
        proc = popen.return_value
        proc.stdout = ["waiting"]
        proc.poll.return_value = None
        with self.assertRaisesRegex(SystemExit, "verified"):
            with kaggle_worker.tunnel("9999"):
                self.fail("unexpected unverified tunnel")
        proc.send_signal.assert_called_once()

    @patch("kaggle_worker.dotenv_values", return_value={})
    @patch.object(sys, "argv", ["kaggle_worker.py", "run"])
    @patch("kaggle_worker.subprocess.Popen")
    def test_deploy_requires_credentials(self, popen, env):
        with self.assertRaisesRegex(SystemExit, "KAGGLE_USERNAME"):
            kaggle_worker.main()
        popen.assert_not_called()

    @patch("dotenv.load_dotenv")
    @patch("psycopg.connect")
    @patch("boto3.client")
    def test_cloud_command_skips_disabled_r2(self, client, connect, load):
        with patch.dict(os.environ, DATABASE_URL="test", R2_ENABLED="false", clear=True):
            with self.assertRaises(SystemExit) as exit_code:
                runpy.run_path("check_cloud.py", run_name="__main__")
        self.assertEqual(exit_code.exception.code, 0)
        connect.assert_called_once()
        client.assert_not_called()

    @patch("dotenv.load_dotenv")
    @patch("urllib.request.urlopen")
    @patch("time.sleep")
    def test_smoke_polling(self, sleep, urlopen, load):
        urlopen.return_value.__enter__.return_value.read.side_effect = [
            b'{"job_id":"test"}', b'{"status":"processing"}', b'{"status":"completed","result":2}']
        with patch.dict(os.environ, API_KEY="test"):
            runpy.run_path("smoke.py", run_name="__main__")
        self.assertEqual(urlopen.call_count, 3)
        sleep.assert_called_once_with(0.5)
