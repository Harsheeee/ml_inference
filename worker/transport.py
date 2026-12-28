"""Manage the local worker-only relay and its temporary HTTPS tunnel."""
from contextlib import contextmanager
import secrets
import signal
import subprocess
import sys


@contextmanager
def relay(tier="gpu.t4"):
    ticket = secrets.token_urlsafe(32)
    command = [sys.executable, "-m", "worker.gateway"]
    if tier != "gpu.t4":
        command.extend(["--tier", tier])
    proc = subprocess.Popen(command,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        proc.stdin.write(ticket + "\n")
        proc.stdin.close()
        port = proc.stdout.readline().strip()
        if not port.isdigit():
            raise SystemExit("Worker relay failed to start")
        yield port, ticket
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@contextmanager
def tunnel(port):
    proc = subprocess.Popen([sys.executable, "tunnel.py", "--port", port], stdout=subprocess.PIPE, text=True)
    try:
        for line in proc.stdout:
            if line.startswith("https://"):
                yield line.strip(), proc
                return
        raise SystemExit("Could not establish a verified HTTPS tunnel")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
