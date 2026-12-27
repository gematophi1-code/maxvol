"""Opt-in local Telegram session. Credentials live in the supervisor process only."""
import asyncio
import re
import time

from aiohttp import web

from vps import Operations


def ask_config():
    from tkinter import Tk, messagebox, simpledialog
    from telegram_id import ask_token

    token = ask_token("MAXVOL · Локальное управление Telegram")
    if not token:
        return None
    root = Tk()
    root.withdraw()
    try:
        while True:
            value = simpledialog.askstring("MAXVOL · Telegram",
                "Введите свой числовой Telegram ID из предыдущего шага.\n"
                "Только этот аккаунт получит управление на время сеанса.", parent=root)
            if value is None:
                return None
            match = re.fullmatch(r"(?:TELEGRAM_OWNER_ID=)?([1-9][0-9]{0,15})", value.strip())
            if match:
                return {"TELEGRAM_OWNER_ID": match[1], "TELEGRAM_BOT_TOKEN": token}
            messagebox.showwarning("MAXVOL", "Нужен числовой ID личного аккаунта.", parent=root)
    finally:
        root.destroy()


class LocalOperations(Operations):
    local = True

    def __init__(self, supervisor, root, cfg):
        super().__init__(supervisor, root, cfg)
        self.message = "Бот остановлен"
        self.observed = None
        self.misses = 0

    async def inspect(self):
        if self.panel.running():
            return str(self.panel.proc.pid), "local", "running", ""
        if await self.panel.read():
            return "", "external", "external", ""
        return "", "local", "stopped", ""

    async def execute_local(self, action):
        command = {"launch": "start", "restart": "restart", "stop": "stop"}[action]
        if command != "start" and not self.panel.running():
            raise web.HTTPConflict(text="Этот процесс уже завершён.")
        await self.panel.local_command(command)
        self.message = self.panel.note
        if command != "stop":
            for _ in range(20):
                await asyncio.sleep(1)
                if not self.panel.running():
                    self.message = "Процесс завершился. Проверьте окно MAXVOL."
                    break
                data = await self.panel.read()
                if data and data.get("ready"):
                    self.message = "Бот запущен"
                    break

    async def check(self):
        proc = self.panel.proc
        if proc is None:
            self.message = "Внешний процесс · только просмотр" if await self.panel.read() else "Бот остановлен"
            self.observed = None
            self.incidents.discard("offline")
            return
        if proc is not self.observed:
            self.observed = proc
            self.failures = self.misses = 0
        data = await self.panel.read()
        if not self.panel.running() and data:
            self.message = "Внешний процесс · только просмотр"
            return
        ready = bool(data and data.get("ready"))
        self.failures = 0 if ready else self.failures + 1
        self.misses = 0 if data else self.misses + 1
        self.message = "Бот запущен" if ready else "Ожидаю подключения Discord"
        if ready or self.failures >= 3:
            await self.alert("offline", not ready, "Бот недоступен три проверки подряд", "Discord снова подключён")
        if data:
            disk = data.get("resources", {}).get("disk_free")
            if isinstance(disk, (int, float)):
                await self.alert("disk", disk < 5, "На диске осталось менее 5 ГБ", "Свободно не менее 5 ГБ")
            _, check = self.panel.youtube_status()
            await self.alert("youtube", bool(check["warning"]), "Проверьте вход YouTube", "Предупреждение YouTube снято")
        if self.misses < 3 or self.panel.port == 0:
            return
        stamp = time.monotonic()
        while self.restarts and stamp - self.restarts[0] >= 3600:
            self.restarts.popleft()
        if len(self.restarts) >= 3:
            self.message = "Лимит перезапусков · 3 за час"
            await self.alert("limit", True, self.message, "")
            return
        self.incidents.discard("limit")
        if stamp < self.next_restart or await self.panel.read() or self.panel.proc is not proc:
            return
        self.restarts.append(stamp)
        self.next_restart = stamp + 300
        await self.panel.local_command("restart")
        await self.notify("Автоперезапуск локального бота")

    async def watch(self):
        while True:
            try:
                if not self.panel.lock.locked():
                    async with self.panel.lock:
                        await self.check()
            except Exception as exc:
                self.message = "Сбой контроля · " + type(exc).__name__
                await self.alert("watch", True, self.message, "")
            await asyncio.sleep(30)
