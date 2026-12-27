"""Local read-only telemetry. Never record interaction objects or exception text."""
import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web
from usage_stats import Usage, source
from resources import Limits, Resources, prune_files


class Monitor:
    def __init__(self):
        self.usage = Usage()
        self.limits = Limits()
        self.resources = Resources()
        self.metrics = {}
        self.files = set()
        self.started = time.monotonic()
        self.events = deque(maxlen=200)
        self.samples = deque(maxlen=361)
        self.times = deque(maxlen=100)
        self.errors = 0
        self.active = 0
        self.lag = 0
        self.runner = self.worker = self.handler = None

    def event(self, message, error=None, *, title=None):
        level = "info" if error is None else "error"
        if error is not None:
            self.errors += 1
            message += " · " + type(error).__name__
        row = dict(time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   level=level, message=message)
        self.events.appendleft(dict(row, title=title) if title else row)
        if self.handler:
            record = logging.LogRecord("maxvol", logging.INFO, "", 0,
                                       json.dumps(row, ensure_ascii=False), (), None)
            self.handler.handle(record)
        print(message)

    async def download(self, fn, track, *, background=False, valid=lambda: True, service=None):
        self.limits.waiting += 1
        entered = False
        try:
            async with (self.limits.background if background else nullcontext()):
                async with self.limits.downloads:
                    self.limits.waiting -= 1
                    entered = True
                    if not valid():
                        raise RuntimeError("Загрузка отменена")
                    return await self._download(fn, track, service)
        finally:
            if not entered:
                self.limits.waiting -= 1

    async def _download(self, fn, track, service=None):
        if service is None and hasattr(track, "query"):
            service = source(track.query)
            if track.is_search:
                origin = source(track.url or "")
                service = origin if origin in ("yandex", "vk") else "spotify"
        start = time.monotonic()
        self.active += 1
        try:
            result = await asyncio.to_thread(fn, track)
            if isinstance(result, tuple):
                self.files.add(Path(result[1]).name)
            elapsed = round(time.monotonic() - start, 2)
            if service:
                self.usage.add(service + "_ok")
                self.usage.add(service + "_ms", round(elapsed * 1000))
            self.times.append(elapsed)
            self.event(f"Трек загружен за {elapsed} с")
            return result
        except Exception:
            if service:
                self.usage.add(service + "_fail")
            raise
        finally:
            self.active -= 1

    def app(self, state):
        async def home(request):
            return web.FileResponse(Path(__file__).with_name("monitor.html"))

        async def data(request):
            return web.json_response(dict(**state(), events=list(self.events),
                resources=self.metrics, waiting=self.limits.waiting,
                history=list(self.samples), errors=self.errors, active=self.active,
                uptime=int(time.monotonic() - self.started), lag=self.lag,
                mean=round(sum(self.times)/len(self.times), 2) if self.times else None),
                headers={"Cache-Control": "no-store"})

        async def usage(request):
            return web.json_response(self.usage.report(), headers={"Cache-Control": "no-store"})

        app = web.Application()
        app.router.add_get("/api/usage", usage)
        app.router.add_get("/", home)
        app.router.add_get("/api/status", data)
        return app

    async def sample(self, state):
        def size():
            total = 0
            with os.scandir("downloads") as entries:
                for entry in entries:
                    try:
                        if entry.is_file():
                            total += entry.stat().st_size
                    except FileNotFoundError:
                        continue
            return round(total / 1048576, 1)

        maintenance = 0
        while True:
            started = time.monotonic()
            try:
                mb = await asyncio.to_thread(size)
                self.metrics = await asyncio.to_thread(self.resources.read)
                if started >= maintenance:
                    maintenance = started + 900
                    await asyncio.to_thread(prune_files, self.files.copy())
                snapshot = state()
                self.samples.append(dict(playing=snapshot["playing"], active=self.active,
                                         mb=mb, lag=self.lag, ts=round(time.time()*1000)))
            except Exception as exc:
                self.event("Сбор показателей", exc)
            await asyncio.sleep(max(0, 1 - (time.monotonic() - started)))

    async def start(self, state):
        try:
            Path("downloads").mkdir(exist_ok=True)
            Path("logs").mkdir(exist_ok=True)
            self.handler = RotatingFileHandler("logs/monitor.jsonl", maxBytes=2_000_000,
                                               backupCount=4, encoding="utf-8")
        except OSError as exc:
            self.event("Запись журнала недоступна", exc)
        await asyncio.to_thread(self.usage.load)
        self.usage.task = asyncio.create_task(self.usage.run(self.event))
        try:
            self.worker = asyncio.create_task(self.sample(state))
            port = int(os.getenv("MONITOR_PORT", "8765"))
            if port == 0:
                return
            host = "0.0.0.0" if os.getenv("MONITOR_CONTAINER") == "1" else "127.0.0.1"
            self.runner = web.AppRunner(self.app(state), access_log=None)
            await self.runner.setup()
            await web.TCPSite(self.runner, host, port).start()
            self.event(f"Панель запущена на порту {port}")
        except (OSError, ValueError, OverflowError) as exc:
            self.event("Не удалось открыть порт панели", exc)

    async def close(self):
        if self.usage.task:
            self.usage.stopping.set()
            await self.usage.task
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
        if self.handler:
            self.handler.close()
            self.handler = None


def snapshot(bot, queues, cache, extra_cache=None):
    clients = list(bot.voice_clients)
    ping = bot.latency
    listeners = 0
    for client in clients:
        if client.is_playing() and client.channel:
            for member in client.channel.members:
                voice = member.voice
                if not member.bot and voice and not voice.deaf and not voice.self_deaf:
                    listeners += 1
    return dict(listeners=listeners, ready=bot.is_ready(), voice=len(clients), guilds=len(getattr(bot, "guilds", [])),
                playing=sum(c.is_playing() for c in clients),
                paused=sum(c.is_paused() for c in clients),
                queued=sum(map(len, queues.values())), cached=len(cache) + len(extra_cache or {}),
                ping=round(ping * 1000) if math.isfinite(ping) else None)
