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

    def test_nearest_rank_and_throughput(self):
        from benchmarks.r2_stress import summary
        from unittest.mock import patch
        with patch("benchmarks.r2_stress.perf_counter", return_value=12):
            report = summary(list(range(100, 0, -1)), 10, 4)
        self.assertEqual(report["rps"], 50)
        for q in (50, 95, 99, 100):
            self.assertEqual(report[f"p{q}_ms"], q)

    def test_prediction_tolerance(self):
        from benchmarks.stress import matches
        self.assertTrue(matches({"status":"completed","result":[1.0001]}, [1]))
        for result in [[], [1, 1], [float("nan")], [1.1]]:
            self.assertFalse(matches({"status":"completed","result":result}, [1]))
        self.assertFalse(matches({"status":"failed","result":[1]}, [1]))
