import json
import os
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import pika
import redis
import requests

from worker import local, remote
from worker.engine import Engine


class WorkerRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CONTROL_URL="https://worker.test",
                                     WORKER_SECRET="test", WORKER_MINUTES="1",
                                     WORKER_CPU="1", MAX_BATCH="8", BATCH_WINDOW_MS="3"))
        self.enterContext(patch("worker.remote.load_dotenv"))
        self.enterContext(patch("worker.local.load_dotenv"))

    def remote_mocks(self):
        self.engine = self.enterContext(patch("worker.remote.Engine")).return_value
        self.threads = self.enterContext(patch("worker.remote.threading.Thread"))
        self.clock = self.enterContext(patch("worker.remote.time"))
        self.clock.monotonic.side_effect = [0, 1, 62]
        self.post = self.enterContext(patch("worker.remote.requests.Session")).return_value.post
        self.jobs = Mock(status_code=200)
        self.jobs.json.return_value = [{"job_id": "abc", "lease": "token"}]
        self.engine.run.return_value = [[4, 8]]

    def test_success_retry_and_completion(self):
        self.remote_mocks()
        self.post.side_effect = [requests.Timeout(), Mock(status_code=204), self.jobs,
                                 Mock(status_code=204)]
        remote.main()
        self.assertEqual(self.threads.call_count, 2)
        self.clock.sleep.assert_called_once_with(1)
        request = self.post.call_args
        self.assertEqual(request.args[0], "https://worker.test/internal/jobs/complete")
        self.assertEqual(request.kwargs["json"], [{"job_id": "abc", "lease": "token",
                                                   "result": [4, 8]}])
        self.assertFalse(request.kwargs["allow_redirects"])

    def test_lease_renewal_while_inference_runs(self):
        self.remote_mocks()
        self.post.side_effect = [Mock(status_code=204), self.jobs,
                                 Mock(status_code=204), Mock(status_code=204)]

        def infer(_):
            self.clock.sleep.side_effect = [None, StopIteration]
            with self.assertRaises(StopIteration):
                self.threads.call_args_list[0].kwargs["target"]()
            return [[4, 8]]

        self.engine.run.side_effect = lambda jobs: infer(jobs) if "job_id" in jobs[0] else [[4, 8]]
        remote.main()
        renew = self.post.call_args_list[2]
        self.assertTrue(renew.args[0].endswith("/renew"))
        self.assertEqual(renew.kwargs["json"], [{"job_id": "abc", "lease": "token"}])

    def test_inference_failure(self):
        self.remote_mocks()
        self.engine.run.side_effect = [[[4, 8]], MemoryError()]
        self.post.side_effect = [Mock(status_code=204), self.jobs, Mock(status_code=204)]
        remote.main()
        self.assertEqual(self.post.call_args.kwargs["json"],
                         [{"job_id": "abc", "lease": "token", "failed": True}])

    def test_authentication_rejection_stops_pulling(self):
        self.remote_mocks()
        self.post.return_value.status_code = 401
        with self.assertRaisesRegex(SystemExit, "authentication"):
            remote.main()
        self.post.assert_called_once()
        self.threads.assert_not_called()

    def test_bounded_startup_on_unreachable_bridge(self):
        self.remote_mocks()
        self.post.return_value.status_code = 503
        with self.assertRaisesRegex(SystemExit, "unreachable"):
            remote.main()
        self.assertEqual(self.post.call_count, 5)
        self.assertEqual([c.args[0] for c in self.clock.sleep.call_args_list], [1, 2, 4, 8])

    def test_batch_limits(self):
        for key, value in [("MAX_BATCH", "0"), ("MAX_BATCH", "9"),
                           ("BATCH_WINDOW_MS", "0"), ("BATCH_WINDOW_MS", "101")]:
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                with self.assertRaises(ValueError):
                    local.main()

    @patch("worker.local.time.sleep", side_effect=StopIteration)
    @patch("worker.local.consume", side_effect=pika.exceptions.AMQPConnectionError)
    def test_reconnect_backoff(self, consume, sleep):
        with self.assertRaises(StopIteration):
            local.main()
        consume.assert_called_once()
        sleep.assert_called_once_with(3)

    @unittest.skipUnless(os.getenv("ISOLATED_STACK") == "1", "requires tests/run.py")
    def test_real_amqp_consumer(self):
        host, port = os.environ["RABBITMQ_ADDR"].split(":")
        cache_host, cache_port = os.environ["REDIS_ADDR"].split(":")
        cache = redis.Redis(host=cache_host, port=int(cache_port), socket_timeout=5)
        self.addCleanup(cache.close)
        params = pika.ConnectionParameters(host, int(port), credentials=pika.PlainCredentials(
            os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"]))
        conn = pika.BlockingConnection(params)
        self.addCleanup(conn.close)
        channel = conn.channel()
        job_id = uuid4().hex
        job = dict(job_id=job_id, model="demo/local-double", version_id="", inputs=[3, 7])
        channel.basic_publish("inference.exchange", "infer.gpu.small", json.dumps(job))
        stop = threading.Event()
        timer = threading.Timer(10, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        engine = Engine("", {}, cpu=True)
        process = local.process_batch

        def handle(*args):
            process(*args)
            if cache.exists("done:" + job_id):
                stop.set()

        with patch("worker.local.process_batch", side_effect=handle), \
                patch("redis.Redis", return_value=cache), \
                patch("pika.ConnectionParameters", return_value=params):
            local.consume(engine, 8, 3, stop)
        self.assertEqual(json.loads(cache.get("result:" + job_id))["result"], [6, 14])
        self.assertGreater(cache.ttl("worker:local"), 0)
        self.assertEqual(channel.queue_declare("gpu.small", passive=True).method.message_count, 0)
