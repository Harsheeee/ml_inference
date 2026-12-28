"""Loopback relay for one private notebook run. Only expose worker operations."""
import asyncio
import json
import secrets
import sys
import time

from aiohttp import ClientSession, ClientTimeout, ClientError, web
from dotenv import dotenv_values


def gateway(ticket, worker_secret, upstream="http://127.0.0.1:8000", *,
            pull_limit=None, enrollment_seconds=900, tier="gpu.t4"):
    if tier not in ("gpu.t4", "cpu.remote"):
        raise ValueError("Invalid worker tier")
    app = web.Application(client_max_size=4*1024*1024)
    expires = time.monotonic() + enrollment_seconds
    session = None
    permitted = set()
    client_key = web.AppKey("client", ClientSession)

    async def client_context(app):
        async with ClientSession(timeout=ClientTimeout(total=10)) as client:
            app[client_key] = client
            yield

    app.cleanup_ctx.append(client_context)

    async def exchange(request):
        nonlocal session
        value = request.headers.get("X-Enrollment-Code", "")
        if (session is not None or time.monotonic() >= expires or not value.isascii()
                or not ticket or not secrets.compare_digest(value, ticket)):
            raise web.HTTPUnauthorized()
        session = secrets.token_urlsafe(32)
        return web.json_response({"token": session}, headers={"Cache-Control": "no-store"})

    async def probe(request):
        return web.Response(status=401, text="unauthorized\n")

    async def forward(request):
        value = request.headers.get("X-Worker-Secret", "")
        if not session or not value.isascii() or not secrets.compare_digest(value, session):
            raise web.HTTPUnauthorized()
        worker = request.headers.get("X-Worker-ID", "")
        if not worker or len(worker) > 100:
            raise web.HTTPBadRequest()
        version = request.match_info.get("version")
        if version and (worker, version) not in permitted:
            raise web.HTTPForbidden()
        headers = {"X-Worker-ID": worker, "X-Worker-Tier": tier, "X-Worker-Secret": worker_secret,
                   "Content-Type": "application/json"}
        path = request.path
        if path == "/internal/jobs/pull":
            limit = 8 if pull_limit is None else pull_limit(worker)
            if limit == 0:
                return web.json_response([])
            path += f"?queue={tier}&max_batch={limit}"
        try:
            async with request.app[client_key].request(
                    request.method, upstream + path, headers=headers,
                    data=await request.read(), allow_redirects=False) as response:
                data = await response.read()
                if response.status == 200 and request.path == "/internal/jobs/pull":
                    for job in json.loads(data):
                        if job.get("version_id"):
                            permitted.add((worker, job["version_id"]))
                return web.Response(status=response.status, body=data,
                                    headers={"Cache-Control": "no-store"},
                                    content_type=response.content_type)
        except (ClientError, TimeoutError):
            raise web.HTTPBadGateway() from None

    app.router.add_get("/v1/models", probe)
    app.router.add_post("/enroll", exchange)
    for route in ("workers/heartbeat", "jobs/pull", "jobs/renew", "jobs/complete"):
        app.router.add_post("/internal/" + route, forward)
    app.router.add_get("/internal/models/{version:[a-f0-9-]+}", forward, allow_head=False)
    return app


async def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--tier", choices=["gpu.t4", "cpu.remote"], default="gpu.t4")
    tier = parser.parse_args().tier
    ticket = sys.stdin.readline().strip()
    runner = web.AppRunner(gateway(ticket, dotenv_values(".env")["WORKER_SECRET"], tier=tier,
                                   enrollment_seconds=300 if tier == "cpu.remote" else 900),
                           access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        print(runner.addresses[0][1], flush=True)
        await asyncio.sleep(3900)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
