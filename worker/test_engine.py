import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import numpy as np
import requests

from worker.engine import Engine
from worker.fixture import model_bytes


class EngineTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        with patch.dict(os.environ, MODEL_CACHE=folder.name, MODEL_CACHE_MB="1"):
            self.engine = Engine("https://bridge.test", {"X-Worker-Secret": "test"}, cpu=True)
        self.version = str(uuid4())
        self.job = dict(model="owner/demo", version_id=self.version, inputs=[1, 2])
        self.stream = MagicMock(status_code=200)
        self.stream.__enter__.return_value = self.stream
        link = Mock(status_code=200)
        link.json.return_value = {"model.onnx": "https://objects.test/file"}
        self.get = self.enterContext(patch("worker.engine.requests.get", side_effect=[link, self.stream]))

    def test_signed_download_disk_and_session_hits(self):
        data = model_bytes()
        self.stream.iter_content.return_value = [data[:10], data[10:]]
        for _ in range(2):
            self.assertEqual(self.engine.run([self.job]), [[2, 4]])
        self.engine.sessions.clear()
        self.assertEqual(self.engine.run([self.job]), [[2, 4]])
        self.assertEqual(self.get.call_count, 2)
        signed_call, storage_call = self.get.call_args_list
        self.assertEqual(signed_call.kwargs["headers"], self.engine.headers)
        self.assertNotIn("headers", storage_call.kwargs)
        self.assertFalse(storage_call.kwargs["allow_redirects"])
        self.assertEqual(self.engine.download(self.version).read_bytes(), data)

    def test_download_abort_removes_partial_file(self):
        def chunks():
            yield b"first"
            raise requests.Timeout
        self.stream.iter_content.return_value = chunks()
        with self.assertRaises(requests.Timeout):
            self.engine.download(self.version)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_empty_model_is_never_cached(self):
        self.stream.iter_content.return_value = []
        with self.assertRaises(ValueError):
            self.engine.download(self.version)
        self.assertFalse(list(self.root.iterdir()))

    def test_oversize_download(self):
        self.stream.iter_content.return_value = [b"x" * (1024**2), b"x"]
        with self.assertRaises(ValueError):
            self.engine.download(self.version)
        self.assertFalse(list(self.root.iterdir()))

    def test_redirect_is_rejected(self):
        self.stream.status_code = 302
        with self.assertRaises(ValueError):
            self.engine.download(self.version)
        self.assertFalse(list(self.root.iterdir()))

    def test_path_traversal_rejected_before_io(self):
        with self.assertRaises(ValueError):
            self.engine.download("../file")
        self.get.assert_not_called()

    def test_bad_results_invalidate_session(self):
        for output in [np.array([[np.nan]]), np.array([[np.inf]]), np.zeros((2, 1))]:
            session = Mock()
            session.get_inputs.return_value = [Mock()]
            session.run.return_value = [output]
            self.engine.sessions[self.version] = session
            with self.assertRaises(ValueError):
                self.engine.run([self.job])
            self.assertFalse(self.engine.sessions)

    def test_unexpected_provider(self):
        with patch("onnxruntime.InferenceSession") as ort:
            ort.return_value.get_providers.return_value = ["WrongProvider"]
            with self.assertRaisesRegex(RuntimeError, "provider"):
                self.engine.session(dict(self.job, model="demo/local-double", version_id=""))
        self.assertFalse(self.engine.sessions)

    def test_cpu_eviction_and_gpu_sampling(self):
        self.engine.sessions.update((str(i), i) for i in range(8))
        self.engine.evict()
        self.assertEqual(list(self.engine.sessions), list("1234567"))
        self.assertEqual(self.engine.stats(), {})
        self.engine.cpu = False
        self.engine.device = object()
        self.engine.memory = Mock(return_value=Mock(used=5, total=20))
        with patch("pynvml.nvmlDeviceGetUtilizationRates", return_value=Mock(gpu=40)):
            self.assertEqual(self.engine.stats(), {"memory": 25, "compute": 40})

    @unittest.skipUnless(os.getenv("TEST_CUDA") == "1", "optional CUDA hardware test")
    def test_cuda_fixture(self):
        with patch.dict(os.environ, MODEL_CACHE=str(self.root)):
            engine = Engine("https://bridge.test", {})
        job = dict(self.job, model="demo/remote-double", version_id="")
        self.assertEqual(engine.run([job, job]), [[2, 4], [2, 4]])
        self.assertEqual(engine.session(job).get_providers()[0], "CUDAExecutionProvider")
        self.assertIn("memory", engine.stats())
        self.get.assert_not_called()
