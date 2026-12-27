"""On Windows: restore_maxvol.py ARCHIVE [--target root@NEW_IP]. No server action by default."""
import argparse
import ast
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import zipfile

from pyrage import decrypt, x25519

# Executed only on a fresh Linux VPS. No dependencies except system Python.
STAGE = r'''
import io, os, shutil, sys, tempfile, zipfile
from pathlib import Path
def stage(raw, dest, owner):
    if dest.exists() or dest.is_symlink():
        raise FileExistsError("Target exists, refusing to overwrite it")
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        base = Path(temp) / "new"
        base.mkdir(mode=0o750)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for name in z.namelist():
                if name == "manifest.json":
                    continue
                section, filename = name.split("/")
                if section not in ("host", "runtime", "state") or not filename or filename in (".", "..") or chr(92) in filename:
                    raise ValueError("Invalid archive path")
                folder = base if section == "host" else base / ("." + section)
                folder.mkdir(exist_ok=True, mode=0o700)
                path = folder / filename
                with path.open("xb") as f:
                    f.write(z.read(name))
                path.chmod(0o600 if section == "state" or filename in (".env", ".panel.env") else 0o644)
        for filename in ("Dockerfile", ".dockerignore"):
            shutil.copy(base / filename, base / ".runtime" / filename)
        if owner is not None:
            for path in [base, *base.rglob("*")]:
                os.chown(path, *owner)
        base.rename(dest)

if __name__ == "__main__":
    import pwd
    account = pwd.getpwnam("maxvol")
    stage(sys.stdin.buffer.read(), Path("/opt/maxvol"), (account.pw_uid, account.pw_gid))
    print("MAXVOL files restored. No services started.")
'''


def verify(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = set(z.namelist())
        if len(names) != len(z.namelist()) or sum(i.file_size for i in z.infolist()) > 128 * 1024**2:
            raise ValueError("Invalid archive")
        for name in names - {"manifest.json"}:
            if not re.fullmatch(r"(host|state|runtime)/[.a-zA-Z0-9_-]+", name) or name.endswith(("/.", "/..")):
                raise ValueError("Invalid member")
        if z.testzip() or json.loads(z.read("manifest.json"))["format"] != 1:
            raise ValueError("Invalid manifest")
        for filename in ["host/.env", "host/.panel.env", "host/launcher.py", "host/docker-compose.yml",
                         "host/maxvol-panel.service", "host/Dockerfile", "host/.dockerignore",
                         "runtime/requirements.txt", "runtime/bot.py", "state/usage.json"]:
            if not z.read(filename).strip():
                raise ValueError("Missing or empty file")
        for name in names:
            if name.startswith("state/") and not isinstance(json.loads(z.read(name)), dict):
                raise ValueError("Invalid state")
            if name.endswith(".py"):
                ast.parse(z.read(name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--key", type=Path, default=Path.home()/".ssh"/"maxvol-recovery"/"recovery.key")
    parser.add_argument("--target", help="Only for a new server with a verified host key and no /opt/maxvol")
    args = parser.parse_args()
    key = x25519.Identity.from_str(args.key.read_text("ascii").strip())
    raw = decrypt(args.archive.read_bytes(), [key])
    verify(raw)
    print("MAXVOL archive verified.")
    if args.target:
        if not re.fullmatch(r"root@[a-zA-Z0-9.-]+", args.target):
            parser.error("Use root@hostname or root@IPv4")
        subprocess.run(["ssh", "-T", "-o", "StrictHostKeyChecking=yes", args.target,
                        "python3 -I -c " + shlex.quote(STAGE)], input=raw, check=True)


if __name__ == "__main__":
    main()
