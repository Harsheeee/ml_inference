import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from worker.gateway import gateway


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_single_use_and_assignment_scope(self):
        upstream = web.Application()
        received = []

        async def dispatch(request):
            received.append((request.path_qs, request.headers.get("X-Worker-Secret")))
            if request.path.endswith("/pull"):
                return web.json_response([{"version_id": "abc"}])
            return web.json_response({})

        upstream.router.add_route("*", "/{path:.*}", dispatch)
        async with TestServer(upstream) as backend:
            app = gateway("once", "permanent", str(backend.make_url("/")).rstrip("/"))
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.post("/enroll")).status, 401)
                headers = {"X-Enrollment-Code": "once"}
                response = await client.post("/enroll", headers=headers)
                token = (await response.json())["token"]
                self.assertNotEqual(token, "permanent")
                self.assertEqual((await client.post("/enroll", headers=headers)).status, 401)
                self.assertEqual((await client.post("/internal/jobs/pull")).status, 401)
                self.assertEqual((await client.post("/v1/models/me/test/predict")).status, 404)
                auth = {"X-Worker-ID": "first", "X-Worker-Secret": token}
                path = "/internal/models/abc"
                self.assertEqual((await client.get(path, headers=auth)).status, 403)
                self.assertEqual(received, [])
                pull = await client.post("/internal/jobs/pull?queue=gpu.small", headers=auth)
                self.assertEqual(pull.status, 200)
                self.assertEqual(received, [("/internal/jobs/pull?queue=gpu.t4&max_batch=8",
                                             "permanent")])
                self.assertEqual((await client.get(path, headers=auth)).status, 200)
                auth["X-Worker-ID"] = "second"
                self.assertEqual((await client.get(path, headers=auth)).status, 403)

    async def test_probe_limits_only_authenticated_pulls(self):
        calls = []

        async def pull(request):
            calls.append(request.query["max_batch"])
            return web.json_response([])

        upstream = web.Application()
        upstream.router.add_post("/internal/jobs/pull", pull)
        async with TestServer(upstream) as backend:
            app = gateway("once", "secret", str(backend.make_url("/")).rstrip("/"),
                          pull_limit=lambda worker: int(worker == "first"))
            async with TestClient(TestServer(app)) as client:
                path = "/internal/jobs/pull?max_batch=8"
                self.assertEqual((await client.post(path)).status, 401)
                response = await client.post("/enroll", headers={"X-Enrollment-Code": "once"})
                token = (await response.json())["token"]
                for worker in ("first", "second"):
                    auth = {"X-Worker-ID": worker, "X-Worker-Secret": token}
                    self.assertEqual(await (await client.post(path, headers=auth)).json(), [])
                self.assertEqual(calls, ["1"])
