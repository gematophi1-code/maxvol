"""Download validated anonymous counters through the restricted panel key."""
from datetime import date
from http.client import HTTPResponse
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile

from usage_stats import now, validated_days


ROOT = Path(__file__).resolve().parent
REQUEST = b"GET /api/usage HTTP/1.1\r\nHost: 127.0.0.1:8768\r\nConnection: close\r\n\r\n"


class Reply:
    def __init__(self, data):
        self.data = data

    def makefile(self, mode):
        return BytesIO(self.data)


def fetch():
    ssh = str(Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe") if os.name == "nt" else "ssh"
    data = subprocess.check_output([
        ssh, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10", "-W", "127.0.0.1:8768", "maxvol-panel"
    ], input=REQUEST, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    with HTTPResponse(Reply(data)) as response:
        response.begin()
        if response.status != 200:
            raise RuntimeError(f"MAXVOL HTTP {response.status}")
        return response.read()


def atomic_json(path, data):
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(tmp.name)
    try:
        with tmp:
            tmp.write(json.dumps(data, sort_keys=True).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        if json.loads(temp.read_bytes()) != data:
            raise ValueError("Backup verification failed")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def save(raw, folder):
    report = json.loads(raw)
    day, days = validated_days(report)
    folder.mkdir(exist_ok=True, mode=0o700)
    path = folder / f"usage-{day}.json"
    atomic_json(path, days)
    return path


def run(folder):
    folder.mkdir(exist_ok=True, mode=0o700)
    status = folder / "last-run.json"
    stamp = now().isoformat(timespec="seconds")
    try:
        raw = fetch()
        report = json.loads(raw)
        if (report["failed"] is False and report["days"] == {} and
                date.fromisoformat(report["today"]) == now().date() and not any(folder.glob("usage-*.json"))):
            atomic_json(status, {"time": stamp, "status": "empty"})
            print("Connected. Waiting for the first counters.")
            return
        path = save(raw, folder)
        atomic_json(status, {"time": stamp, "status": "ok", "file": path.name,
                             "days": len(report["days"])})
        print(path)
    except Exception as exc:
        atomic_json(status, {"time": stamp, "status": "failed", "error": type(exc).__name__})
        raise


if __name__ == "__main__":
    run(ROOT / "backups")
