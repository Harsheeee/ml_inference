import json
import unittest
from unittest.mock import Mock, MagicMock

from worker.local import process_batch
from worker.engine import Engine


class LocalTest(unittest.TestCase):
    def setUp(self):
        self.channel = Mock()
        self.cache = MagicMock()
        self.pipe = self.cache.pipeline.return_value.__enter__.return_value
        self.delivery = Mock(delivery_tag=3)
        self.job = {"job_id": "a" * 32, "model": "demo/mean", "inputs": [1, 3]}
        self.engine = Engine("http://localhost", {}, cpu=True)

    def run_job(self):
        process_batch(self.channel, [(self.delivery, json.dumps(self.job).encode())],
                      self.cache, self.engine)

    def test_framework_delivery_and_retry(self):
        self.engine.queue = "cpu.local.transformers"
        self.job.update(version_id="v1", user_id="owner", created_ms=123, inputs=[],
                        payload="hello", input_kind="text", framework="transformers", tier="cpu.local")
        self.engine.run = Mock(side_effect=[ValueError(), [{"label": "ok", "score": 0.9}]])
        self.run_job()
        args = self.channel.basic_publish.call_args.args
        self.assertEqual(args[1], "infer.cpu.local.transformers")
        self.job = json.loads(args[2])
        self.assertEqual(self.job["attempt"], 1)
        self.run_job()
        result = json.loads(self.pipe.publish.call_args.args[1])
        self.assertEqual(result["result"]["label"], "ok")
        self.assertEqual(json.loads(self.pipe.rpush.call_args.args[1])["worker"], self.engine.queue)

    def test_completed_redelivery(self):
        self.cache.exists.return_value = 1
        self.engine.run = Mock()
        self.run_job()
        self.engine.run.assert_not_called()
        self.channel.basic_ack.assert_called_once()
        self.pipe.publish.assert_not_called()

    def test_disk_budget_only_prunes_cached_models(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from uuid import uuid4
        with TemporaryDirectory() as root:
            self.engine.root = Path(root)
            self.engine.disk_limit = 5
            model = self.engine.root / (str(uuid4()) + ".onnx")
            other = self.engine.root / "other.onnx"
            model.write_bytes(b"12345")
            other.write_bytes(b"abc")
            with self.assertRaises(ValueError):
                self.engine.prune(6)
            self.assertTrue(model.exists())
            self.engine.prune(1)
            self.assertFalse(model.exists())
            self.assertTrue(other.exists())

    def test_success(self):
        self.run_job()
        args, kwargs = self.pipe.set.call_args_list[2]
        self.assertEqual(args[0], f"job:{self.job['job_id']}")
        self.assertEqual(json.loads(args[1]), {"status": "completed", "result": 2})
        self.assertEqual(kwargs["ex"], 300)
        self.channel.basic_ack.assert_called_once_with(delivery_tag=3)

    def test_invalid_job_dead_lettered(self):
        self.job["inputs"] = []
        self.run_job()
        self.channel.basic_reject.assert_called_once_with(delivery_tag=3, requeue=False)
        self.channel.basic_ack.assert_not_called()

    def test_store_failure_preserves_delivery(self):
        self.pipe.execute.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            self.run_job()
        self.channel.basic_ack.assert_not_called()
        self.channel.basic_reject.assert_not_called()

    def test_batch_groups_widths(self):
        engine = Mock(wraps=self.engine)
        deliveries = [(Mock(delivery_tag=i), json.dumps(dict(self.job, job_id=str(i)*32, inputs=[1]*width)))
                      for i, width in enumerate([2, 3, 2])]
        process_batch(self.channel, deliveries, self.cache, engine)
        self.assertEqual([len(call.args[0]) for call in engine.run.call_args_list], [2, 1])

    def test_retry_exhaustion(self):
        self.engine.run = Mock(side_effect=MemoryError)
        self.run_job()
        self.channel.basic_publish.assert_called_once()
        self.job["attempt"] = 3
        self.run_job()
        self.channel.basic_reject.assert_called_once_with(delivery_tag=3, requeue=False)

    def test_fixture_never_downloads(self):
        self.engine.download = Mock(side_effect=AssertionError("unexpected download"))
        jobs = [dict(self.job, model="demo/local-double", version_id=""),
                dict(self.job, model="demo/local-double", version_id="", inputs=[2, 4])]
        self.assertEqual(self.engine.run(jobs), [[2, 6], [4, 8]])
        self.engine.download.assert_not_called()

    def test_lru_evicts_oldest_at_vram_threshold(self):
        self.engine.cpu = False
        self.engine.memory = Mock(side_effect=[Mock(used=79, total=100), Mock(used=55, total=100)])
        self.engine.sessions.update({"old": object(), "new": object()})
        self.engine.evict(5)
        self.assertEqual(list(self.engine.sessions), ["new"])

    def test_commit_entire_batch_before_ack(self):
        jobs = [(Mock(delivery_tag=i), json.dumps(dict(self.job, job_id=str(i)*32)))
                for i in [1, 2]]
        self.pipe.execute.side_effect = [None, ConnectionError("result write failed")]
        with self.assertRaises(ConnectionError):
            process_batch(self.channel, jobs, self.cache, self.engine)
        self.channel.basic_ack.assert_not_called()
        self.assertEqual(self.pipe.publish.call_count, 2)
        self.assertEqual(self.pipe.execute.call_count, 2)

    def test_malformed_deliveries(self):
        for data in [b"not-json", b"[]", b'{"job_id":12345678901234567890123456789012}',
                     b'{"job_id":"invalid"}', b'{"job_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","inputs":[NaN],"model":"demo/mean"}']:
            with self.subTest(data=data):
                self.channel.reset_mock()
                process_batch(self.channel, [(self.delivery, data)], self.cache, self.engine)
                self.channel.basic_reject.assert_called_once_with(delivery_tag=3, requeue=False)
                self.channel.basic_ack.assert_not_called()

    def test_duplicate_in_batch_executes_once(self):
        jobs = [(Mock(delivery_tag=i), json.dumps(self.job)) for i in (1, 2)]
        process_batch(self.channel, jobs, self.cache, self.engine)
        self.assertEqual(self.channel.basic_ack.call_count, 2)
        self.pipe.publish.assert_called_once()

    def test_retry_publish_failure_does_not_ack(self):
        self.engine.run = Mock(side_effect=MemoryError)
        self.channel.basic_publish.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            self.run_job()
        self.channel.basic_ack.assert_not_called()
        retry = json.loads(self.channel.basic_publish.call_args.args[2])
        self.assertEqual(retry["attempt"], 1)

    def test_registered_metrics(self):
        self.job.update(version_id="v1", user_id="user", created_ms=123)
        self.run_job()
        key, metric = self.pipe.rpush.call_args.args
        self.assertEqual(key, "metrics")
        self.assertEqual(json.loads(metric)["version"], "v1")
