"""YouTube session storage shared by the panel and yt-dlp."""
import io
import os
import re
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SESSION = ROOT / ".youtube" / "shared" / "session.txt"
LIMIT = 128 * 1024
AUTH = {"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"}
HEADER = "# Netscape HTTP Cookie File"


def normalize(raw, *, deadlines=None):
    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0].strip() not in (HEADER, "# HTTP Cookie File"):
        raise ValueError
    output = [HEADER]
    names = set()
    for line in lines[1:]:
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.startswith("#"):
            continue
        domain, subs, path, secure, expires, name, value = line.split("\t")
        if (domain not in (".youtube.com", "youtube.com", "www.youtube.com", "music.youtube.com")
                or subs != ("TRUE" if domain.startswith(".") else "FALSE")
                or secure not in ("TRUE", "FALSE") or not path.startswith("/")
                or not re.fullmatch(r"[0-9]{1,12}", expires)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                or not re.fullmatch(r"[!-~]*", value) or ";" in value):
            raise ValueError
        if not value or 0 < int(expires) <= time.time():
            continue
        if path == "/" and domain in (".youtube.com", "www.youtube.com"):
            names.add(name)
            if deadlines is not None and name in AUTH | {"LOGIN_INFO"}:
                deadlines[name] = max(deadlines.get(name, 0), int(expires) or float("inf"))
        output.append(line)
    if "LOGIN_INFO" not in names or not AUTH.intersection(names):
        raise ValueError
    return "\n".join(output) + "\n"


def prepare(server):
    private = SESSION.parent.parent
    private.mkdir(mode=0o700, exist_ok=True)
    if server:
        private.chmod(0o700)
    SESSION.parent.mkdir(mode=0o700, exist_ok=True)
    if server:
        # Only this child directory is bind-mounted. The host parent stays private.
        SESSION.parent.chmod(0o711)


def install(raw, server):
    content = normalize(raw)
    prepare(server)
    f = tempfile.NamedTemporaryFile(dir=SESSION.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(content.encode())
        if server:
            tmp.chmod(0o644)
        tmp.replace(SESSION)
    finally:
        tmp.unlink(missing_ok=True)


def state(*, deadlines=None):
    try:
        normalize(SESSION.read_bytes(), deadlines=deadlines)
        return "saved"
    except FileNotFoundError:
        return "empty"
    except ValueError:
        return "expired"
    except OSError:
        return "unreadable"


def snapshot():
    try:
        return io.StringIO(normalize(SESSION.read_bytes()))
    except (OSError, ValueError):
        return None


def probe():
    import logging
    import yt_dlp
    from audio import _base_opts

    opts = _base_opts()
    if not isinstance(opts.get("cookiefile"), io.StringIO):
        return "missing"
    logger = logging.getLogger("session-check")
    logger.disabled = True
    opts.update(logger=logger, socket_timeout=8, retries=0, extractor_retries=0)
    with yt_dlp.YoutubeDL(opts) as ydl:
        with ydl.urlopen("https://www.youtube.com/") as response:
            page = response.read(3000000)
        match = re.search(rb'"LOGGED_IN"\s*:\s*(true|false)', page)
        if not match:
            return "unknown"
        if match[1] == b"false":
            return "anonymous"
        try:
            info = ydl.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
            if info and any(f.get("acodec") not in (None, "none") for f in info.get("formats", [])):
                return "ok"
        except Exception:
            pass
        return "limited"


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    try:
        print(probe())
    except Exception:
        print("unknown")
