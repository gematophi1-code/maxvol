import asyncio
import hashlib
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from aiohttp import ClientTimeout, web

API = "https://api.github.com/repos/gematophi1-code/maxvol/releases"
PANEL = ("launcher.py", "vps.py", "telegram_panel.py", "monitor.html", "usage_stats.py",
         "youtube_session.py", "release_control.py")
LIMIT = 4 * 1024**2


def number(tag):
    return tuple(map(int, tag[1:].split(".")))


def catalog(entries, pattern):
    versions = {}
    for item in entries:
        tag = item.get("tag_name", "")
        if item.get("prerelease") or item.get("draft") or len(tag) > 40 or not pattern.fullmatch(tag):
            continue
        asset = next((a for a in item.get("assets", []) if a.get("name") == "maxvol-release.zip"), {})
        versions[tag] = {"notes": (item.get("body") or item.get("name") or tag)[:900],
                         "digest": asset.get("digest") or ""}
    return dict(sorted(versions.items(), key=lambda pair: number(pair[0]), reverse=True))


async def snapshot():
    try:
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/python3", "-I", "/usr/local/lib/maxvol/snapshot_vps.py", "capture",
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            if await asyncio.wait_for(proc.wait(), 300) == 0:
                return
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    except (OSError, asyncio.TimeoutError):
        pass
    raise web.HTTPServiceUnavailable(text="Не удалось создать резервную копию. Обновление отменено.")


async def download(client, version, digest):
    url = f"https://github.com/gematophi1-code/maxvol/releases/download/{version}/maxvol-release.zip"
    async with client.get(url, timeout=ClientTimeout(total=60)) as response:
        response.raise_for_status()
        data = bytearray()
        async for part in response.content.iter_chunked(65536):
            data.extend(part)
            if len(data) > LIMIT:
                raise ValueError("Archive too large")
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Wrong release digest")
    return bytes(data)


def unpack(raw, folder, files=PANEL):
    with zipfile.ZipFile(BytesIO(raw)) as z:
        if sum(i.file_size for i in z.infolist()) > LIMIT or len(set(z.namelist())) != len(z.namelist()):
            raise ValueError("Invalid archive")
        for name in files:
            payload = z.read(name)
            if name.endswith(".py"):
                compile(payload, name, "exec")
            (folder / name).write_bytes(payload)


def stage(root, raw):
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        unpack(raw, folder)
        subprocess.run([sys.executable, "-B", "-c", "import launcher; launcher.create_app(True)"],
                       cwd=tmp, check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (folder / "rollback").mkdir()
        for name in PANEL:
            (folder / "rollback" / name).write_bytes((root / name).read_bytes())
        folder.rename(root / ".panel-next")


def switch(root):
    # Re-exec with the old guard in memory so import errors in the new code are recoverable.
    guard = """
import asyncio, os, sys, shutil
from pathlib import Path
root = Path.cwd()
folder = root / ".panel-next"
try:
    for name in files:
        (folder / name).replace(root / name)
    import launcher
    asyncio.run(launcher.main())
finally:
    if folder.exists():
        for name in files:
            shutil.copyfile(folder / "rollback" / name, root / name)
        shutil.rmtree(folder)
        os.execv(sys.executable, [sys.executable, "-u", "launcher.py", "--server"])
"""
    os.execv(sys.executable, [sys.executable, "-u", "-c", "files = " + repr(PANEL) + guard, "--server"])


def mark_ready(root):
    folder = root / ".panel-next"
    if folder.exists() and not any((folder / name).exists() for name in PANEL):
        import shutil
        shutil.rmtree(root / ".panel-previous", ignore_errors=True)
        folder.rename(root / ".panel-previous")
