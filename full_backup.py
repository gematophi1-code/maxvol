"""Fetch only encrypted snapshots. Decrypt and validate in memory, never print payloads."""
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile
import zipfile

from pyrage import decrypt, x25519

from backup import ROOT, atomic_json
from snapshot_vps import HOST, RUNTIME, LIMIT
from usage_stats import now

KEYS = Path.home() / ".ssh" / "maxvol-recovery"
FOLDER = ROOT / "backups" / "recovery"
NAME = re.compile(r"maxvol-(\d{4}-\d{2}-\d{2})\.zip\.age")


def identity():
    return x25519.Identity.from_str((KEYS / "recovery.key").read_text("ascii").strip())


def fetch():
    ssh = str(Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe") if os.name == "nt" else "ssh"
    return subprocess.check_output([
        ssh, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=12", "-o", "IdentitiesOnly=yes", "-i", str(KEYS / "fetch"),
        "-l", "maxvol-fetch", "maxvol", "export"
    ], stdin=subprocess.DEVNULL, timeout=100, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


def verify(encrypted, key):
    raw = decrypt(encrypted, [key])
    expected = {"host/" + n for n in HOST} | {"runtime/" + n for n in RUNTIME}
    expected.update(["manifest.json", "state/usage.json"])
    with zipfile.ZipFile(BytesIO(raw)) as z:
        names = set(z.namelist())
        if (len(z.namelist()) != len(names) or not expected <= names
                or names - expected - {"state/queues.json", "host/release_control.py"}
                or sum(f.file_size for f in z.infolist()) > 4 * LIMIT or z.testzip()):
            raise ValueError("Invalid snapshot structure")
        manifest = json.loads(z.read("manifest.json"))
        if manifest["format"] != 1 or not re.fullmatch("sha256:[0-9a-f]{64}", manifest["image"]):
            raise ValueError("Unknown format or image")
        stamp = datetime.fromisoformat(manifest["created"])
        if not stamp.tzinfo:
            raise ValueError("Missing timezone")
        for path in ["state/usage.json", "state/queues.json"]:
            if path in names and not isinstance(json.loads(z.read(path)), dict):
                raise ValueError("Invalid state")
        for path in ["host/.env", "host/.panel.env"]:
            if not z.read(path).strip():
                raise ValueError("Empty config")
    return stamp, raw


def sync(folder, transport, key):
    found = []
    with zipfile.ZipFile(BytesIO(transport)) as outer:
        if not 1 <= len(outer.infolist()) <= 7:
            raise ValueError("Expected 1 to 7 snapshots")
        for item in outer.infolist():
            match = NAME.fullmatch(item.filename)
            if not match or item.file_size > LIMIT + 1024 * 1024:
                raise ValueError("Invalid transport")
            data = outer.read(item)
            stamp, _ = verify(data, key)
            if stamp.date().isoformat() != match[1]:
                raise ValueError("Date mismatch")
            dest = folder / f"maxvol-{stamp:%Y-%m-%d_%H-%M-%S}.zip.age"
            if not dest.exists() or dest.read_bytes() != data:
                tmp = NamedTemporaryFile(dir=folder, delete=False)
                path = Path(tmp.name)
                try:
                    with tmp:
                        tmp.write(data)
                        tmp.flush()
                        os.fsync(tmp.fileno())
                    if path.read_bytes() != data:
                        raise OSError("Write verification failed")
                    path.replace(dest)
                finally:
                    path.unlink(missing_ok=True)
            found.append((stamp, dest.name))
    return max(found)


def run():
    FOLDER.mkdir(mode=0o700, parents=True, exist_ok=True)
    status = FOLDER / "last-run.json"
    try:
        stamp, filename = sync(FOLDER, fetch(), identity())
        if not -timedelta(minutes=15) <= now() - stamp <= timedelta(hours=12):
            raise ValueError("Check VPS clock and snapshot timer")
        atomic_json(status, dict(status="ok", time=now().isoformat(), file=filename,
                                 created=stamp.isoformat()))
        print("Verified", filename)
    except Exception as exc:
        atomic_json(status, dict(status="failed", time=now().isoformat(), error=type(exc).__name__))
        raise SystemExit("MAXVOL snapshot failed: " + type(exc).__name__) from None


if __name__ == "__main__":
    run()
