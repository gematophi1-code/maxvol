"""Loopback-only supervisor for a local bot process."""
import asyncio
from contextlib import suppress
import os
import sys
import time
import webbrowser
from pathlib import Path
from types import SimpleNamespace

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from usage_stats import Usage
from dotenv import dotenv_values
import youtube_session as yt
from vps import Operations
from telegram_panel import TelegramPanel

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
DEV = os.getenv("MAXVOL_DEV") == "1"
PORT = 8768 if "--server" in sys.argv else (8776 if DEV else 8766)
ADDRESS = f"http://{HOST}:{PORT}"


class Supervisor:
    def __init__(self, server=False, local_config=None):
        self.server = server
        self.ops = Operations(self, ROOT) if server else None
        if not server and local_config is not None:
            from telegram_local import LocalOperations
            self.ops = LocalOperations(self, ROOT, local_config)
        self.proc = None
        self.lock = asyncio.Lock()
        self.youtube_lock = asyncio.Lock()
        self.reset_check()
        self.note = "Бот остановлен"

    async def compose(self, action, version=""):
        if self.ops.switching:
            raise web.HTTPConflict(text="Перезапуск панели")
        if action == "unschedule":
            self.ops.scheduled = None
            self.ops.last = "Отложенная установка отменена"
            return
        if action == "schedule":
            if version not in self.ops.releases:
                raise web.HTTPBadRequest(text="Выберите релиз из списка GitHub")
            cid, image, state, _ = await self.ops.inspect()
            if state != "running":
                raise web.HTTPConflict(text="Бот остановлен")
            self.ops.scheduled = (version, (cid, image))
            self.ops.last = "После отключения от всех голосовых каналов · " + version
            return
        if action == "panel":
            return await self.ops.panel_update(version)
        if action in ("start", "update"):
            try:
                yt.prepare(True)
            except OSError:
                raise web.HTTPServiceUnavailable(text="Проверьте права maxvol на каталог .youtube")
        if action == "telegram":
            if not await self.ops.notify("Проверка уведомлений из панели"):
                raise web.HTTPBadGateway(text="Проверьте .panel.env и доступ к Telegram")
            return
        if action in ("update", "rollback"):
            try:
                await self.ops.deploy(action, version)
            except web.HTTPException as exc:
                self.ops.last = exc.text
                if exc.status >= 500:
                    await self.ops.notify("Сбой смены версии · " + exc.text)
                raise
            return
        commands = {
            "start": ("up", "-d", "--no-build"),
            "stop": ("stop",),
            "restart": ("restart", "bot"),
        }
        await self.ops.docker("compose", *commands[action], timeout=600)
        self.ops.failures = 0
        if action == "stop":
            self.ops.incidents.discard("offline")
            self.ops.was_running = False
        await self.ops.notify({"stop": "Бот остановлен из панели", "restart": "Команда перезапуска выполнена",
                               "start": "Команда запуска выполнена"}[action])
        self.note = "Бот остановлен" if action == "stop" else "Ожидание запуска контейнера"

    def running(self):
        return self.proc is not None and self.proc.returncode is None

    async def stop(self):
        if self.running():
            try:
                self.proc.stdin.write(b"stop\n")
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 12)
            except asyncio.TimeoutError:
                if self.running():
                    self.proc.terminate()
                await self.proc.wait()
        self.proc = None
        self.note = "Бот остановлен"

    def reset_check(self):
        self.checked = self.next_check = 0
        self.check_result = None
        self.rejections = 0

    def youtube_status(self):
        deadlines = {}
        state = yt.state(deadlines=deadlines)
        warning = None
        if state == "expired":
            warning = "expired"
        elif state == "saved":
            end = min(deadlines["LOGIN_INFO"], max(deadlines.get(k, 0) for k in yt.AUTH))
            if self.rejections >= 2:
                warning = "anonymous"
            elif end <= time.time() + 86400:
                warning = "soon"
        return state, dict(result=self.check_result, checked=self.checked, warning=warning,
                           busy=self.youtube_lock.locked())

    async def check_session(self):
        try:
            result = await self.probe_youtube()
        except OSError:
            result = "unavailable"
        self.checked = int(time.time())
        self.check_result = result
        if result == "anonymous":
            self.rejections += 1
        elif result in ("ok", "limited"):
            self.rejections = 0
        delay = 3600
        if result == "anonymous" and self.rejections == 1:
            delay = 120
        elif result in ("unknown", "unavailable", "missing"):
            delay = 300
        self.next_check = time.monotonic() + delay
        return result

    async def watch_youtube(self):
        while True:
            await asyncio.sleep(5)
            if time.monotonic() < self.next_check or self.youtube_lock.locked():
                continue
            async with self.youtube_lock:
                if yt.state() == "saved":
                    await self.check_session()
                else:
                    self.reset_check()
                    self.next_check = time.monotonic() + 60

    async def probe_youtube(self):
        cmd = (["docker", "compose", "exec", "-T", "bot", "python"] if self.server
               else [sys.executable])
        proc = await asyncio.create_subprocess_exec(
            *cmd, "youtube_session.py", cwd=ROOT, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), 40)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return "unknown"
        result = output.strip().decode("ascii", "ignore")
        if proc.returncode or result not in {"ok", "limited", "anonymous", "unknown", "missing"}:
            return "unavailable"
        return result

    async def youtube(self, request):
        if request.headers.get("Origin") != ADDRESS or request.headers.get("X-Maxvol") != "local":
            raise web.HTTPForbidden()
        if self.youtube_lock.locked():
            raise web.HTTPConflict(text="Дождитесь завершения проверки")
        async with self.youtube_lock:
            action = request.match_info["operation"]
            result = None
            try:
                if action == "upload":
                    raw = await request.read()
                    await asyncio.to_thread(yt.install, raw, self.server)
                    self.reset_check()
                elif action == "delete":
                    yt.SESSION.unlink(missing_ok=True)
                    self.reset_check()
                elif yt.state() == "saved":
                    result = await self.check_session()
                else:
                    result = "missing"
            except ValueError:
                raise web.HTTPBadRequest(text="Нужен файл Netscape только для YouTube с действующими cookies входа.")
            except OSError:
                raise web.HTTPServiceUnavailable(text="Проверьте права панели и доступность среды бота.")
            return web.json_response({"state": yt.state(), "result": result},
                                     headers={"Cache-Control": "no-store"})

    async def command(self, request):
        if (request.headers.get("Origin") != ADDRESS or
                request.headers.get("X-Maxvol") != "local"):
            raise web.HTTPForbidden()
        action = request.match_info["action"]
        if self.lock.locked():
            raise web.HTTPConflict(text="Дождитесь завершения операции")
        async with self.lock:
            if self.server:
                version = request.query.get("version") if action in ("update", "schedule", "panel") else None
                if version is not None:
                    if not version:
                        raise web.HTTPBadRequest(text="Не задана версия")
                    await self.compose(action, version)
                else:
                    await self.compose(action)
                return web.json_response({"ok": True})
            if action in ("update", "rollback", "telegram", "schedule", "unschedule", "panel"):
                raise web.HTTPNotFound()
            await self.local_command(action)
        return web.json_response({"ok": True})

    async def local_command(self, action):
        if self.server or action not in ("start", "restart", "stop"):
            raise web.HTTPNotFound()
        if action != "start":
            await self.stop()
        if action != "stop" and not self.running():
            if await self.read():
                raise web.HTTPConflict(text="Уже запущен внешний экземпляр")
            if not (os.getenv("DISCORD_TOKEN") or dotenv_values(ROOT / ".env").get("DISCORD_TOKEN")):
                raise web.HTTPBadRequest(text="Задайте DISCORD_TOKEN в .env")
            self.proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", "bot.py", cwd=ROOT, stdin=asyncio.subprocess.PIPE,
                env=dict(os.environ, MAXVOL_LAUNCHED="1", MONITOR_PORT=str(self.port),
                         MONITOR_CONTAINER="0"))
            self.note = "Запуск · ожидание Discord"

    async def read(self):
        try:
            async with self.client.get(f"http://{HOST}:{self.port}/api/status",
                                       allow_redirects=False) as response:
                if response.status == 200:
                    data = await response.json()
                    if isinstance(data, dict) and "history" in data and "ready" in data:
                        return data
        except (ClientError, asyncio.TimeoutError, ValueError):
            pass
        return None

    async def read_usage(self):
        try:
            async with self.client.get(f"http://{HOST}:{self.port}/api/usage",
                                       allow_redirects=False) as response:
                if response.status == 200:
                    return await response.json()
        except (ClientError, asyncio.TimeoutError, ValueError):
            pass
        if not self.server and self.ops and not self.running():
            saved = Usage(ROOT / "logs/usage.json")
            await asyncio.to_thread(saved.load)
            if saved.days:
                return dict(**saved.report(), saved=True)
        return None

    async def usage(self, request):
        headers = {"Cache-Control": "no-store"}
        report = await self.read_usage()
        if report is not None:
            return web.json_response(report, headers=headers)
        if self.server:
            raise web.HTTPServiceUnavailable(text="Нет связи с аналитикой контейнера")
        saved = Usage(ROOT / "logs/usage.json")
        await asyncio.to_thread(saved.load)
        return web.json_response(dict(**saved.report(), saved=True), headers=headers)

    async def status(self, request):
        data = await self.read()
        running = self.running()
        note = self.note
        if self.server:
            note = "VPS · Docker Compose" if data else "VPS · мониторинг контейнера недоступен"
        elif data:
            note = f"Процесс {self.proc.pid}" if running else "Внешний процесс · только просмотр"
        elif self.proc and not running:
            note = f"Процесс завершился · код {self.proc.returncode}. Проверьте окно MAXVOL."
        elif running and self.live:
            note = "Процесс работает · нет ответа от мониторинга"
        self.live = bool(data)
        session, check = self.youtube_status()
        return web.json_response(dict(data=data, owned=running, note=note, server=self.server,
                                      youtube=session, youtubeCheck=check, legacy=self.legacy,
                                      ops=self.ops.status() if self.ops else None, busy=self.lock.locked()), headers={"Cache-Control": "no-store"})

    async def lifecycle(self, app):
        self.live = False
        self.legacy = bool(os.getenv("YTDLP_COOKIES") or dotenv_values(ROOT / ".env").get("YTDLP_COOKIES"))
        self.port = int(os.getenv("MONITOR_PORT") or dotenv_values(ROOT / ".env").get("MONITOR_PORT") or 8765)
        if self.port == PORT or not 1 <= self.port <= 65535:
            raise ValueError("Укажите другой MONITOR_PORT в .env, например 8765")
        async with ClientSession(timeout=ClientTimeout(total=.8)) as self.client:
            watchers = [asyncio.create_task(self.watch_youtube())]
            if self.ops:
                watchers.append(asyncio.create_task(self.ops.watch()))
                if self.server:
                    watchers.append(asyncio.create_task(self.ops.feed()))
                if self.ops.owner and self.ops.token:
                    remote = TelegramPanel(self.ops)
                    watchers.extend([asyncio.create_task(remote.poll()), asyncio.create_task(remote.daily())])
            try:
                yield
            finally:
                for watcher in watchers:
                    watcher.cancel()
                await asyncio.gather(*watchers, return_exceptions=True)
                await self.stop()


