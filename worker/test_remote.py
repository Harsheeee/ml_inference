import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from kaggle_worker import package, push, wait_for_heartbeat
from worker.fleet import launch
from worker.remote import preflight, validate_origin


class RemoteTests(unittest.TestCase):
    def test_origins(self):
        validate_origin("https://example.org")
        validate_origin("http://127.0.0.1:8000")
        for url in ("https://", "http://example.org", "https://user@host",
                    "https://example.org/secret", "https://host?key=x"):
            with self.assertRaises(ValueError):
                validate_origin(url)

    def test_preflight_rejects_wrong_result(self):
        engine = Mock()
        engine.run.return_value = [[2, 4]]
        with self.assertRaises(RuntimeError):
            preflight(engine)

    @patch.dict(os.environ, {"WORKER_SECRET": "canary-worker", "KAGGLE_API_TOKEN": "canary-token"})
    def test_package(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            package(folder, "owner")
            self.assertEqual({p.name for p in folder.iterdir()},
                             {"kernel-metadata.json", "remote_worker.ipynb"})
            metadata = json.loads((folder / "kernel-metadata.json").read_text())
            self.assertTrue(metadata["is_private"] and metadata["enable_gpu"])
            notebook = folder / metadata["code_file"]
            self.assertEqual(notebook.read_bytes(), Path("remote_worker.ipynb").read_bytes())
            package(folder, "owner", "https://example.trycloudflare.com")
            for f in folder.iterdir():
                self.assertNotIn("canary-", f.read_text())
            cells = json.loads(notebook.read_text())["cells"]
            for cell in cells:
                source = "".join(cell["source"])
                if source.startswith("%%writefile"):
                    source = source.split("\n", 1)[1]
                compile(source, "notebook", "exec")
            self.assertIn("https://example.trycloudflare.com", notebook.read_text())
            with self.assertRaises(ValueError):
                package(folder, "owner", "https://other.example.org")

    @patch("kaggle_worker.cli")
    def test_stage_without_compute(self, cli):
        push({"KAGGLE_USERNAME": "example"})
        self.assertIn("--no-run", cli.call_args.args)

    @patch("worker.fleet.devices", return_value=[("GPU-A", "T4"), ("GPU-B", "T4")])
    @patch("worker.fleet.subprocess.Popen")
    def test_isolated_devices(self, popen, devices):
        popen.return_value.poll.return_value = 0
        popen.return_value.returncode = 0
        launch("https://example.org", "secret")
        envs = [call.kwargs["env"] for call in popen.call_args_list]
        self.assertEqual([e["CUDA_VISIBLE_DEVICES"] for e in envs], ["GPU-A", "GPU-B"])
        self.assertEqual([e["WORKER_GPU_UUID"] for e in envs], ["GPU-A", "GPU-B"])
        self.assertNotEqual(envs[0]["MODEL_CACHE"], envs[1]["MODEL_CACHE"])

    @patch("kaggle_worker.time.sleep")
    @patch("kaggle_worker.time.monotonic", side_effect=[0, 0, 50])
    @patch("kaggle_worker.online", return_value=0)
    @patch("kaggle_worker.cli", return_value="KernelWorkerStatus.ERROR")
    def test_failed_run_releases_tunnel(self, cli, online, clock, sleep):
        proc = Mock()
        proc.poll.return_value = None
        with self.assertRaisesRegex(SystemExit, "Notebook ended"):
            wait_for_heartbeat({"KAGGLE_USERNAME": "example"}, proc)
        sleep.assert_not_called()

    @patch("worker.fleet.subprocess.check_output", return_value="GPU-A, T4\nGPU-B, T4\n")
    def test_visibility_filter(self, query):
        from worker.fleet import devices
        for value in ("1", "GPU-B"):
            with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=value):
                self.assertEqual(devices(), [("GPU-B", "T4")])
        with patch.dict(os.environ, CUDA_VISIBLE_DEVICES=""):
            with self.assertRaises(RuntimeError):
                devices()

    @patch("worker.fleet.devices", return_value=[("GPU-A", "T4"), ("GPU-B", "T4")])
    @patch("worker.fleet.subprocess.Popen")
    def test_failed_child_stops_sibling(self, popen, devices):
        healthy, failed = Mock(), Mock()
        healthy.poll.return_value = None
        failed.poll.return_value = 1
        popen.side_effect = [healthy, failed]
        with self.assertRaisesRegex(RuntimeError, "early"):
            launch("https://example.org", "secret")
        healthy.terminate.assert_called_once()
        failed.terminate.assert_not_called()
        healthy.wait.assert_called_once()

    def test_launch_guardrails(self):
        for options in ({"minutes":0}, {"minutes":181}, {"max_gpus":3}):
            with self.assertRaises(ValueError):
                launch("https://example.org", "secret", **options)
        with self.assertRaises(ValueError):
            launch("http://example.org", "secret")
