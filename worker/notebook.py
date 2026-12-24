"""Generate a clean notebook. No .env values or cell outputs are included."""
import json
from pathlib import Path


def build(target=Path("remote_worker.ipynb"), origin="", expires=0, ticket=""):
    cells = []

    def code(source):
        cells.append(dict(cell_type="code", execution_count=None, metadata={}, outputs=[],
                          source=source.splitlines(keepends=True)))

    code("""# Private notebook. Enable GPU and Internet. Attach WORKER_SECRET under Add-ons > Secrets.
import subprocess
import sys
from pathlib import Path

subprocess.run(["nvidia-smi", "-L"], check=True)
cuda = subprocess.check_output(
    [sys.executable, "-c", "import torch; print(torch.version.cuda)"], text=True
).strip().split(".")[0]
runtime = {"12": "1.22.0", "13": "1.32.0"}.get(cuda)
if not runtime:
    raise RuntimeError("Select a GPU image with CUDA 12 or 13")
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "onnx>=1.18,<2",
                "onnxruntime-gpu==" + runtime, "nvidia-ml-py", "requests", "python-dotenv"],
               check=True)
Path("worker").mkdir(exist_ok=True)
Path("worker/__init__.py").touch()
""")
    for name in ("fixture.py", "engine.py", "remote.py", "fleet.py"):
        code(f"%%writefile worker/{name}\n" + Path(__file__).with_name(name).read_text())
    code(f"origin = {origin!r}\nexpires = {expires}\nticket = {ticket!r}\n" + """
import time
from getpass import getpass
from worker.fleet import launch
from worker.remote import validate_origin

def start():
    if origin and time.time() >= expires:
        raise RuntimeError("Deployment expired. Start a fresh tunnel and redeploy.")
    url = origin or input("Paste your currently running HTTPS tunnel URL ").strip().rstrip("/")
    validate_origin(url)
    if ticket:
        import requests
        response = requests.post(url + "/enroll", headers={"X-Enrollment-Code": ticket},
                                 timeout=12, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError("Run expired or already enrolled. Redeploy from the laptop.")
        launch(url, response.json()["token"], minutes=30, max_gpus=2)
        return
    try:
        from kaggle_secrets import UserSecretsClient
    except ImportError:
        secret = getpass("Worker secret ")
    else:
        try:
            secret = UserSecretsClient().get_secret("WORKER_SECRET")
        except Exception:
            raise RuntimeError("Attach WORKER_SECRET in Add-ons > Secrets and retry.") from None
    launch(url, secret, minutes=30, max_gpus=2)

start()
""")
    notebook = dict(nbformat=4, nbformat_minor=4,
                    metadata={"kernelspec": {"display_name": "Python 3", "name": "python3",
                                             "language": "python"}}, cells=cells)
    target.write_text(json.dumps(notebook, indent=1) + "\n")


if __name__ == "__main__":
    build()
