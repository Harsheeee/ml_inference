import io
import os
import unittest
from unittest.mock import Mock, patch

from worker import enroll


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.origin = "https://worker.example"
        self.enterContext(patch.dict(os.environ, CONTROL_URL=self.origin, WORKER_SECRET="old"))
        self.enterContext(patch("sys.stdin", io.StringIO("temporary-ticket\n")))
        self.post = self.enterContext(patch("worker.enroll.requests.post"))
        self.start = self.enterContext(patch("worker.enroll.remote.main"))

    def test_ticket_exchanged_for_cpu_session(self):
        self.post.return_value = Mock(status_code=200)
        self.post.return_value.json.return_value = {"token": "session-secret"}
        enroll.main()
        self.post.assert_called_once_with(self.origin + "/enroll", timeout=12, allow_redirects=False,
                                          headers={"X-Enrollment-Code": "temporary-ticket"})
        self.start.assert_called_once_with()
        self.assertEqual(os.environ["WORKER_SECRET"], "session-secret")
        self.assertEqual(os.environ["WORKER_TIER"], "cpu.remote")
        self.assertEqual(os.environ["WORKER_CPU"], "1")
        self.assertEqual(os.environ["WORKER_MINUTES"], "9")

    def test_rejected_ticket_and_redirect_never_start_worker(self):
        for status in (302, 401, 503):
            with self.subTest(status=status):
                self.post.return_value = Mock(status_code=status)
                with self.assertRaisesRegex(SystemExit, "enrollment failed"):
                    enroll.main()
                self.start.assert_not_called()
                self.assertEqual(os.environ["WORKER_SECRET"], "old")

    def test_insecure_origin_rejected_before_ticket_exchange(self):
        os.environ["CONTROL_URL"] = "http://worker.example"
        with self.assertRaises(ValueError):
            enroll.main()
        self.post.assert_not_called()
        self.start.assert_not_called()
