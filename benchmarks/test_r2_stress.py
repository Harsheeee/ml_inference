"""Offline checks for the R2 benchmark's per-request safety controls."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from benchmarks.r2_stress import Budget, TestEngine
from worker.engine import Engine


class BudgetTests(unittest.TestCase):
    def test_parallel_gets_cannot_spend_delete_budget(self):
        budget = Budget({"GET": 15, "DELETE": 1})

        def attempt(_):
            try:
                budget.before_send(SimpleNamespace(method="GET"))
                return True
            except RuntimeError:
                return False

        with ThreadPoolExecutor(16) as pool:
            self.assertEqual(sum(pool.map(attempt, range(200))), 15)
        budget.before_send(SimpleNamespace(method="DELETE"))
        for method in ["POST", "GET", "DELETE"]:
            with self.assertRaises(RuntimeError):
                budget.before_send(SimpleNamespace(method=method))
        self.assertEqual(dict(budget.used), {"GET": 15, "DELETE": 1})

    def test_session_cache_modes(self):
        engine = TestEngine.__new__(TestEngine)
        engine.version = "temporary"
        engine.sessions = {}
        loads = Mock()

        def session(self, job):
            key = job["version_id"]
            if key not in self.sessions:
                self.sessions[key] = loads()
            return self.sessions[key]

        with patch.object(Engine, "session", session):
            for engine.cold in [True, True, False, False]:
                engine.session({"model": "demo/digits"})
        self.assertEqual(loads.call_count, 2)
