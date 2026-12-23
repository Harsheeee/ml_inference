"""Build a self-contained notebook without copying .env or local outputs."""
import json
from pathlib import Path


def build():
    cells = []

    def code(source):
        cells.append(dict(cell_type="code", execution_count=None, metadata={}, outputs=[],
                          source=source.splitlines(keepends=True)))

    code("""# Enable a GPU and Internet access before running these cells.
!nvidia-smi
%pip install -q onnx onnxruntime-gpu nvidia-ml-py requests python-dotenv
from pathlib import Path
Path("worker").mkdir(exist_ok=True)
Path("worker/__init__.py").touch()
""")
    for name in ("fixture.py", "engine.py", "remote.py"):
        code(f"%%writefile worker/{name}\n" + Path("worker", name).read_text())
    code("""from getpass import getpass
import os
from worker.remote import main
os.environ["CONTROL_URL"] = input("Your HTTPS tunnel URL ").strip()
os.environ["WORKER_SECRET"] = getpass("Worker secret ")
main()
""")
    notebook = dict(nbformat=4, nbformat_minor=4,
                    metadata={"kernelspec": {"display_name": "Python 3", "name": "python3",
                                             "language": "python"}}, cells=cells)
    Path("remote_worker.ipynb").write_text(json.dumps(notebook, indent=1) + "\n")


if __name__ == "__main__":
    build()
