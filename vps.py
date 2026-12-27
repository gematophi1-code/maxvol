"""Host-only VPS operations. Container IDs and image names never come from the browser."""
import asyncio
import release_control as rc
import tempfile
from pathlib import Path
from collections import deque
from contextlib import suppress
import re
import time

from aiohttp import ClientError, ClientTimeout, web
from dotenv import dotenv_values

CURRENT = "maxvol-bot:latest"
PREVIOUS = "maxvol-bot:previous"
RESCUE = "maxvol-bot:rescue"
CANDIDATE = "maxvol-bot:candidate"
REGISTRY = "ghcr.io/gematophi1-code/maxvol"
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")


class Operations:
    local = False

    def __init__(self, supervisor, root, cfg=None):
        self.panel = supervisor
        self.root = root
        if cfg is None:
            cfg = dotenv_values(root / ".panel.env", interpolate=False)
        self.token = cfg.get("TELEGRAM_BOT_TOKEN")
        # A legacy notification destination never grants administrative access.
        owner = cfg.get("TELEGRAM_OWNER_ID", "")
        self.owner = int(owner) if re.fullmatch(r"[1-9][0-9]{0,15}", owner or "") else None
        chat = cfg.get("TELEGRAM_CHAT_ID", "")
        if "TELEGRAM_OWNER_ID" in cfg:
            self.chat = str(self.owner) if self.owner else None
        else:
            self.chat = chat if re.fullmatch(r"[1-9][0-9]{0,15}", chat or "") else None
        self.polling = None
        self.delivery = None
        self.current = self.previous = ""
        self.message = "Проверяю контейнер"
        self.last = ""
        self.incidents = set()
        self.failures = 0
        self.restarts = deque()
        self.next_restart = 0
        self.was_running = False
        self.images = None
        self.releases = {}
        self.scheduled = None
        self.switching = False
        self.feed_error = False

    def status(self):
        return dict(releases=self.releases, scheduled=self.scheduled[0] if self.scheduled else "",
                    feed_error=self.feed_error, current=self.current, previous=self.previous, watchdog=self.message,
                    telegram=bool(self.token and self.chat), control=bool(self.token and self.owner),
                    polling=self.polling, delivered=self.delivery, last=self.last)

    async def telegram(self, method, payload, *, form=False, timeout=8):
        if not (self.token and self.chat):
            return None
        try:
            async with self.panel.client.post(
                f"https://api.telegram.org/bot{self.token}/{method}",
                **({"data": payload} if form else {"json": payload}),
                timeout=ClientTimeout(total=timeout), allow_redirects=False,
            ) as response:
                if response.status == 200:
                    body = await response.json()
                    if body.get("ok") is True:
                        return body.get("result", True)
        except (ClientError, asyncio.TimeoutError, ValueError, AttributeError, OSError):
            pass  # Telegram URLs contain the token. Never log the exception.
        return None

    async def notify(self, message, keyboard=None):
        location = "Компьютер" if self.local else "VPS"
        data = {"chat_id": self.chat, "text": f"MAXVOL · {location}\n" + message,
                "protect_content": True, "link_preview_options": {"is_disabled": True}}
        if keyboard:
            data["reply_markup"] = {"inline_keyboard": keyboard}
        self.delivery = bool(await self.telegram("sendMessage", data))
        return self.delivery

    async def alert(self, key, failed, problem, recovery):
        if failed == (key in self.incidents):
            return
        if failed:
            self.incidents.add(key)
        else:
            self.incidents.remove(key)
        await self.notify(problem if failed else recovery)

    async def docker(self, *args, timeout=30, optional=False):
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", *args, cwd=self.root, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                raise
        except (OSError, asyncio.TimeoutError):
            raise web.HTTPServiceUnavailable(text="Docker недоступен или истекло время операции")
        if proc.returncode:
            if optional:
                return ""
            raise web.HTTPBadGateway(text="Ошибка Docker · " + " ".join(args[:2]))
        return out.decode("utf8", "replace").strip()

    async def inspect(self):
        cid = await self.docker("compose", "ps", "-aq", "bot")
        if not cid:
            return "", "", "absent", ""
        info = await self.docker("inspect", "-f",
            "{{.Image}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", cid)
        image, state, health = info.split()
        if not IMAGE.fullmatch(image):
            raise web.HTTPBadGateway(text="Не удалось определить образ")
        return cid, image, state, health

    async def image_id(self, ref):
        result = await self.docker("image", "inspect", "-f", "{{.Id}}", ref, optional=True)
        return result if IMAGE.fullmatch(result) else ""

    async def label(self, image):
        if not image:
            return ""
        version = await self.docker("image", "inspect", "-f",
            '{{index .Config.Labels "org.opencontainers.image.version"}}', image, optional=True)
        return (version + " · " if VERSION.fullmatch(version) else "") + image[7:19]

    async def versions(self, image):
        old = await self.image_id(PREVIOUS)
        if self.images == (image, old):
            return
        self.current = await self.label(image)
        self.previous = await self.label(old) if old != image else ""
        self.images = (image, old)

    async def activate(self, image):
        await self.docker("image", "tag", image, CURRENT)
        await self.docker("compose", "up", "-d", "--no-build", "--no-deps", "--pull", "never",
                          "--force-recreate", "bot", timeout=120)
        for _ in range(45):
            await asyncio.sleep(2)
            data = await self.panel.read()
            if data and data.get("ready") is True:
                _, actual, state, health = await self.inspect()
                if actual == image and state == "running" and health == "healthy":
                    return
        raise web.HTTPBadGateway(text="Нет подтверждения готовности Discord или Docker")

    async def feed(self):
        while True:
            try:
                async with self.panel.client.get(rc.API + "?per_page=100", timeout=ClientTimeout(total=15),
                                                 allow_redirects=False) as response:
                    response.raise_for_status()
                    releases = rc.catalog(await response.json(), VERSION)
                self.releases = releases
                self.feed_error = False
                seen = self.root / ".last-release"
                newest = next(iter(releases), "")
                if newest and self.owner and self.token:
                    previous = seen.read_text().strip() if seen.exists() else ""
                    if not previous or (VERSION.fullmatch(previous) and rc.number(newest) > rc.number(previous)):
                        if await self.notify("Доступна версия " + newest + "\n" + releases[newest]["notes"],
                                             [[{"text": "Посмотреть", "callback_data": "pick:" + newest}]]):
                            seen.write_text(newest)
            except Exception:
                self.feed_error = True
            await asyncio.sleep(1800)

    async def archive(self, version):
        try:
            return await rc.download(self.panel.client, version, self.releases[version]["digest"])
        except Exception:
            raise web.HTTPBadGateway(text="Не удалось проверить архив GitHub") from None

    async def panel_update(self, version):
        if self.switching or not VERSION.fullmatch(version) or version not in self.releases:
            raise web.HTTPConflict(text="Для панели нужен доступный релиз GitHub")
        raw = await self.archive(version)
        await rc.snapshot()
        try:
            await asyncio.to_thread(rc.stage, self.root, raw)
        except Exception:
            raise web.HTTPBadGateway(text="Релиз не поддерживает обновление панели или не прошёл проверку") from None
        self.switching = True
        asyncio.get_running_loop().call_later(2, rc.switch, self.root)

    async def idle(self):
        data = await self.panel.read()
        return bool(data and data.get("ready") is True and data.get("voice") == 0)

    async def deferred(self):
        if not self.scheduled or not await self.idle():
            return
        version, initial = self.scheduled
        if (await self.inspect())[:2] != initial:
            self.scheduled = None
            await self.notify("Отложенная установка отменена · контейнер изменился")
            return
        try:
            await self.deploy("update", version, idle_only=True)
        except web.HTTPException as exc:
            self.scheduled = None
            await self.notify("Отложенная установка отменена · " + exc.text)

    async def deploy(self, action, version="", idle_only=False):
        if version and not VERSION.fullmatch(version):
            raise web.HTTPBadRequest(text="Укажите версию в формате v1.2.3")
        cid, old, state, _ = await self.inspect()
        if state != "running":
            raise web.HTTPConflict(text="Для смены версии нужен работающий контейнер")
        if action == "rollback":
            target = await self.image_id(PREVIOUS)
        elif version:
            ref = REGISTRY + ":" + version
            try:
                await self.docker("pull", ref, timeout=600)
            except web.HTTPBadGateway:
                # A private GHCR package can still be rebuilt from the verified public source.
                raw = await self.archive(version)
                files = ("Dockerfile", ".dockerignore", "requirements.txt", "docker-entrypoint.sh",
                         "bot.py", "audio.py", "youtube_session.py", "spotify.py", "vk_music.py",
                         "monitor.py", "usage_stats.py", "resources.py", "recovery.py", "monitor.html")
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    try:
                        rc.unpack(raw, Path(tmp), files)
                    except Exception:
                        raise web.HTTPBadGateway(text="Архив не совместим со сборкой") from None
                    await self.docker("build", "--label", "org.opencontainers.image.version=" + version,
                                      "-t", ref, tmp, timeout=600)
            target = await self.image_id(ref)
        else:
            await self.docker("build", "-q", "-t", CANDIDATE, ".", timeout=600)
            target = await self.image_id(CANDIDATE)
        if not target or target == old:
            raise web.HTTPConflict(text="Нет другой версии для переключения")
        await self.docker("compose", "config", "-q")
        images = await self.docker("compose", "config", "--images", "bot")
        if CURRENT not in images.splitlines():
            raise web.HTTPConflict(text="Для переключения обновите docker-compose.yml на VPS")
        if idle_only and not await self.idle():
            return
        await rc.snapshot()
        if idle_only and not await self.idle():
            return
        if (await self.inspect())[:3] != (cid, old, "running"):
            raise web.HTTPConflict(text="Контейнер изменился во время подготовки")
        self.scheduled = None
        await self.docker("image", "tag", old, RESCUE)
        try:
            await self.activate(target)
        except web.HTTPException:
            try:
                await self.activate(old)
            except web.HTTPException:
                raise web.HTTPBadGateway(text="Сбой переключения и проверки возврата. Проверьте maxvol-bot:rescue")
            raise web.HTTPBadGateway(text="Новая версия не прошла проверку. Прежняя восстановлена")
        try:
            await self.docker("image", "tag", old, PREVIOUS)
        except web.HTTPException:
            raise web.HTTPBadGateway(text="Версия запущена. Не удалось сохранить тег отката, используйте maxvol-bot:rescue")
        await self.versions(target)
        self.failures = 0
        self.last = ("Откат" if action == "rollback" else "Обновление") + " · " + self.current
        await self.notify(self.last)

    async def check(self):
        cid, image, state, health = await self.inspect()
        await self.versions(image)
        if state in ("exited", "absent", "created"):
            if self.was_running:
                await self.alert("offline", True, "Контейнер остановился", "")
            self.message = "Контейнер остановлен"
            self.failures = 0
            return
        self.was_running = True
        data = await self.panel.read()
        ready = bool(data and data.get("ready"))
        self.failures = 0 if ready else self.failures + 1
        self.message = "Контроль включён" if ready else "Ожидаю Discord"
        if ready or self.failures >= 3:
            await self.alert("offline", not ready, "Бот недоступен три проверки подряд", "Discord снова подключён")
        disk = (data or {}).get("resources", {}).get("disk_free")
        if isinstance(disk, (int, float)):
            await self.alert("disk", disk < 5, "На диске осталось менее 5 ГБ", "На диске снова доступно 5 ГБ")
        if ready and hasattr(self.panel, "youtube_status"):
            _, check = self.panel.youtube_status()
            await self.alert("youtube", bool(check["warning"]), "Проверьте вход YouTube в панели",
                             "Предупреждение YouTube снято")
        if data or state != "running" or health != "unhealthy" or self.failures < 3:
            return
        now = time.monotonic()
        while self.restarts and now - self.restarts[0] >= 3600:
            self.restarts.popleft()
        if len(self.restarts) >= 3:
            self.message = "Лимит перезапусков · 3 за час"
            await self.alert("limit", True, self.message, "")
            return
        self.incidents.discard("limit")
        if now < self.next_restart:
            return
        if await self.inspect() != (cid, image, state, health) or await self.panel.read():
            return
        self.restarts.append(now)
        self.next_restart = now + 300
        self.failures = 0
        self.message = "Перезапуск зависшего бота"
        await self.docker("restart", "-t", "30", cid, timeout=75)
        await self.notify(self.message)

    async def watch(self):
        await asyncio.sleep(3)
        while True:
            if not self.panel.lock.locked():
                try:
                    async with self.panel.lock:
                        await self.check()
                        await self.deferred()
                    await self.alert("docker", False, "", "Контроль контейнера восстановлен")
                except Exception as exc:
                    self.message = "Сбой контроля · " + type(exc).__name__
                    await self.alert("docker", True, self.message, "")
            await asyncio.sleep(30)
