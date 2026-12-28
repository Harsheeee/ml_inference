"""Exclusive GPU benchmark relay. Only the disposable notebook has fault injection."""
from contextlib import ExitStack
import asyncio
import json
from pathlib import Path
import secrets
import tempfile
import time

from aiohttp import web
import requests
from dotenv import dotenv_values

import kaggle_worker as kaggle
from worker.gateway import gateway


QUEUE_SECONDS = 1800


def package(folder, username, url, ticket):
    kaggle.package(folder, username, url, ticket)
    meta = folder / "kernel-metadata.json"
    settings = json.loads(meta.read_text())
    settings.update(id=username + "/ml-inference-t4-benchmark", title="ML Inference T4 Benchmark")
    meta.write_text(json.dumps(settings))
    path = folder / settings["code_file"]
    notebook = json.loads(path.read_text())

    startup = notebook["cells"][-1]["source"]
    if not startup[1].startswith("expires = "):
        raise ValueError("Review notebook enrollment deadline")
    startup[1] = f"expires = {int(time.time()) + QUEUE_SECONDS}\n"

    def edit(name, old, new):
        cell, = [c for c in notebook["cells"] if c["source"][0].startswith("%%writefile worker/"+name)]
        source = "".join(cell["source"])
        if source.count(old) != 1:
            raise ValueError("Worker changed. Review benchmark instrumentation.")
        source = source.replace(old, new)
        compile(source.split("\n", 1)[1], name, "exec")
        cell["source"] = source.splitlines(True)

    edit("remote.py", "            batch = [", """            if jobs[0].get("probe"):
                from pathlib import Path
                Path(f"/tmp/probe-{os.getpid()}").write_text(jobs[0]["probe"])
                os.kill(os.getpid(), 9)
            batch = [""")
    edit("fleet.py", "            if any(child.poll()", """            for child in children.copy():
                if child.poll() == -9:
                    from pathlib import Path
                    import requests
                    nonce = Path(f"/tmp/probe-{child.pid}").read_text()
                    requests.post(url + "/confirmed", json={"nonce": nonce}, timeout=10,
                                  allow_redirects=False).raise_for_status()
                    children.remove(child)
            if any(child.poll()""")
    # Check exit codes on the next iteration to avoid racing the supervisor.
    edit("fleet.py", "if any(child.poll() not in (None, 0)", "if any(child.returncode not in (None, 0)")
    path.write_text(json.dumps(notebook))


class Probe:
    def __init__(self):
        self.workers = []
        self.gpus = 2
        self.batch = 8
        self.events = []
        self.arm = self.confirmed = False
        self.victim = None
        self.lost = set()
        self.nonce = secrets.token_hex(32)

    def limit(self, worker):
        if worker not in self.workers:
            self.workers.append(worker)
        return self.batch if worker in self.workers[:self.gpus] else 0

    async def confirm(self, request):
        nonce = (await request.json()).get("nonce")
        if self.confirmed or nonce != self.nonce or not self.lost:
            raise web.HTTPForbidden()
        self.confirmed = True
        print("SIGKILL confirmed by benchmark supervisor", flush=True)
        return web.Response(status=204)

    @web.middleware
    async def observe(self, request, handler):
        response = await handler(request)
        if request.path == "/internal/jobs/pull" and response.status == 200:
            jobs = json.loads(response.body)
            if jobs:
                worker = self.workers.index(request.headers["X-Worker-ID"])
                self.events.append((worker, [(j["job_id"], j["attempt"]) for j in jobs]))
                if self.arm and all(j["model"] == "demo/remote-double" for j in jobs):
                    self.arm = False
                    self.victim = worker
                    self.lost = {j["job_id"] for j in jobs}
                    self.start = time.monotonic()
                    jobs[0]["probe"] = self.nonce
                    return web.json_response(jobs)
        return response


def require_idle():
    response = requests.get("http://127.0.0.1:9108/metrics", timeout=6)
    response.raise_for_status()
    lines = set(response.text.splitlines())
    required = {"inference_leases 0"}
    for tier in ("gpu.small", "gpu.t4"):
        required.add('inference_queue_ready{queue="' + tier + '"} 0')
        required.add('inference_workers{tier="' + tier + '"} 0')
    if not required <= lines:
        raise SystemExit("Stop local and remote workers and drain both tiers first")


async def main():
    env = dotenv_values(".env")
    require_idle()
    if env["R2_ENABLED"] != "false":
        raise SystemExit("Require R2 disabled")
    probe = Probe()
    ticket = secrets.token_urlsafe(32)
    app = gateway(ticket, env["WORKER_SECRET"], pull_limit=probe.limit,
                  enrollment_seconds=QUEUE_SECONDS)
    app.middlewares.append(probe.observe)
    app.router.add_post("/confirmed", probe.confirm)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        with ExitStack() as stack:
            url, proc = await asyncio.to_thread(stack.enter_context, kaggle.tunnel(str(runner.addresses[0][1])))
            with tempfile.TemporaryDirectory() as folder:
                package(Path(folder), env["KAGGLE_USERNAME"], url, ticket)
                await asyncio.to_thread(kaggle.cli, env, "push", "-p", folder,
                                        "--accelerator", "NvidiaTeslaT4", "--timeout", "1800")
            async with asyncio.timeout(QUEUE_SECONDS):
                while len(probe.workers) < 2:
                    if proc.poll() is not None:
                        raise RuntimeError("Tunnel closed")
                    await asyncio.sleep(2)
            print("Two GPU workers pulling", flush=True)
            from benchmarks.distributed import run
            await run(probe)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
