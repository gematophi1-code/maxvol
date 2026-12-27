"""Run as maxvol on Ubuntu. The fetch account can only export encrypted files."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path("/opt/maxvol")
STORE = Path("/var/lib/maxvol-recovery")
RECIPIENT = Path("/etc/maxvol-recipient.txt")
RUNTIME = """bot.py audio.py youtube_session.py spotify.py vk_music.py monitor.py usage_stats.py
resources.py recovery.py monitor.html docker-entrypoint.sh requirements.txt""".split()
HOST = RUNTIME + """launcher.py vps.py telegram_panel.py docker-compose.yml Dockerfile .dockerignore
.env.example maxvol-panel.service DEPLOY.md MONITOR.md .env .panel.env""".split()
STATE = ["usage.json", "queues.json"]
LIMIT = 32 * 1024 * 1024


def docker(*args):
    return subprocess.check_output(["docker", *args], cwd=ROOT, timeout=30, stderr=subprocess.PIPE)


def read_container(cid, name):
    payload = docker("cp", cid + ":/app/" + name, "-")
    with tarfile.open(fileobj=BytesIO(payload), mode="r:") as archive:
        item = archive.next()
        if not item or not item.isfile() or item.size > LIMIT:
            raise ValueError("Unexpected container file: " + name)
        return archive.extractfile(item).read()


def bundle(stamp):
    cid = docker("compose", "ps", "-aq", "bot").decode().strip()
    if not cid or "\n" in cid:
        raise RuntimeError("Expected one bot container")
    image = docker("inspect", "-f", "{{.Image}}", cid).decode().strip()
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in HOST:
            path = ROOT / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size > LIMIT:
                raise ValueError("Invalid host file: " + name)
            z.writestr("host/" + name, path.read_bytes())
        if (ROOT / "release_control.py").is_file():
            z.writestr("host/release_control.py", (ROOT / "release_control.py").read_bytes())
        for name in RUNTIME:
            z.writestr("runtime/" + name, read_container(cid, name))
        for name in STATE:
            try:
                raw = read_container(cid, "logs/" + name)
            except subprocess.CalledProcessError as exc:
                if name == "queues.json" and b"Could not find the file" in exc.stderr:
                    continue
                raise
            if not isinstance(json.loads(raw), dict):
                raise ValueError("Invalid state: " + name)
            z.writestr("state/" + name, raw)
        z.writestr("manifest.json", json.dumps(dict(format=1, created=stamp.isoformat(), image=image)))
    if docker("compose", "ps", "-aq", "bot").decode().strip() != cid:
        raise RuntimeError("Bot changed during backup")
    if len(buf.getvalue()) > LIMIT:
        raise ValueError("Snapshot too large")
    return buf.getvalue()


def snapshots():
    return sorted(p for p in STORE.glob("maxvol-????-??-??.zip.age") if p.is_file() and not p.is_symlink())


def capture():
    stamp = datetime.now(timezone(timedelta(hours=3)))
    raw = bundle(stamp)
    data = subprocess.check_output(["age", "-r", RECIPIENT.read_text().strip()],
                                   input=raw, timeout=60)
    if not data.startswith(b"age-encryption.org/v1"):
        raise ValueError("Unexpected encryption output")
    target = STORE / f"maxvol-{stamp.date()}.zip.age"
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o640)
    tmp.replace(target)
    for old in snapshots()[:-7]:
        old.unlink()
    print("Snapshot complete", target.name)


def export():
    with zipfile.ZipFile(sys.stdout.buffer, "w") as transport:
        for path in snapshots()[-7:]:
            transport.writestr(path.name, path.read_bytes())


if __name__ == "__main__":
    if sys.argv[1:] == ["export"]:
        export()
    elif sys.argv[1:] == ["capture"]:
        capture()
    else:
        raise SystemExit(2)
