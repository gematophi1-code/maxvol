"""Private Telegram controls for the host supervisor. No inbound port is needed."""
import asyncio
from datetime import datetime, timedelta
import json
import secrets
import time

from aiohttp import FormData, web

from usage_stats import MSK, now, validated_days
from vps import PREVIOUS, VERSION


def buttons(*rows):
    return [[{"text": text, "callback_data": key} for text, key in row] for row in rows]


MENU = buttons(
    [("🟢 Состояние", "status"), ("📊 За сегодня", "stats")],
    [("📋 Ошибки", "logs"), ("📥 Копия статистики", "backup")],
    [("🔄 Перезапустить", "restart"), ("📦 Обновить", "update")],
    [("↩️ Откатить версию", "rollback")],
)
LOCAL_MENU = MENU[:2] + buttons(
    [("▶️ Запустить", "launch"), ("⏹ Остановить", "stop")],
    [("🔄 Перезапустить", "restart")],
)
UPDATES = buttons(
    [("🏷 Релиз GitHub", "release"), ("🛠 Файлы VPS", "build")],
    [("← Назад", "menu")],
)


class TelegramPanel:
    def __init__(self, ops):
        self.ops = ops
        self.panel = ops.panel
        self.local = ops.local
        self.pending = None
        self.job = None
        self.marker = ops.root / ".telegram-report"
        self.reported = None

    async def send(self, text, keyboard=MENU):
        return await self.ops.notify(text, LOCAL_MENU if self.local and keyboard is MENU else keyboard)

    async def status(self):
        data = await self.panel.read()
        lines = ([self.panel.note if self.local and not data else self.ops.message] if self.local else
                 [self.ops.message, f"Версия · {self.ops.current or '—'}"])
        if self.panel.lock.locked():
            lines.append("Панель выполняет операцию")
        if data:
            lines += ["Discord подключён" if data["ready"] else "Нет подключения к Discord",
                      f"Серверов · {data['guilds']}   Каналов · {data['voice']}",
                      f"Играет · {data['playing']}   Слушателей · {data.get('listeners', '—')}",
                      f"В очереди · {data['queued']}   Ошибок · {data['errors']}",
                      f"Свободно на диске · {data.get('resources', {}).get('disk_free', '—')} ГБ"]
        else:
            if self.local and not self.panel.running():
                lines.append("Нажмите «Запустить», чтобы подключить бота к Discord.")
            else:
                lines.append("Монитор бота недоступен")
        await self.send("\n".join(lines))

    async def logs(self):
        data = await self.panel.read()
        if not data:
            return await self.send("Монитор недоступен. Проверьте состояние бота.")
        lines = []
        for event in data["events"]:
            if event["level"] == "error":
                stamp = datetime.fromisoformat(event["time"]).astimezone(MSK)
                # The monitor provides technical messages separately from track titles.
                lines.append(f"{stamp:%d.%m %H:%M} · {event['message'][:200]}")
                if len(lines) == 10:
                    break
        await self.send("Последние ошибки · МСК\n" + "\n".join(lines) if lines
                        else "В последних событиях ошибок нет.")

    async def statistics(self, day, daily=False):
        report = await self.panel.read_usage()
        if not report or report.get("failed"):
            if not daily:
                await self.send("Статистика временно недоступна.")
            return False
        d = report["days"].get(day.isoformat(), {})
        lines = [f"📊 {'Ежедневный отчёт' if daily else 'Статистика'} · {day:%d.%m.%Y} МСК"]
        if not d:
            lines.append("За этот день нет записей.")
        else:
            lines += [f"Запусков треков · {d.get('starts', 0)}",
                      f"Поисков · {d.get('search', 0)}   Плейлистов · {d.get('lists', 0)}",
                      f"Завершённых сеансов · {d.get('sessions', 0)}",
                      f"Музыка в завершённых сеансах · {d.get('seconds', 0) // 60} мин",
                      f"Пропусков · {d.get('skips', 0)}   Автопропусков · {d.get('auto_skip', 0)}",
                      f"Ошибок плеера · {d.get('errors', 0)}",
                      f"Серверов добавлено · {d.get('joined', 0)}   Удалено · {d.get('removed', 0)}"]
        return await self.send("\n".join(lines))

    async def backup(self):
        try:
            day, days = validated_days(await self.panel.read_usage())
        except (ValueError, KeyError, TypeError, AttributeError):
            return await self.send("Нет проверенной статистики для выгрузки.")
        form = FormData()
        form.add_field("chat_id", self.ops.chat)
        form.add_field("document", json.dumps(days).encode(), filename=f"usage-{day}.json",
                       content_type="application/json")
        if not await self.ops.telegram("sendDocument", form, form=True, timeout=30):
            await self.send("Не удалось отправить копию статистики.")

    async def prepare(self, action, version=""):
        if self.panel.lock.locked():
            return await self.send("Панель занята. Повторите позже.")
        cid, image, state, _ = await self.ops.inspect()
        if self.local:
            if action not in ("launch", "stop", "restart"):
                return await self.send("Для смены образа нужен VPS с Docker.")
            if state == "external":
                return await self.send("Бот запущен вне этой панели. Доступен только просмотр.")
            if (action == "launch") == (state == "running"):
                return await self.send("Бот уже работает." if state == "running" else "Бот остановлен.")
        elif not cid or (state != "running" and action != "restart"):
            return await self.send("Проверьте контейнер в панели VPS.")
        previous = ""
        if action == "rollback":
            previous = await self.ops.image_id(PREVIOUS)
            if not previous or previous == image:
                return await self.send("Нет другой версии для отката.")
            title = "Вернуть версию " + await self.ops.label(previous)
        elif action == "schedule":
            title = "Установить после освобождения голосовых каналов " + version
        elif action == "panel":
            title = "Обновить панель и Telegram до " + version
        elif action == "unschedule":
            title = "Снять отложенную установку"
        elif action == "update":
            title = "Установить " + version if version else "Собрать и установить образ из файлов VPS"
        else:
            title = {"launch": "Запустить бота", "restart": "Перезапустить бота",
                     "stop": "Остановить бота"}[action]
        nonce = secrets.token_hex(12)
        self.pending = (nonce, time.monotonic() + 60, action, version, cid, image, previous)
        keyboard = buttons([("Подтвердить", "yes:" + nonce), ("Отмена", "cancel")])
        warning = "При запуске очищается downloads." if action == "launch" else "Звук прервётся."
        if action in ("schedule", "unschedule", "panel"):
            warning = "Панель перезапустится." if action == "panel" else ""
        if version in self.ops.releases:
            title = self.ops.releases[version]["notes"] + "\n\n" + title
        await self.send(f"{title}?\n{warning} Подтверждение действует 60 секунд.", keyboard)

    async def execute(self, action, version, cid, image, previous):
        try:
            async with self.panel.lock:
                if ((await self.ops.inspect())[:2] != (cid, image) or
                        (previous and await self.ops.image_id(PREVIOUS) != previous)):
                    return await self.send("Версия изменилась. Выберите действие заново.")
                await self.send("Выполняю команду. Результат придёт отдельным сообщением.")
                if self.local:
                    await self.ops.execute_local(action)
                else:
                    await self.panel.compose(action, version)
            await self.status()
        except web.HTTPException as exc:
            # compose already notifies the owner about 5xx deployment failures.
            if self.local or action not in ("update", "rollback") or exc.status < 500:
                await self.send(exc.text)
        except Exception:
            await self.send("Не удалось выполнить операцию. Проверьте панель MAXVOL.")

    async def handle(self, update):
        callback = update.get("callback_query")
        message = (callback or update).get("message") or {}
        sender = (callback or message).get("from") or {}
        chat = message.get("chat") or {}
        if (not self.ops.owner or sender.get("id") != self.ops.owner or sender.get("is_bot") is not False
                or chat.get("type") != "private" or chat.get("id") != self.ops.owner
                or "business_connection_id" in message or "forward_origin" in message):
            return
        version = ""
        if callback:
            key = callback.get("data", "")
            await self.ops.telegram("answerCallbackQuery", {"callback_query_id": callback["id"]})
        else:
            text = message.get("text", "").strip()
            if VERSION.fullmatch(text):
                key, version = "update", text
            else:
                command, _, version = text.partition(" ")
                if not command.startswith("/"):
                    return
                key = command[1:]
                if key not in {"start", "launch", "stop", "menu", "status", "stats", "logs", "backup", "update",
                               "restart", "rollback", "cancel"}:
                    return
        if key.startswith("yes:"):
            pending = self.pending
            if not pending or pending[0] != key[4:] or time.monotonic() >= pending[1]:
                return await self.send("Подтверждение устарело. Выберите действие заново.")
            self.pending = None
            if self.panel.lock.locked() or (self.job and not self.job.done()):
                return await self.send("Панель занята. Повторите позже.")
            self.job = asyncio.create_task(self.execute(*pending[2:]))
            return

        self.pending = None
        if key in ("start", "menu", "cancel"):
            await self.send("Управление ботом" if key != "cancel" else "Действие отменено.")
        elif key == "status":
            await self.status()
        elif key == "logs":
            await self.logs()
        elif key == "stats":
            await self.statistics(now().date())
        elif key == "backup":
            await self.backup()
        elif self.local and key in ("update", "rollback", "release", "build"):
            await self.send("Обновление и откат Docker доступны на VPS.")
        elif self.local and key in ("launch", "stop"):
            await self.prepare(key)
        elif key in ("restart", "rollback"):
            await self.prepare(key)
        elif key == "update" and not version:
            await self.send("Выберите источник обновления.", UPDATES)
        elif not self.local and key == "release":
            rows = [[(tag, "pick:" + tag)] for tag in list(self.ops.releases)[:10]]
            if self.ops.scheduled:
                rows.append([("Отменить " + self.ops.scheduled[0], "unschedule")])
            rows.append([("← Назад", "update")])
            await self.send("Выберите релиз или отправьте тег, например v1.2.3.", buttons(*rows))
        elif not self.local and key == "unschedule":
            await self.prepare("unschedule")
        elif not self.local and key.startswith(("pick:", "install:", "later:", "panel:")):
            mode, tag = key.split(":", 1)
            if tag not in self.ops.releases:
                return await self.send("Список обновляется. Повторите позже.")
            if mode == "pick":
                return await self.send(tag + "\n" + self.ops.releases[tag]["notes"], buttons(
                    [("Бот сейчас", "install:" + tag), ("Когда свободен", "later:" + tag)],
                    [("Панель и Telegram", "panel:" + tag)], [("← Назад", "release")]))
            await self.prepare({"install": "update", "later": "schedule", "panel": "panel"}[mode], tag)
        elif key == "build":
            await self.prepare("update")
        elif key == "update" and VERSION.fullmatch(version) and len(version) <= 40:
            await self.prepare("update", version)
        elif key in ("release", "update"):
            await self.send("Отправьте тег опубликованного релиза, например v1.2.3.", UPDATES)

    async def poll(self):
        offset = 0
        try:
            while True:
                updates = await self.ops.telegram("getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]
                }, timeout=35)
                self.ops.polling = isinstance(updates, list)
                if not self.ops.polling:
                    await asyncio.sleep(10)
                    continue
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        await self.handle(update)
                    except Exception as exc:
                        print("Telegram · ошибка обработки", type(exc).__name__)
        finally:
            if self.job:
                await asyncio.gather(self.job, return_exceptions=True)

    async def report_if_due(self, stamp):
        if stamp.hour < 9:
            return
        day = stamp.date() - timedelta(days=1)
        if self.reported is None:
            self.reported = self.marker.read_text("ascii") if self.marker.exists() else ""
        if self.reported != day.isoformat() and await self.statistics(day, daily=True):
            self.reported = day.isoformat()
            tmp = self.marker.with_suffix(".tmp")
            tmp.write_text(self.reported, encoding="ascii")
            tmp.replace(self.marker)

    async def daily(self):
        while True:
            try:
                await self.report_if_due(now())
            except Exception as exc:
                print("Telegram · ошибка отчёта", type(exc).__name__)
            await asyncio.sleep(300)
