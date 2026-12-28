"""Local TLS relay and the actual EC2 worker payload, invoked by the Go integration test."""
import asyncio
import io
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile
import zipfile

from aiohttp import ClientSession, web

from aws_worker import bundle
from worker.gateway import gateway


async def run(base, folder):
    cert, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], stderr=subprocess.DEVNULL, check=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    ticket = secrets.token_urlsafe(32)
    app = gateway(ticket, os.environ["WORKER_SECRET"], upstream=base, tier="cpu.remote")
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx).start()
    origin = "https://127.0.0.1:" + str(runner.addresses[0][1])
    with zipfile.ZipFile(io.BytesIO(bundle())) as archive:
        archive.extractall(folder)
    worker = await asyncio.create_subprocess_exec(
        os.environ.get("TEST_CPU_PYTHON", sys.executable), "-m", "worker.enroll", cwd=folder,
        env={"CONTROL_URL": origin, "REQUESTS_CA_BUNDLE": str(cert), "HOME": str(folder)},
        stdin=asyncio.subprocess.PIPE)
    try:
        worker.stdin.write((ticket+"\n").encode())
        worker.stdin.close()
        async with ClientSession(headers={"Authorization": "Bearer "+os.environ["API_KEY"]}) as client:
            async with client.post(base+"/v1/models/demo/cpu-double/predict",
                                   json={"inputs": [3, -7, 0.5]}) as response:
                assert response.status == 202
                job = (await response.json())["job_id"]
            async with asyncio.timeout(30):
                while worker.returncode is None:
                    async with client.get(base+"/v1/jobs/"+job) as reply:
                        record = await reply.json()
                    if record["status"] == "completed":
                        assert record["result"] == [6, -14, 1]
                        return
                    assert record["status"] in ("queued", "processing")
                    await asyncio.sleep(.2)
            raise RuntimeError("Remote CPU worker exited")
    finally:
        if worker.returncode is None:
            worker.terminate()
        await worker.wait()
        await runner.cleanup()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(run(sys.argv[1], Path(folder)))
