"""Start a temporary tunnel and verify HTTPS before sharing a worker URL."""
import argparse
import ipaddress
from urllib.parse import urlsplit
from pathlib import Path
import re
import subprocess
import tempfile
import time

import requests


def probe(url):
    """Check the unauthenticated endpoint, allowing for local negative DNS caching."""
    path = url + "/v1/models"
    try:
        response = requests.get(path, timeout=4, allow_redirects=False)
        return response.status_code == 401 and response.text.strip() == "unauthorized"
    except requests.ConnectionError:
        host = urlsplit(url).hostname
        answer = requests.get("https://dns.google/resolve", params={"name": host, "type": "A"},
                              timeout=4).json()
        for record in answer.get("Answer", []):
            if record["type"] != 1:
                continue
            ip = ipaddress.IPv4Address(record["data"])
            if not ip.is_global:
                continue
            # Keep normal TLS hostname verification and never transmit credentials.
            result = subprocess.run(["curl", "-q", "--silent", "--max-time", "5",
                                     "--resolve", f"{host}:443:{ip}", "-w", "%{http_code}",
                                     path], capture_output=True, text=True)
            if result.returncode == 0 and result.stdout == "unauthorized\n401":
                print("Public DNS and HTTPS verified. Local DNS still pending.", flush=True)
                return True
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="stop after readiness check")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    origin = f"http://127.0.0.1:{args.port}"
    if requests.get(origin + "/v1/models", timeout=3).status_code != 401:
        raise SystemExit("Expected authenticated local API")
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "tunnel.log"
        with log.open("wb") as output:
            process = subprocess.Popen([".venv/bin/cloudflared", "tunnel", "--no-autoupdate", "--protocol", "http2",
                                        "--url", origin], stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 85
            reason = "no quick tunnel hostname issued"
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise SystemExit("cloudflared exited during startup")
                time.sleep(2)
                match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com\b", log.read_text())
                if not match:
                    continue
                url = match.group()
                try:
                    ready = probe(url)
                except requests.RequestException as error:
                    reason = type(error).__name__
                    continue
                if ready:
                    print("Authenticated API reachable over HTTPS", flush=True)
                    if not args.check:
                        print(url, flush=True)
                        process.wait()
                    return
                reason = "DNS or authenticated API unreachable"
            raise SystemExit("Tunnel readiness failed: " + reason)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
