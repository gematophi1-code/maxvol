"""Short-lived playback state, separate from usage statistics and their backups."""
import asyncio
import json
import os
import time
from pathlib import Path

from audio import Track, validate_url


class Recovery:
    def __init__(self, path=Path("logs/queues.json")):
        self.path = path
        self.pending = {}
        self.restoring = set()
        self.stopping = asyncio.Event()
        self.worker = None
        self.previous = None
        self.last = 0

    def load(self):
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid queue snapshot")
        for key, entry in data.items():
            try:
                if not 0 <= time.time() - entry["time"] < 86400:
                    continue
                if entry["mode"] not in ("off", "queue", "track"):
                    continue
                if not 1 <= len(entry["tracks"]) <= 101:
                    continue
                for item in entry["tracks"]:
                    track = Track(**item)
                    if not track.is_search:
                        validate_url(track.query)
                if type(entry["channel"]) is not int:
                    continue
                self.pending[int(key)] = entry
            except (TypeError, ValueError, KeyError, AttributeError):
                continue

    def write(self, payload):
        self.path.parent.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if os.name == "posix":
            tmp.chmod(0o600)
        tmp.replace(self.path)

    async def save(self, active):
        stamp = int(time.time())
        for gid, entry in list(self.pending.items()):
            if stamp - entry["time"] >= 86400:
                self.pending.pop(gid, None)
        data = dict(self.pending)
        for gid, channel, mode, tracks, paused, chat in active:
            if tracks:
                data[gid] = dict(channel=channel, chat=chat, mode=mode, paused=paused,
                                 tracks=[vars(t).copy() for t in tracks])
        if data == self.previous and stamp - self.last < 60:
            return
        payload = {gid: {'time': stamp, **entry} for gid, entry in data.items()}
        await asyncio.to_thread(self.write, payload)
        self.previous, self.last = data, stamp

    async def run(self, active, restore, event):
        retries = {}
        while True:
            try:
                await self.save(active())
                if self.stopping.is_set():
                    break
                for gid, entry in list(self.pending.items()):
                    if gid not in self.restoring and retries.get(gid, 0) <= time.monotonic():
                        retries[gid] = time.monotonic() + 10
                        self.restoring.add(gid)
                        asyncio.create_task(self.attempt(gid, entry, restore, event))
            except Exception as exc:
                event("Сохранение очередей", exc)
            if self.stopping.is_set():
                await self.save(active())
                break
            try:
                await asyncio.wait_for(self.stopping.wait(), 2)
            except asyncio.TimeoutError:
                pass

    async def attempt(self, gid, entry, restore, event):
        try:
            if self.pending.get(gid) is entry and not self.stopping.is_set():
                await restore(gid, entry)
        except Exception as exc:
            event("Восстановление очереди", exc)
        finally:
            self.restoring.discard(gid)
