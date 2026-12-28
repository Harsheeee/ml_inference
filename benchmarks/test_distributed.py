import json
from pathlib import Path
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from benchmarks.distributed import summary
from benchmarks.fleet_probe import Probe, package
from worker.gateway import gateway


class DistributedTests(unittest.IsolatedAsyncioTestCase):
    def test_nearest_rank_and_throughput(self):
        result = summary([n/1000 for n in range(100, 0, -1)], 4)
        self.assertEqual(result["rps"], 25)
        self.assertEqual([result[f"p{n}_ms"] for n in (50, 95, 99)], [50, 95, 99])

    def test_private_isolated_package(self):
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path)
            package(folder, "owner", "https://example.trycloudflare.com", "once")
            meta = json.loads((folder/"kernel-metadata.json").read_text())
            self.assertTrue(meta["is_private"])
            self.assertEqual(meta["id"], "owner/ml-inference-t4-benchmark")
            self.assertIn("os.kill(", (folder/meta["code_file"]).read_text())
            self.assertNotIn("os.kill(", Path("remote_worker.ipynb").read_text())

    async def test_only_interrupt_one_demo_batch_and_require_confirmation(self):
        probe = Probe()
        probe.arm = True
        upstream = web.Application()
        models = iter(["owner/remote", "demo/remote-double", "demo/remote-double"])

        async def pull(request):
            return web.json_response([{"model": next(models), "job_id": "abc", "attempt": 0}])

        upstream.router.add_post("/internal/jobs/pull", pull)
        async with TestServer(upstream) as server:
            app = gateway("once", "secret", str(server.make_url("/")).rstrip("/"),
                          pull_limit=probe.limit)
            app.middlewares.append(probe.observe)
            app.router.add_post("/confirmed", probe.confirm)
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/enroll", headers={"X-Enrollment-Code": "once"})
                auth = {"X-Worker-ID": "one", "X-Worker-Secret": (await r.json())["token"]}
                for expected in (False, True, False):
                    r = await client.post("/internal/jobs/pull", headers=auth)
                    self.assertEqual("probe" in (await r.json())[0], expected)
                self.assertEqual(probe.lost, {"abc"})
                r = await client.post("/confirmed", json={"nonce": "wrong"})
                self.assertEqual(r.status, 403)
                self.assertFalse(probe.confirmed)
                r = await client.post("/confirmed", json={"nonce": probe.nonce})
                self.assertEqual(r.status, 204)
                self.assertTrue(probe.confirmed)