@web.middleware
async def local(request, handler):
    if request.host != f"{HOST}:{PORT}":
        raise web.HTTPForbidden()
    response = await handler(request)
    response.headers["X-Frame-Options"] = "DENY"
    return response


def create_app(server=False, local_config=None):
    app = web.Application(middlewares=[local], client_max_size=yt.LIMIT)
    supervisor = Supervisor(server, local_config)
    app.cleanup_ctx.append(supervisor.lifecycle)

    async def index(request):
        html = (ROOT / "monitor.html").read_text(encoding="utf-8-sig")
        if DEV:
            html = html.replace("<title>MAXVOL", "<title>MAXVOL DEV").replace(
                "<h1>Состояние бота", "<h1>MAXVOL DEV · Состояние бота")
        return web.Response(text=html.replace('data-control="off"', 'data-control="on"'),
                            content_type="text/html")

    app.router.add_get("/", index)
    app.router.add_get("/api/status", supervisor.status)
    app.router.add_get("/api/usage", supervisor.usage)
    app.router.add_post("/api/youtube/{operation:upload|check|delete}", supervisor.youtube)
    app.router.add_post("/api/{action:start|stop|restart|update|rollback|telegram|schedule|unschedule|panel}", supervisor.command)
    return app


async def main(local_config=None):
    server = "--server" in sys.argv
    if local_config is not None:
        async with ClientSession() as client:
            check = Operations(SimpleNamespace(client=client), ROOT, local_config)
            me = await check.telegram("getMe", {})
            if not me:
                raise SystemExit("Проверьте токен и подключение к Telegram.")
            chat = await check.telegram("getChat", {"chat_id": check.owner})
            if not chat or chat.get("type") != "private" or chat.get("id") != check.owner:
                raise SystemExit("Проверьте ID и отправьте /start в личный чат своего Telegram-бота.")
            print(f"Telegram · отправьте /start боту @{me['username']}. Не закрывайте это окно.")
    runner = web.AppRunner(create_app(server, local_config), access_log=None)
    await runner.setup()
    try:
        try:
            await web.TCPSite(runner, HOST, PORT).start()
        except OSError:
            print(f"Порт {PORT} недоступен. Проверьте ранее открытое окно MAXVOL.")
            raise
        if server:
            from release_control import mark_ready
            mark_ready(ROOT)
        print(f"MAXVOL  {ADDRESS}  |  Для завершения нажмите Ctrl+C")
        if not server:
            webbrowser.open(ADDRESS)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    try:
        if "--telegram" in sys.argv and "--server" not in sys.argv:
            from telegram_local import ask_config
            settings = ask_config()
            if settings:
                asyncio.run(main(settings))
        else:
            asyncio.run(main())
    except KeyboardInterrupt:
        pass
