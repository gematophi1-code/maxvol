"""Anonymous daily totals. Only fixed keys and non-negative integer counts."""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

VK_HOSTS = {"vk.com", "vk.ru", "m.vk.com", "m.vk.ru", "www.vk.com", "www.vk.ru"}

MSK = timezone(timedelta(hours=3))
SOURCES = ("youtube", "soundcloud", "spotify", "yandex", "vk")
COMMANDS = ("play", "search", "join", "leave", "pause", "resume", "next", "stop", "loop", "queue", "ping", "invite")
FAILURES = ("network", "restricted", "limit", "missing", "unknown", "player")
KEYS = ({"auto_skip", "retry", "retry_click", "backup_try", "backup_ok",
         "yandex_direct", "yandex_backup_try", "yandex_backup_ok",
         "vk_partial", "vk_direct", "vk_backup_try", "vk_backup_ok"}
        | {"skip_" + reason for reason in FAILURES}
        | set(COMMANDS) | {f"hour{i}" for i in range(24)}
        | {s + suffix for s in SOURCES for suffix in
           ("", "_tracks", "_ok", "_fail", "_ms", "_parse")}
        | {"joined", "removed", "sessions", "seconds", "session_tracks", "skip", "lists", "dropped", "invalid", "starts", "errors", "next", "ready", "skips", "limited"})


def source(url):
    host = urlsplit(url).hostname or ""
    if host in VK_HOSTS:
        return "vk"
    if host.startswith("music.yandex."):
        return "yandex"
    if host.endswith("soundcloud.com"):
        return "soundcloud"
    if host.endswith("spotify.com"):
        return "spotify"
    return "youtube"


def now():
    return datetime.now(MSK)


def validated_days(report):
    days = report["days"]
    day = date.fromisoformat(report["today"])
    if report["failed"] is not False or not isinstance(days, dict) or not days:
        raise ValueError("Нет исправной статистики")
    for key, values in days.items():
        if date.fromisoformat(key).isoformat() != key or not isinstance(values, dict):
            raise ValueError("Неверная дата или формат")
        if any(k not in KEYS or type(v) is not int or v < 0 for k, v in values.items()):
            raise ValueError("Неизвестный показатель")
    return day, days


class Usage:
    def __init__(self, path=Path("logs/usage.json")):
        self.path = path
        self.days = {}
        self.dirty = False
        self.failed = False
        self.task = None
        self.stopping = asyncio.Event()

    def add(self, key, value=1):
        if key not in KEYS or type(value) is not int or value <= 0:
            return
        day = self.days.setdefault(now().date().isoformat(), {})
        day[key] = day.get(key, 0) + value
        self.dirty = True

    def request(self, service):
        self.add(service)
        self.add(f"hour{now().hour}")

    def trim(self):
        today = now().date()
        cutoff = today - timedelta(days=89)
        for key in list(self.days):
            if not cutoff <= date.fromisoformat(key) <= today:
                del self.days[key]
                self.dirty = True

    def load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.days = {date.fromisoformat(k).isoformat():
                         {name: n for name, n in values.items()
                          if name in KEYS and type(n) is int and n >= 0}
                         for k, values in raw.items()}
            self.trim()
        except FileNotFoundError:
            pass
        except (ValueError, AttributeError, OSError, TypeError):
            self.failed = True

    def report(self):
        self.trim()
        return dict(today=now().date().isoformat(), days=self.days, failed=self.failed)

    def write(self, payload):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(self.path)
        today = now().date()
        folder = self.path.parent / "backups"
        folder.mkdir(exist_ok=True)
        dest = folder / f"usage-{today.isoformat()}.json"
        if not dest.exists():
            tmp = dest.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(dest)
            for old in sorted(folder.glob("usage-????-??-??.json"))[:-7]:
                old.unlink()

    async def run(self, event):
        if self.failed:
            event("Чтение статистики недоступно", ValueError())
            return
        while True:
            if not self.stopping.is_set():
                try:
                    await asyncio.wait_for(self.stopping.wait(), 5)
                except asyncio.TimeoutError:
                    pass
            self.trim()
            if self.dirty:
                self.dirty = False
                try:
                    await asyncio.to_thread(self.write, json.dumps(self.days))
                    self.failed = False
                except OSError as exc:
                    if not self.failed:
                        event("Сохранение статистики", exc)
                    self.dirty = self.failed = True
            if self.stopping.is_set() and (not self.dirty or self.failed):
                break
