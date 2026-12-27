import asyncio
import errno
import itertools
import re
import weakref
import time
from dataclasses import dataclass
import os
import socket
import sys
import threading
import signal
from urllib.parse import urlsplit

import aiohttp
import discord
import yt_dlp
from discord.ext import commands
from dotenv import load_dotenv

import spotify
import vk_music
from monitor import Monitor, snapshot
from usage_stats import COMMANDS, source, now
from recovery import Recovery

from audio import (
    NoSearchMatch,
    Track,
    UnsupportedUrlError,
    cleanup_download_dir,
    download_yandex,
    download_vk,
    is_vk,
    YandexUnavailable,
    fetch_meta,
    get_title,
    is_playlist_url,
    is_yandex,
    resolve_and_download,
    soundcloud_backup,
    resolve_tracks,
    search_youtube,
    validate_url,
)

load_dotenv()
monitor = Monitor()
recovery = Recovery()
TOKEN = os.getenv("DISCORD_TOKEN")
# Путь к ffmpeg задаётся в .env (FFMPEG_PATH=...). Если не задан, берётся ffmpeg из PATH.
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")

# Автовыход: если бот один в канале или ничего не играет (в том числе на паузе) столько секунд,
# он выходит. За WARN_BEFORE_LEAVE_SEC до выхода пишет предупреждение в чат.
AUTO_LEAVE_SEC = 10 * 60
WARN_BEFORE_LEAVE_SEC = 60
INACTIVITY_CHECK_SEC = 15
# Держим HTTP-соединение с Discord открытым. У некоторых провайдеров (DPI, VPN, обход блокировок)
# установка нового соединения с discord.com занимает ~4 с, а Discord ждёт ответ на команду только 3 с.
# Через уже открытое соединение запрос проходит быстро.
HTTP_KEEPALIVE_SEC = 120
HTTP_WARMUP_INTERVAL_SEC = 20
# Порт на localhost, который занимает запущенный бот, чтобы вторая копия не стартовала.
DEV = os.getenv("MAXVOL_DEV") == "1"
INSTANCE_LOCK_PORT = 47614 if DEV else 47613
MAX_QUEUE_LEN = 100
QUEUE_SHOW_LIMIT = 20


async def dev_access(interaction):
    if not DEV or str(interaction.user.id) == os.getenv("MAXVOL_DEV_OWNER"):
        return True
    await interaction.response.send_message("MAXVOL DEV доступен только владельцу.", ephemeral=True)
    return False


class MusicTree(discord.app_commands.CommandTree):
    async def interaction_check(self, interaction):
        return await dev_access(interaction) and await admit_command(interaction)


class MusicBot(commands.Bot):
    async def login(self, token: str):
        # Свой коннектор: только IPv4 и долгий keep-alive (по умолчанию aiohttp закрывает
        # простаивающее соединение через 15 с, и каждая команда открывала бы новое).
        self.http.connector = aiohttp.TCPConnector(
            limit=0,
            family=socket.AF_INET,
            keepalive_timeout=HTTP_KEEPALIVE_SEC,
        )
        await super().login(token)

    async def close(self):
        if recovery.worker and not recovery.stopping.is_set():
            recovery.stopping.set()
            try:
                await recovery.worker
            except Exception as exc:
                monitor.event("Завершение записи очередей", exc)
        panels = list(controls.values())
        controls.clear()
        for panel in panels:
            panel.stop()
        await asyncio.gather(*(panel.delete_panel() for panel in panels))
        await monitor.close()
        await super().close()

    async def setup_hook(self):
        if DEV and (str(self.user.id) != os.getenv("MAXVOL_DEV_ID")
                    or not os.getenv("MAXVOL_DEV_OWNER", "").isdecimal()):
            raise RuntimeError("Неверное приложение MAXVOL DEV")
        if sys.platform != "win32":
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: spawn(self.close()))
        if os.getenv("MAXVOL_LAUNCHED") == "1":
            loop = asyncio.get_running_loop()

            def wait_for_stop():
                if sys.stdin.readline().strip() == "stop" and not loop.is_closed():
                    asyncio.run_coroutine_threadsafe(self.close(), loop)

            threading.Thread(target=wait_for_stop, daemon=True).start()
        # setup_hook выполняется один раз при старте, а on_ready при каждом переподключении,
        # поэтому синхронизация команд перенесена сюда.
        self.add_view(SupportView())
        cleanup_download_dir()
        await monitor.start(lambda: snapshot(self, queues, prefetch_cache, second_cache))
        try:
            await asyncio.to_thread(recovery.load)
        except (ValueError, OSError, AttributeError) as exc:
            monitor.event("Чтение очередей", exc)
        synced = await self.tree.sync()
        monitor.event(f"Синхронизировано команд: {len(synced)}")
        self.loop.create_task(watch_event_loop())
        self.loop.create_task(keep_http_warm())
        self.loop.create_task(inactivity_watcher())


intents = discord.Intents.default()
bot = MusicBot(
    tree_cls=MusicTree,
    command_prefix=commands.when_mentioned,  # команды только слэш, префикс не нужен
    intents=intents,
    # Название трека вида "@everyone" не должно пинговать весь сервер.
    allowed_mentions=discord.AllowedMentions.none(),
)

LOOP_OFF, LOOP_TRACK, LOOP_QUEUE = "off", "track", "queue"
LOOP_LABELS = {LOOP_OFF: "повтор выключен", LOOP_TRACK: "повтор трека", LOOP_QUEUE: "повтор очереди"}

queues: dict[int, list[Track]] = {}
current: dict[int, Track] = {}  # что играет сейчас
loop_mode: dict[int, str] = {}
skip_requested: set[int] = set()  # /next при повторе трека должен перейти к следующему
last_channel: dict[int, discord.abc.Messageable] = {}
prefetch_cache: dict[int, tuple[Track, dict, str]] = {}
second_cache: dict[int, tuple[Track, dict, str]] = {}
prefetch_tasks: dict[int, asyncio.Task] = {}
inactive_since: dict[int, float] = {}  # с какого момента бот один или молчит
inactivity_warned: set[int] = set()
loading: set[int] = set()  # серверы, где сейчас качается трек для немедленного проигрывания
starting: dict[int, Track] = {}
restore_paused: set[int] = set()
generation: dict[int, int] = {}  # растёт при /stop и /leave, чтобы отбросить устаревшие загрузки
_background: set[asyncio.Task] = set()


async def admit_command(interaction: discord.Interaction, action=None, *, url=None):
    name = action or (interaction.data or {}).get("name")
    if name not in COMMANDS:
        return True
    if interaction.guild is None and name not in ("ping", "invite"):
        await interaction.response.send_message("Команда доступна на сервере.", ephemeral=True)
        return False
    if url is None:
        options = (interaction.data or {}).get("options", [])
        url = next((o.get("value", "") for o in options if o.get("name") == "url"), "")
    try:
        playlist = name == "play" and is_playlist_url(url)
    except ValueError:
        playlist = False
    if not monitor.limits.admit(interaction.user.id, name, playlist):
        monitor.usage.add("limited")
        await interaction.response.send_message("Слишком часто. Повторите команду чуть позже.", ephemeral=True)
        return False
    if action or name not in ("ping", "queue", "invite"):
        voice = interaction.user.voice
        client = interaction.guild.voice_client
        if not voice or (client and client.channel != voice.channel):
            await interaction.response.send_message("Зайдите в голосовой канал бота или в свободный канал, если бот отключён.", ephemeral=True)
            return False
    return True


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def user_error(e: Exception) -> str:
    """Короткий текст ошибки для чата, без путей и внутренностей."""
    if isinstance(e, (UnsupportedUrlError, spotify.SpotifyError)):
        return str(e)
    if isinstance(e, yt_dlp.utils.DownloadError):
        return "не удалось скачать трек (видео недоступно, удалено или с ограничением)"
    if isinstance(e, RuntimeError):
        return "источник недоступен или превышен лимит загрузки"
    return "непредвиденная ошибка, подробности в консоли бота"


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f} мс"


async def safe_defer(interaction: discord.Interaction, *, ephemeral=False) -> bool:
    """defer() с понятной диагностикой, если Discord уже не принимает ответ на команду."""
    loop = asyncio.get_running_loop()
    age_at_start = (discord.utils.utcnow() - interaction.created_at).total_seconds()
    started = loop.time()
    try:
        if interaction.type in (discord.InteractionType.modal_submit, discord.InteractionType.component):
            # Отдельный ответ, чтобы не изменить сообщение плеера.
            await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        else:
            await interaction.response.defer(ephemeral=ephemeral)
        return True
    except discord.NotFound as exc:
        monitor.event("Истекло время ответа Discord", exc)
        name = interaction.command.name if interaction.command else "?"
        print(
            f"Discord отклонил команду /{name} (Unknown interaction). "
            f"Команда дошла до бота через {age_at_start:.1f} с по часам ПК, "
            f"запрос defer шёл {_ms(loop.time() - started)}, "
            f"пинг до Discord {_ms(bot.latency)}. "
            "Запусти python diag.py, чтобы проверить сеть и часы."
        )
        return False


async def dismiss_reply(interaction):
    try:
        await interaction.delete_original_response()
    except discord.HTTPException as exc:
        monitor.event("Закрытие ответа Discord", exc)


async def quiet_ack(interaction):
    # У кнопок defer подтверждает нажатие без сообщения. У slash-команд
    # удаляем только собственный временный ответ, не сообщение с плеером.
    if interaction.type == discord.InteractionType.component:
        await interaction.response.defer()
    else:
        await interaction.response.defer(ephemeral=True)
        await dismiss_reply(interaction)


async def notify(guild_id: int, text: str, **kwargs):
    channel = last_channel.get(guild_id)
    if channel is None:
        return
    try:
        return await channel.send(text, **kwargs)
    except discord.HTTPException as e:
        monitor.event("Не удалось отправить сообщение", e)


async def cleanup_file(filepath: str):
    monitor.files.discard(os.path.basename(filepath))
    last_err = None
    for _ in range(10):
        try:
            os.remove(filepath)
            return
        except FileNotFoundError:
            return
        except OSError as e:  # на Windows файл может быть ещё занят ffmpeg
            last_err = e
            await asyncio.sleep(0.5)
    monitor.event("Удаление временного файла", last_err)


def reset_guild_state(guild_id: int):
    """Очищает очередь и отбрасывает все текущие загрузки сервера."""
    retire_controls(guild_id)
    sessions.pop(guild_id, None)
    generation[guild_id] = generation.get(guild_id, 0) + 1
    loading.discard(guild_id)
    current.pop(guild_id, None)
    starting.pop(guild_id, None)
    restore_paused.discard(guild_id)
    recovery.pending.pop(guild_id, None)
    queues.pop(guild_id, None)
    loop_mode.pop(guild_id, None)
    skip_requested.discard(guild_id)
    # Поток yt-dlp нельзя прервать, поэтому задачу не отменяем:
    # prefetch_next сам увидит, что он устарел, и удалит файл.
    prefetch_tasks.pop(guild_id, None)
    for cache in (prefetch_cache, second_cache):
        cached = cache.pop(guild_id, None)
        if cached is not None:
            spawn(cleanup_file(cached[2]))
    inactive_since.pop(guild_id, None)
    inactivity_warned.discard(guild_id)


def inactivity_reason(guild_id: int, voice_client) -> str | None:
    """'alone' — в канале нет людей, 'silent' — ничего не играет, None — всё в порядке."""
    channel = voice_client.channel
    if channel is not None and not any(not m.bot for m in channel.members):
        return "alone"
    if not voice_client.is_playing() and guild_id not in loading:
        return "silent"
    return None


async def check_inactivity(guild, now: float):
    voice_client = guild.voice_client
    if voice_client is None:
        return
    guild_id = guild.id
    reason = inactivity_reason(guild_id, voice_client)
    if reason is None:
        inactive_since.pop(guild_id, None)
        inactivity_warned.discard(guild_id)
        return

    elapsed = now - inactive_since.setdefault(guild_id, now)
    minutes = AUTO_LEAVE_SEC // 60
    if elapsed >= AUTO_LEAVE_SEC:
        why = "в голосовом канале никого не было" if reason == "alone" else "ничего не играло"
        result = finish_session(guild_id, bot.application_id)
        reset_guild_state(guild_id)
        await voice_client.disconnect()
        await notify(guild_id, f"Выхожу из голосового канала: {minutes} минут {why}. Позови снова через /play.", **result)
    elif elapsed >= AUTO_LEAVE_SEC - WARN_BEFORE_LEAVE_SEC and guild_id not in inactivity_warned:
        inactivity_warned.add(guild_id)
        left = max(1, round((AUTO_LEAVE_SEC - elapsed) / 60))
        if reason == "alone":
            text = f"В голосовом канале никого нет. Через {left} мин выйду, чтобы не тратить ресурсы."
        else:
            text = f"Музыка не играет уже давно. Если ничего не включить через /play, через {left} мин выйду."
        await notify(guild_id, text)


async def inactivity_watcher(interval: float = INACTIVITY_CHECK_SEC):
    """Раз в interval секунд проверяет все голосовые подключения бота."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(interval)
        for voice_client in list(bot.voice_clients):
            try:
                await check_inactivity(voice_client.guild, loop.time())
            except Exception as e:
                monitor.event("Ошибка проверки бездействия", e)


@bot.event
async def on_voice_state_update(member, before, after):
    # Бота выкинули из канала вручную: чистим состояние, иначе очередь продолжит "играть".
    if (bot.user is not None and member.id == bot.user.id and after.channel is None
            and member.guild.id not in recovery.pending):
        reset_guild_state(member.guild.id)


async def watch_event_loop(interval: float = 0.5, threshold: float = 1.0):
    """Пишет в консоль, если что-то блокирует бота (event loop) дольше threshold секунд.
    Пока бот заблокирован, он не может ответить на команды за отведённые Discord 3 секунды."""
    loop = asyncio.get_running_loop()
    while True:
        before = loop.time()
        await asyncio.sleep(interval)
        lag = loop.time() - before - interval
        monitor.lag = max(0, round(lag * 1000))
        if lag > threshold:
            monitor.event(f"Внимание: бот был заблокирован {lag:.1f} с, в это время команды не обрабатывались.")


async def keep_http_warm(interval: float = HTTP_WARMUP_INTERVAL_SEC):
    """Раз в interval секунд делает лёгкий запрос к Discord, чтобы соединение не закрывалось."""
    route = discord.http.Route("GET", "/gateway")
    while True:
        try:
            await bot.http.request(route)
        except Exception as e:  # сеть моргнула: попробуем в следующий раз
            monitor.event("Прогрев соединения не удался", e)
        await asyncio.sleep(interval)


@bot.event
async def on_interaction(interaction):
    if interaction.type == discord.InteractionType.application_command:
        name = (interaction.data or {}).get("name")
        if name in COMMANDS:
            monitor.usage.add("skip" if name == "next" else name)  # next уже считает переходы очереди


def active_sessions():
    for vc in bot.voice_clients:
        gid = vc.guild.id
        if vc.channel is None or gid in recovery.pending:
            continue
        first = current.get(gid) or starting.get(gid)
        tracks = ([first] if first else []) + queues.get(gid, [])
        yield (gid, vc.channel.id, loop_mode.get(gid, LOOP_OFF), tracks,
               vc.is_paused() or gid in restore_paused,
               getattr(last_channel.get(gid), "id", None))


async def restore_session(gid, entry):
    guild = bot.get_guild(gid)
    if not guild or not bot.is_ready() or gid in loading or gid in current:
        return
    channel = guild.get_channel(entry["channel"])
    if not channel or not any(not m.bot for m in channel.members):
        return
    vc = guild.voice_client
    if vc is not None and vc.channel != channel:
        return
    if vc is None:
        vc = await channel.connect()
    if (recovery.pending.get(gid) is not entry or recovery.stopping.is_set()
            or not any(not m.bot for m in channel.members)):
        if gid not in current and gid not in loading:
            await vc.disconnect()
        return
    tracks = [Track(**item) for item in entry["tracks"]]
    recovery.pending.pop(gid)
    queues[gid] = tracks[1:]
    loop_mode[gid] = entry["mode"]
    if entry.get("paused"):
        restore_paused.add(gid)
    chat_id = entry.get("chat")
    if type(chat_id) is int:
        chat = guild.get_channel_or_thread(chat_id)
        if isinstance(chat, discord.abc.Messageable):
            last_channel.setdefault(gid, chat)
    monitor.event("Очередь восстановлена")
    await start_track(gid, tracks[0])


@bot.event
async def on_ready():
    if recovery.worker is None:
        recovery.worker = asyncio.create_task(recovery.run(active_sessions, restore_session, monitor.event))
    monitor.event("Discord подключён")


@bot.event
async def on_guild_join(guild):
    monitor.usage.add("joined")


@bot.event
async def on_guild_remove(guild):
    monitor.usage.add("removed")
    reset_guild_state(guild.id)
    last_channel.pop(guild.id, None)


@dataclass
class Listening:
    tracks: int = 0
    seconds: float = 0
    since: float | None = None
    def resume(self):
        if self.since is None:
            self.since = time.monotonic()

    def pause(self):
        if self.since is not None:
            self.seconds += time.monotonic() - self.since
            self.since = None


sessions: dict[int, Listening] = {}
controls: dict[int, "Player"] = {}


def clock_text(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:" if hours else "") + f"{minutes:02}:{seconds:02}"


class SupportView(discord.ui.View):
    async def interaction_check(self, interaction):
        return await dev_access(interaction)

    def __init__(self, timeout=None):
        super().__init__(timeout=timeout)

    @discord.ui.button(label="Поддержать проект", emoji="💛", custom_id="maxvol:support")
    async def support(self, interaction, button):
        card, view = support_card(interaction.application_id)
        await interaction.response.send_message(embed=card, view=view, ephemeral=True)


def finish_session(gid, app_id):
    session = sessions.pop(gid, None)
    if not session:
        return {}
    session.pause()
    monitor.usage.add("sessions")
    monitor.usage.add("session_tracks", session.tracks)
    monitor.usage.add("seconds", int(session.seconds))
    card = discord.Embed(title="Спасибо, что слушали вместе!", colour=0xE5BC63)
    card.set_author(name="MAXVOL   /   ИТОГИ СЕССИИ")
    card.add_field(name="Время музыки", value=f"**{clock_text(session.seconds)}**")
    card.add_field(name="Треков запущено", value=f"**{session.tracks}**")
    card.set_footer(text="Без пауз и загрузок  •  Повторы учитываются")
    url = support_link("SUPPORT_URL")
    view = discord.ui.View(timeout=None) if url else SupportView(timeout=300)
    if url:
        view.add_item(discord.ui.Button(label="Поддержать проект", emoji="💛", url=url))
    view.add_item(discord.ui.Button(label="Пригласить бота", emoji="➕", url=invite_url(app_id)))
    return dict(embed=card, view=view)


class TrackModal(discord.ui.Modal):
    def __init__(self, gid):
        super().__init__(timeout=300)
        self.gen = generation.get(gid, 0)

    async def on_submit(self, interaction):
        if self.gen != generation.get(interaction.guild_id, 0) or not interaction.guild.voice_client:
            await interaction.response.send_message("Сеанс завершён.", ephemeral=True)
            return
        await self.submit_track(interaction)


class AddTrack(TrackModal, title="Добавить трек"):
    url = discord.ui.TextInput(label="Название песни или ссылка", placeholder="Кино — Группа крови или https://…")

    async def submit_track(self, interaction):
        url = self.url.value.strip()
        if await admit_command(interaction, "play", url=url):
            monitor.usage.add("play")
            await play.callback(interaction, url)


class SearchTrack(TrackModal, title="Поиск треков"):
    query = discord.ui.TextInput(label="Название песни или исполнитель", max_length=200,
                                 placeholder="Кино — Группа крови")

    async def submit_track(self, interaction):
        if await admit_command(interaction, "search"):
            monitor.usage.add("search")
            await search.callback(interaction, self.query.value)


class Player(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.message = None
        self.edit_lock = asyncio.Lock()

    @staticmethod
    def button_state(gid):
        guild = bot.get_guild(gid)
        vc = guild.voice_client if guild else None
        return loop_mode.get(gid, LOOP_OFF), bool(vc and vc.is_paused())

    def style_buttons(self, mode, paused):
        self.toggle.label = "Продолжить" if paused else "Пауза"
        self.toggle.emoji = "▶️" if paused else "⏸️"
        self.toggle.style = discord.ButtonStyle.success if paused else discord.ButtonStyle.primary
        for button, target in ((self.repeat_track, LOOP_TRACK), (self.repeat_queue, LOOP_QUEUE)):
            button.style = discord.ButtonStyle.success if mode == target else discord.ButtonStyle.secondary

    async def refresh_buttons(self, gid):
        async with self.edit_lock:
            if controls.get(gid) is not self or not self.message:
                return
            self.style_buttons(*self.button_state(gid))
            try:
                await self.message.edit(view=self)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                monitor.event("Обновление кнопок плеера", exc)

    async def interaction_check(self, interaction):
        if not await dev_access(interaction):
            return False
        gid = interaction.guild_id
        if controls.get(gid) is not self or gid in skip_requested or not interaction.guild.voice_client:
            await interaction.response.send_message("Этот трек уже сменился.", ephemeral=True)
            return False
        return True

    async def run_action(self, it, command):
        if await admit_command(it, command.name):
            monitor.usage.add("skip" if command.name == "next" else command.name)
            await command.callback(it)

    @discord.ui.button(label="Пауза", emoji="⏸️", style=discord.ButtonStyle.primary)
    async def toggle(self, it, button):
        await self.run_action(it, resume if it.guild.voice_client.is_paused() else pause)

    @discord.ui.button(label="Дальше", emoji="⏭️")
    async def advance(self, it, button):
        await self.run_action(it, next_track)

    @discord.ui.button(label="Очередь", emoji="🎶")
    async def queue(self, it, button):
        await self.run_action(it, show_queue)

    @discord.ui.button(label="Стоп", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def halt(self, it, button):
        await self.run_action(it, stop)

    async def toggle_loop(self, it, mode):
        if await admit_command(it, "loop"):
            monitor.usage.add("loop")
            await set_loop(it, LOOP_OFF if loop_mode.get(it.guild_id) == mode else mode)

    @discord.ui.button(label="Повтор трека", emoji="🔂", row=1)
    async def repeat_track(self, it, button):
        await self.toggle_loop(it, LOOP_TRACK)

    @discord.ui.button(label="Повтор плейлиста", emoji="🔁", row=1)
    async def repeat_queue(self, it, button):
        await self.toggle_loop(it, LOOP_QUEUE)

    async def open_track_modal(self, it, modal):
        voice = it.user.voice
        if not voice or voice.channel != it.guild.voice_client.channel:
            await it.response.send_message("Зайдите в голосовой канал бота.", ephemeral=True)
            return
        await it.response.send_modal(modal(it.guild_id))

    @discord.ui.button(label="Добавить трек", emoji="➕", style=discord.ButtonStyle.success, row=1)
    async def add_track(self, it, button):
        await self.open_track_modal(it, AddTrack)

    @discord.ui.button(label="Поиск треков", emoji="🔍", style=discord.ButtonStyle.primary, row=1)
    async def search_track(self, it, button):
        await self.open_track_modal(it, SearchTrack)

    async def delete_panel(self):
        if self.message:
            try:
                await self.message.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                monitor.event("Удаление панели трека", exc)


def retire_controls(gid):
    view = controls.pop(gid, None)
    if view:
        view.stop()
        if view.message:
            spawn(view.delete_panel())


async def announce_track(gid, track, info):
    title = info.get("title") or track.title
    link = info.get("webpage_url") or track.url
    card = discord.Embed(title=discord.utils.escape_markdown(title)[:250], url=link, colour=0xE5BC63)
    card.set_author(name="MAXVOL   /   СЕЙЧАС ИГРАЕТ")
    image = info.get("thumbnail")
    if image and image.startswith("https://") and len(image) <= 2048:
        card.set_thumbnail(url=image)
    duration = info.get("duration") or track.duration
    if duration:
        card.add_field(name="Длительность", value=clock_text(duration))
    card.add_field(name="В очереди при старте", value=str(len(queues.get(gid, []))))
    if info.get("_vk"):
        card.description = "VK Музыка · оригинальная запись"
    elif info.get("_yandex"):
        card.description = "Яндекс Музыка · оригинальная запись"
    elif info.get("_backup"):
        card.description = "SoundCloud → YouTube · подобранная версия"
    elif track.is_search:
        service = {"vk": "VK Музыка", "yandex": "Яндекс Музыка"}.get(source(track.url or ""), "Spotify")
        card.description = f"[{service}]({track.url})  →  YouTube" if track.url else service
    card.set_footer(text="♪  Управление доступно в голосовом канале бота")
    retire_controls(gid)
    controls[gid] = view = Player()
    state = view.button_state(gid)
    view.style_buttons(*state)
    view.message = await notify(gid, "", embed=card, view=view)
    if controls.get(gid) is not view:
        await view.delete_panel()
    elif not view.message:
        retire_controls(gid)
        await notify(gid, "Сейчас играет: " + discord.utils.escape_mentions(title)[:250])
    elif state != view.button_state(gid):
        await view.refresh_buttons(gid)


async def play_prepared(guild_id: int, track: Track, info: dict, filepath: str, announce: bool = True):
    guild = bot.get_guild(guild_id)
    voice_client = guild.voice_client if guild else None
    if voice_client is None or not voice_client.is_connected():
        # Бот уже вышел из канала: трек играть некуда.
        spawn(cleanup_file(filepath))
        return
    if voice_client.is_playing() or voice_client.is_paused():
        track_event(track, "Конфликт воспроизведения", RuntimeError(), info)
        spawn(cleanup_file(filepath))
        return

    gen = generation.get(guild_id, 0)
    # FFmpegOpusAudio: ffmpeg сам кодирует звук в Opus, а не Python.
    # Так один бот тянет намного больше серверов одновременно.

    def after_playing(error):
        if error:
            bot.loop.call_soon_threadsafe(track_event, track, "Воспроизведение", error, info)
        asyncio.run_coroutine_threadsafe(
            on_track_end(guild_id, track, info, filepath, gen, error is not None), bot.loop
        )

    source = None
    try:
        source = discord.FFmpegOpusAudio(filepath, executable=FFMPEG_PATH, options="-vn")
        voice_client.play(source, after=after_playing)
    except Exception as exc:
        spawn(cleanup_file(filepath))
        if source is not None:
            source.cleanup()
        track_event(track, "Запуск FFmpeg", exc, info)
        monitor.usage.add("errors")
        report_skip(guild_id, track, "player")
        await play_next(guild_id)
        return
    current[guild_id] = track
    if guild_id in restore_paused:
        restore_paused.discard(guild_id)
        voice_client.pause()
    monitor.usage.add("starts")

    session = sessions.setdefault(guild_id, Listening())
    session.tracks += 1
    if not voice_client.is_paused():
        session.resume()
    maybe_start_prefetch(guild_id)
    if announce or guild_id not in controls:
        await announce_track(guild_id, track, info)


async def on_track_end(guild_id: int, track: Track, info: dict, filepath: str, gen: int, failed: bool):
    """Трек закончился (доиграл, /next, /stop или ошибка): решаем, что играть дальше."""
    if failed:
        monitor.usage.add("errors")
    if generation.get(guild_id, 0) != gen or recovery.stopping.is_set():
        # /stop или /leave: ничего не повторяем.
        spawn(cleanup_file(filepath))
        return

    if guild_id in sessions:
        sessions[guild_id].pause()
    if failed:
        report_skip(guild_id, track, "player")
    skipped = guild_id in skip_requested
    skip_requested.discard(guild_id)
    if current.get(guild_id) is track:
        current.pop(guild_id, None)
    mode = loop_mode.get(guild_id, LOOP_OFF)
    queue = queues.setdefault(guild_id, [])
    replay_same_file = not failed and (
        (mode == LOOP_TRACK and not skipped)
        or (mode == LOOP_QUEUE and not queue and not skipped)  # в очереди только этот трек
    )
    if replay_same_file:
        # Файл уже скачан, качать заново не нужно.
        await play_prepared(guild_id, track, info, filepath, announce=False)
        return

    retire_controls(guild_id)
    spawn(cleanup_file(filepath))
    if mode == LOOP_QUEUE and not failed and (queue or not skipped):
        queue.append(track)
    await play_next(guild_id)


REASONS = {
    "network": "временный сбой сети или сервиса",
    "restricted": "ограничение доступа",
    "missing": "запись недоступна",
    "limit": "лимит ресурсов или размера",
    "player": "ошибка воспроизведения",
    "unknown": "причина не определена",
}


class BackupFailure(Exception):
    def __init__(self, service, direct, backup):
        self.reason = failure_reason(backup)
        super().__init__(f"{service} — {direct}. YouTube — {public_detail(backup)}")


def failure_reason(exc):
    if isinstance(exc, BackupFailure):
        return exc.reason
    # В журнал попадает только категория, без исходного текста, URL и имён.
    text = str(exc).casefold()
    if type(exc).__name__ == "TimedOutError" or isinstance(exc, (TimeoutError, ConnectionError)) or any(s in text for s in (
            "timed out", "timeout", "connection reset", "connection refused",
            "temporary failure", "network is unreachable", "remote end closed",
            "getaddrinfo failed", "http error 50", "http error 52")):
        return "network"
    if any(s in text for s in ("http error 403", "http error 401", "http error 429",
                               "sign in", "private", "geo-restricted")):
        return "restricted"
    if any(s in text for s in ("http error 404", "http error 410", "unavailable", "removed", "deleted")):
        return "missing"
    if any(s in text for s in ("места", "размер", "длинный", "too large", "disk full")):
        return "limit"
    return "unknown"


_track_numbers = weakref.WeakKeyDictionary()
_numbers = itertools.count(1)


def track_label(track):
    if track not in _track_numbers:
        _track_numbers[track] = next(_numbers)
    service = {"soundcloud": "SoundCloud", "spotify": "Spotify",
               "youtube": "YouTube", "vk": "VK Музыка", "yandex": "Яндекс Музыка"}[source(track.url or track.query)]
    if track.is_search and service == "Spotify":
        service += " → YouTube"
    return f"#{_track_numbers[track]} · {service}"


def track_event(track, message, error=None, info=None):
    if info is not None:
        message = f"{track_label(track)} · {message}"
    title = (info or {}).get("title") or (track.title if not track.needs_meta else "")
    if not title or title in (track.query, track.url) or re.search(r"://|www\.|ytsearch\d*:", title, re.I):
        title = "Название неизвестно"
    monitor.event(message, error, title=" ".join(title.split())[:180])


def error_detail(exc):
    if isinstance(exc, BackupFailure):
        return str(exc)
    # Только известные признаки. Текст ответа сервиса может содержать приватные ссылки.
    if isinstance(exc, (YandexUnavailable, vk_music.VKError)):
        return str(exc)
    if type(exc).__name__ == "UnauthorizedError":
        return "Яндекс отклонил авторизацию"
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimedOutError":
        return "истекло время ожидания"
    message = str(exc).casefold()
    status = re.search(r"\bhttp(?: error)?\s+([45]\d\d)\b", message)
    if status:
        code = status[1]
        detail = {"401": "нужна авторизация", "403": "доступ запрещён",
                  "404": "запись не найдена", "410": "запись удалена",
                  "429": "слишком много запросов"}.get(code, REASONS[failure_reason(exc)])
        return f"HTTP {code} · {detail}"
    for markers, detail in (
        (("timed out", "timeout"), "истекло время ожидания"),
        (("getaddrinfo failed", "name resolution"), "ошибка DNS"),
        (("requested format is not available", "no video formats", "no audio formats"), "нет доступного формата"),
        (("sign in", "login required"), "сервис требует входа"),
        (("geo-restricted", "in your country"), "региональное ограничение"),
        (("private track", "private video"), "закрытая запись"),
        (("unable to extract", "failed to parse"), "не удалось разобрать ответ сервиса"),
        (("недостаточно данных для подбора",), "нет названия или длительности"),
        (("ничего не нашлось", "нет совпадения", "no match"), "нет подходящей записи"),
    ):
        if any(marker in message for marker in markers):
            return detail
    return REASONS[failure_reason(exc)]


def public_detail(exc):
    if isinstance(exc, (YandexUnavailable, vk_music.VKError)):
        return "прямая загрузка недоступна"
    return error_detail(exc)


class RetryTrack(discord.ui.View):
    def __init__(self, gid, track):
        super().__init__(timeout=300)
        self.gid, self.track = gid, track
        self.gen = generation.get(gid, 0)
        self.used = False

    @discord.ui.button(label="Повторить загрузку", emoji="🔄")
    async def retry(self, it, button):
        gid = self.gid
        if (it.guild_id != gid or self.used or self.gen != generation.get(gid, 0)
                or not it.guild.voice_client or not it.guild.voice_client.is_connected()):
            await it.response.send_message("Попытка уже использована или сессия завершена.", ephemeral=True)
            return
        if not await admit_command(it, "play"):
            return
        queue = queues.setdefault(gid, [])
        if len(queue) >= MAX_QUEUE_LEN:
            await it.response.send_message("Очередь заполнена.", ephemeral=True)
            return
        self.used = True
        self.stop()
        monitor.usage.add("retry_click")
        queue.append(self.track)
        if gid in current or gid in loading:
            maybe_start_prefetch(gid)
        else:
            track = queue.pop(0)
            loading.add(gid)
            starting[gid] = track
            spawn(start_reserved(gid, track, self.gen))
        await it.response.edit_message(content="Трек возвращён в очередь.", view=None)


async def start_reserved(gid, track, gen):
    if generation.get(gid, 0) == gen and starting.get(gid) is track:
        await start_track(gid, track)


def report_skip(gid, track, reason, error=None):
    monitor.usage.add("auto_skip")
    monitor.usage.add("skip_" + reason)
    title = discord.utils.escape_markdown(track.title)[:160]
    detail = public_detail(error) if error is not None else REASONS[reason]
    spawn(notify(gid, f"Не удалось воспроизвести {title}. {detail}.",
                 view=RetryTrack(gid, track), allowed_mentions=discord.AllowedMentions.none()))


async def download_track(track, valid, *, background=False, retry_direct=False):
    service = source(track.url or "")
    if not track.is_search or service not in ("vk", "yandex"):
        return await monitor.download(resolve_and_download, track, background=background, valid=valid)

    label = track_label(track)
    try:
        info, path = await monitor.download(download_vk if service == "vk" else download_yandex, track,
                                            background=background, valid=valid)
    except Exception as exc:
        if not valid() or failure_reason(exc) == "limit" or (isinstance(exc, OSError) and exc.errno == errno.ENOSPC):
            raise
        if retry_direct and failure_reason(exc) == "network":
            raise
        direct_detail = public_detail(exc)
        track_event(track, f"{label} · {error_detail(exc)} · резерв YouTube", exc)
    else:
        monitor.usage.add(service + "_direct")
        track_event(track, f"{label} · прямая загрузка")
        return info, path

    monitor.usage.add(service + "_backup_try")
    try:
        info, path = await monitor.download(resolve_and_download, track, background=background,
                                            valid=valid, service="youtube")
    except Exception as exc:
        if valid():
            track_event(track, f"{label} → YouTube · сбой резерва · {error_detail(exc)}", exc)
            name = "Яндекс Музыка" if service == "yandex" else "VK Музыка"
            raise BackupFailure(name, direct_detail, exc) from exc
        raise
    monitor.usage.add(service + "_backup_ok")
    track_event(track, f"{label} → YouTube · резервная запись загружена")
    return info, path


async def download_for_playback(gid, track, gen):
    def valid():
        return generation.get(gid, 0) == gen and not recovery.stopping.is_set()

    direct_retries = 2 if source(track.url or "") == "yandex" else 1
    for attempt, delay in enumerate((0, 1, 3)):
        if delay:
            await asyncio.sleep(delay)
            if not valid():
                raise RuntimeError("Загрузка отменена")
            monitor.usage.add("retry")
        try:
            return await download_track(track, valid, retry_direct=attempt < direct_retries)
        except Exception as exc:
            reason = failure_reason(exc)
            if valid() and reason == "network" and attempt < 2:
                track_event(track, f"{track_label(track)} · попытка {attempt + 1} · {error_detail(exc)} · будет повтор")
                continue
            if (valid() and not track.is_search and source(track.query) == "soundcloud"
                    and reason not in ("limit", "restricted")):
                monitor.usage.add("backup_try")
                label = track_label(track)
                track_event(track, f"{label} · загрузка · {error_detail(exc)} · пробуем резерв YouTube", exc)
                stage = "подготовка и поиск"
                try:
                    alternate = await monitor.limits.meta(soundcloud_backup, track)
                    stage = "загрузка записи"
                    info, path = await monitor.download(resolve_and_download, alternate, valid=valid)
                    info["_backup"] = True
                    monitor.usage.add("backup_ok")
                    track_event(track, f"{label} → YouTube · резервная запись загружена")
                    return info, path
                except Exception as backup_error:
                    if valid():
                        track_event(track, f"{label} → YouTube · резерв · {stage} · {error_detail(backup_error)} · трек пропущен", backup_error)
            elif valid():
                track_event(track, f"{track_label(track)} · загрузка · {error_detail(exc)} · трек пропущен", exc)
            raise


async def start_track(guild_id: int, track: Track):
    gen = generation.get(guild_id, 0)
    loading.add(guild_id)
    starting[guild_id] = track
    def prepare_if_slow():
        limits = monitor.limits
        if (generation.get(guild_id, 0) == gen and starting.get(guild_id) is track
                and not limits.waiting and not limits.downloads.locked() and not limits.background.locked()):
            maybe_start_prefetch(guild_id)

    timer = asyncio.get_running_loop().call_later(2, prepare_if_slow)
    try:
        try:
            info, filepath = await download_for_playback(guild_id, track, gen)
        finally:
            timer.cancel()
    except Exception as e:
        if generation.get(guild_id, 0) == gen and not recovery.stopping.is_set():
            reason = failure_reason(e)
            starting.pop(guild_id, None)
            loading.discard(guild_id)
            report_skip(guild_id, track, reason, e)
            await play_next(guild_id)
        return

    if generation.get(guild_id, 0) != gen or recovery.stopping.is_set():
        # Пока трек качался, нажали /stop или /leave.
        spawn(cleanup_file(filepath))
        return

    loading.discard(guild_id)
    starting.pop(guild_id, None)
    await play_prepared(guild_id, track, info, filepath)


def maybe_start_prefetch(guild_id: int):
    if guild_id in prefetch_tasks or recovery.stopping.is_set():
        return
    queue = queues.get(guild_id)
    if not queue:
        return
    index = int(guild_id in prefetch_cache)
    if index:
        stats = monitor.metrics
        if (len(queue) < 2 or guild_id in second_cache or monitor.limits.waiting
                or monitor.limits.background.locked() or stats.get("disk_free", 0) < 3
                or stats.get("free_mb", 0) < 512 or stats.get("cpu", 100) >= 80):
            return
    prefetch_tasks[guild_id] = asyncio.create_task(prefetch_next(guild_id, queue[index]))


async def prefetch_next(guild_id: int, track: Track):
    me = asyncio.current_task()
    gen = generation.get(guild_id, 0)
    try:
        info, filepath = await download_track(track, background=True,
            valid=lambda: prefetch_tasks.get(guild_id) is me)
    except Exception as e:
        if prefetch_tasks.get(guild_id) is me:
            queue = queues.get(guild_id, [])
            if (isinstance(e, NoSearchMatch) and track.is_search and track in queue
                    and generation.get(guild_id, 0) == gen and not recovery.stopping.is_set()):
                # Все варианты запроса уже проверены. Ручной повтор остаётся доступен.
                prefetch_tasks.pop(guild_id)
                queue.remove(track)
                track_event(track, f"{track_label(track)} · предзагрузка · {error_detail(e)} · трек пропущен", e)
                report_skip(guild_id, track, "missing", e)
                maybe_start_prefetch(guild_id)
                return
            track_event(track, f"{track_label(track)} · предзагрузка · {error_detail(e)}", e)
        info = filepath = None

    is_current = prefetch_tasks.get(guild_id) is me
    if is_current:
        prefetch_tasks.pop(guild_id, None)

    if filepath is None:
        return

    queue = queues.get(guild_id) or []
    if is_current and generation.get(guild_id, 0) == gen:
        if queue and queue[0] is track and guild_id not in prefetch_cache:
            prefetch_cache[guild_id] = (track, info, filepath)
            maybe_start_prefetch(guild_id)
            return
        if (len(queue) > 1 and queue[1] is track and guild_id in prefetch_cache
                and guild_id not in second_cache):
            second_cache[guild_id] = (track, info, filepath)
            return
    spawn(cleanup_file(filepath))


async def play_next(guild_id: int):
    queue = queues.get(guild_id)
    if not queue:
        restore_paused.discard(guild_id)
        return
    monitor.usage.add("next")
    if guild_id in prefetch_cache and prefetch_cache[guild_id][0] is queue[0]:
        monitor.usage.add("ready")
    while guild_id not in prefetch_cache and (pending := prefetch_tasks.get(guild_id)):
        gen = generation.get(guild_id, 0)
        loading.add(guild_id)
        await asyncio.shield(pending)
        if generation.get(guild_id, 0) != gen or recovery.stopping.is_set():
            return
        loading.discard(guild_id)
        # Предзагрузка могла пропустить запись и запустить следующую.
        if not queue:
            restore_paused.discard(guild_id)
            return
    track = queue.pop(0)

    cached = prefetch_cache.pop(guild_id, None)
    second = second_cache.pop(guild_id, None)
    if second:
        if queue and second[0] is queue[0]:
            prefetch_cache[guild_id] = second
        else:
            spawn(cleanup_file(second[2]))
    if cached is not None and cached[0] is track:
        _, info, filepath = cached
        await play_prepared(guild_id, track, info, filepath)
    else:
        if cached is not None:
            spawn(cleanup_file(cached[2]))
        await start_track(guild_id, track)


@bot.tree.command(name="ping", description="Проверка что бот жив")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! 🏓")


def invite_url(application_id):
    permissions = discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True, connect=True, speak=True
    )
    return discord.utils.oauth_url(
        application_id, permissions=permissions, scopes=("bot", "applications.commands")
    )


@bot.tree.command(name="invite", description="Добавить MAXVOL на свой сервер Discord")
async def invite(interaction: discord.Interaction):
    url = invite_url(interaction.application_id)
    card = discord.Embed(
        title="🎵 MAXVOL",
        description="Слушай любимую музыку вместе с друзьями в Discord.\n\n"
                    "**YouTube · SoundCloud · Spotify · Яндекс Музыка · VK Музыка**",
        colour=0xE5BC63,
    )
    if bot.user:
        card.set_thumbnail(url=bot.user.display_avatar.url)
    card.set_footer(text="После установки зайди в голосовой канал и введи /play")
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Добавить на свой сервер", emoji="➕", url=url))
    await interaction.response.send_message(embed=card, view=view)


def support_link(key):
    url = os.getenv(key, "").strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and len(url) <= 512 and not any(c.isspace() for c in url):
            return url
    except ValueError:
        pass
    return None


def support_card(application_id):
    today = now()
    month = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
             "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")[today.month - 1]
    goal = os.getenv("SUPPORT_GOAL", "399").strip()
    goal = int(goal) if goal.isdecimal() and len(goal) <= 9 and int(goal) else 399
    links = [(f"{amount} ₽", support_link(f"SUPPORT_URL_{amount}")) for amount in (50, 100, 200)]
    links.append(("Поддержать проект", support_link("SUPPORT_URL")))
    view = discord.ui.View(timeout=None)
    for label, url in links:
        if url:
            view.add_item(discord.ui.Button(label=label, url=url))
    if view.children:
        message = "MAXVOL бесплатен для всех. Если нравится бот, можно помочь с оплатой сервера."
    else:
        message = "Нравится MAXVOL? Поддержите проект — пригласите бота на свой сервер."
        view.add_item(discord.ui.Button(label="Пригласить MAXVOL", url=invite_url(application_id)))
    card = discord.Embed(title="MAXVOL · Поддержка проекта", description=message, colour=0xE5BC63)
    progress = f"Цель на месяц — **{goal} ₽**"
    total = os.getenv("SUPPORT_RAISED", "").strip()
    if (os.getenv("SUPPORT_MONTH") == today.strftime("%Y-%m")
            and total.isdecimal() and len(total) <= 9):
        raised = int(total)
        percent = min(100, raised * 100 // goal)
        filled = percent // 5
        bar = "█" * filled + "░" * (20 - filled)
        progress = f"`{bar}` **{percent}%**\nСобрано **{raised} ₽** из {goal} ₽"
    card.add_field(name=f"Аренда сервера · {month} {today.year}", value=progress)
    return card, view


@bot.tree.command(name="join", description="Бот заходит в твой голосовой канал")
async def join(interaction: discord.Interaction):
    if interaction.user.voice is None:
        await interaction.response.send_message("Сначала зайди сам в голосовой канал.", ephemeral=True)
        return

    channel = interaction.user.voice.channel
    if not await safe_defer(interaction):
        return
    try:
        client = interaction.guild.voice_client
        if client is None:
            await channel.connect()
        elif client.channel != channel:
            await client.move_to(channel)
    except (discord.ClientException, asyncio.TimeoutError) as e:
        monitor.event("Ошибка подключения", e)
        await interaction.followup.send("Не получилось подключиться к голосовому каналу.")
        return

    last_channel[interaction.guild.id] = interaction.channel
    text = f"Подключился к {channel.name}"
    card, view = support_card(interaction.application_id)
    try:
        await interaction.followup.send(text, embed=card, view=view)
    except discord.Forbidden:
        await interaction.followup.send(text)


async def fill_missing_titles(guild_id: int, tracks: list[Track]):
    """SoundCloud отдаёт плейлист без названий: догружаем их в фоне, по несколько сразу."""
    gen = generation.get(guild_id, 0)

    async def one(track: Track):
        async with monitor.limits.metadata:
            if not track.needs_meta or generation.get(guild_id, 0) != gen:
                return
            try:
                await asyncio.to_thread(fetch_meta, track)
            except Exception as e:
                track_event(track, f"{track_label(track)} · получение названия · {error_detail(e)}", e)

    for offset in range(0, len(tracks), 4):
        if generation.get(guild_id, 0) != gen:
            break
        await asyncio.gather(*(one(t) for t in tracks[offset:offset+4] if t.needs_meta))


async def tracks_for_url(url: str) -> tuple[str | None, list[Track]]:
    """Плейлисты, Яндекс Музыку и Spotify разбираем сразу, а обычную ссылку не трогаем: её быстрее сразу скачать."""
    if is_playlist_url(url) or spotify.is_spotify_url(url) or is_yandex(url) or is_vk(url):
        return await monitor.limits.meta(resolve_tracks, url)
    return None, [Track(query=url, title=url, url=url)]


async def find_songs(interaction, query):
    if not query or len(query) > 200:
        await interaction.followup.send("Введи название песни от 1 до 200 символов.", ephemeral=True)
        return []
    try:
        tracks = await monitor.limits.meta(search_youtube, query)
    except Exception as exc:
        monitor.event("Ошибка поиска YouTube", exc)
        await interaction.followup.send("Поиск YouTube недоступен. Попробуй позже.", ephemeral=True)
        return []
    if not tracks:
        await interaction.followup.send("Ничего не нашлось. Уточни название или исполнителя.", ephemeral=True)
    return tracks


class SearchResults(discord.ui.View):
    def __init__(self, owner, gen, tracks):
        super().__init__(timeout=60)
        self.owner = owner
        self.gen = gen
        self.message = None
        for number, track in enumerate(tracks, 1):
            button = discord.ui.Button(label=str(number), style=discord.ButtonStyle.primary)
            async def choose(it, selected=track):
                if it.user.id != self.owner or self.is_finished() or self.gen != generation.get(it.guild.id, 0):
                    await it.response.send_message("Выбор недоступен. Повтори /search.", ephemeral=True)
                    return
                if not await admit_command(it, "play", url=selected.url):
                    return
                self.stop()
                if await safe_defer(it, ephemeral=True):
                    await self.close_menu(f"Выбран трек · {discord.utils.escape_markdown(selected.title[:150])}")
                    monitor.usage.add("play")
                    await play_request(it, selected.url, self.gen, selected)
            button.callback = choose
            self.add_item(button)

    async def close_menu(self, text):
        try:
            await self.message.edit(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def on_timeout(self):
        if self.message:
            await self.close_menu("Время выбора истекло. Повтори /search.")


@bot.tree.command(name="search", description="Найти на YouTube до пяти треков и выбрать один")
@discord.app_commands.describe(query="Название песни или исполнитель")
async def search(interaction: discord.Interaction, query: str):
    gid = interaction.guild.id
    gen = generation.get(gid, 0)
    if not await safe_defer(interaction, ephemeral=True):
        return
    tracks = await find_songs(interaction, query.strip())
    if not tracks:
        return
    if gen != generation.get(gid, 0):
        await interaction.followup.send("Запрос отменён.", ephemeral=True)
        return
    view = SearchResults(interaction.user.id, gen, tracks)
    lines = ["**YouTube · выбери трек за 60 секунд**"]
    for number, track in enumerate(tracks, 1):
        title = discord.utils.escape_markdown(" ".join(track.title.split())[:150])
        duration = f" · {clock_text(track.duration)}" if track.duration else ""
        lines.append(f"**{number}.** {title}{duration}")
    view.message = await interaction.followup.send("\n".join(lines), view=view, ephemeral=True, wait=True,
                                                   allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="play", description="Включить песню по названию или открыть ссылку на трек, альбом или плейлист")
@discord.app_commands.describe(url="Название песни для поиска на YouTube или ссылка")
async def play(interaction: discord.Interaction, url: str):
    guild_id = interaction.guild.id
    gen = generation.get(guild_id, 0)
    if interaction.user.voice is None:
        await interaction.response.send_message("Сначала зайди в голосовой канал.", ephemeral=True)
        return

    url = url.strip()
    is_link = re.match(r"(?i)^(?:[a-z][\w+.-]*://|https?:|www\.|//|\S+\.\w+/)", url)
    try:
        if is_link:
            url = validate_url(url)
    except (UnsupportedUrlError, ValueError) as e:
        monitor.usage.add("invalid")
        await interaction.response.send_message(str(e), ephemeral=True)
        return

    if not await safe_defer(interaction, ephemeral=True):
        return

    selected = None
    if not is_link:
        results = await find_songs(interaction, url)
        if not results:
            return
        selected = results[0]
        url = selected.url
    await play_request(interaction, url, gen, selected)


async def play_request(interaction, url, gen, selected=None):
    guild_id = interaction.guild.id
    voice = interaction.user.voice
    client = interaction.guild.voice_client
    if (gen != generation.get(guild_id, 0) or not voice
            or (selected and client and client.channel != voice.channel)):
        await interaction.followup.send("Запрос отменён. Проверь голосовой канал.", ephemeral=True)
        return
    service = source(url)
    monitor.usage.request(service)

    channel = interaction.user.voice.channel
    try:
        if interaction.guild.voice_client is None:
            await channel.connect()
        elif interaction.guild.voice_client.channel != channel:
            await interaction.guild.voice_client.move_to(channel)
    except (discord.ClientException, asyncio.TimeoutError) as e:
        monitor.event("Ошибка подключения", e)
        await interaction.followup.send("Не получилось подключиться к голосовому каналу.")
        return

    try:
        playlist_title, tracks = (None, [selected]) if selected else await tracks_for_url(url)
    except Exception as e:
        monitor.event(f"Разбор ссылки · {service}", e)
        monitor.usage.add(service + "_parse")
        await interaction.followup.send(f"Не удалось открыть ссылку: {user_error(e)}")
        return

    voice_client = interaction.guild.voice_client
    if gen != generation.get(guild_id, 0) or voice_client is None:
        await interaction.followup.send("Запрос отменён.")
        return
    queue = queues.setdefault(guild_id, [])
    # loading: первый трек ещё качается, поэтому второй /play тоже идёт в очередь,
    # а не пытается запустить проигрывание параллельно ("Already playing audio").
    busy = (voice_client.is_playing() or voice_client.is_paused()
            or guild_id in loading or guild_id in current)
    notices = []
    if service == "vk" and playlist_title is not None:
        total = tracks[0].vk_total
        if total and total > len(tracks):
            notices.append(f"VK Музыка · получено {len(tracks)} из {total} треков.")
            monitor.usage.add("vk_partial")
        elif not total:
            notices.append(f"VK Музыка · получено {len(tracks)} треков. Размер плейлиста неизвестен.")
    to_start = None if busy else tracks.pop(0)
    recovery.pending.pop(guild_id, None)

    free = MAX_QUEUE_LEN - len(queue)
    if len(tracks) > free:
        dropped = len(tracks) - max(free, 0)
        tracks = tracks[: max(free, 0)]
    else:
        dropped = 0
    monitor.usage.add("dropped", dropped)
    monitor.usage.add(service + "_tracks", len(tracks) + int(to_start is not None))
    if playlist_title is not None:
        monitor.usage.add("lists")
    if busy and not tracks:
        await interaction.followup.send(f"Очередь заполнена (максимум {MAX_QUEUE_LEN} треков).")
        return

    last_channel[guild_id] = interaction.channel
    if playlist_title is None and busy:
        track = tracks[0]
        # Резервируем позицию до первого await после проверки лимита.
        queue.append(track)
        maybe_start_prefetch(guild_id)
        if track.title == track.query:
            try:
                track.title = await monitor.limits.meta(get_title, track.query)
            except Exception:
                pass
        if gen != generation.get(guild_id, 0):
            await interaction.followup.send("Запрос отменён.")
            return
        await dismiss_reply(interaction)
        return

    queue.extend(tracks)
    if to_start:
        loading.add(guild_id)
        starting[guild_id] = to_start
    if dropped:
        notices.append(f"{dropped} треков не влезли: в очереди максимум {MAX_QUEUE_LEN}.")
    if notices:
        try:
            await interaction.followup.send("\n".join(notices), ephemeral=True)
        except discord.HTTPException:
            pass
    else:
        await dismiss_reply(interaction)
    if gen != generation.get(guild_id, 0):
        return

    if any(t.needs_meta for t in tracks):
        spawn(fill_missing_titles(guild_id, tracks))

    if to_start:
        await start_track(guild_id, to_start)
    else:
        maybe_start_prefetch(guild_id)


LOOP_CHOICES = [
    discord.app_commands.Choice(name="выключить", value=LOOP_OFF),
    discord.app_commands.Choice(name="текущий трек", value=LOOP_TRACK),
    discord.app_commands.Choice(name="вся очередь", value=LOOP_QUEUE),
]


@bot.tree.command(name="loop", description="Зациклить текущий трек или всю очередь")
@discord.app_commands.describe(mode="Что повторять")
@discord.app_commands.choices(mode=LOOP_CHOICES)
async def loop_cmd(interaction: discord.Interaction, mode: discord.app_commands.Choice[str]):
    await set_loop(interaction, mode.value)


async def set_loop(interaction, mode):
    gid = interaction.guild.id
    loop_mode[gid] = mode
    await ack_and_refresh(interaction)


async def ack_and_refresh(interaction):
    gid = interaction.guild.id
    view = controls.get(gid)
    await quiet_ack(interaction)
    if view:
        await view.refresh_buttons(gid)


@bot.tree.command(name="next", description="Перейти к следующему треку")
async def next_track(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not (voice_client.is_playing() or voice_client.is_paused()):
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    last_channel[interaction.guild.id] = interaction.channel
    skip_requested.add(interaction.guild.id)
    monitor.usage.add("skips")
    voice_client.stop()
    await quiet_ack(interaction)


def format_queue(queue: list[Track], mode: str = LOOP_OFF) -> str:
    lines = []
    for i, track in enumerate(queue[:QUEUE_SHOW_LIMIT]):
        title = discord.utils.escape_markdown(track.title)
        lines.append(f"{i + 1}. [{title}](<{track.url}>)" if track.url else f"{i + 1}. {title}")
    header = "Очередь" + (f" ({LOOP_LABELS[mode]})" if mode != LOOP_OFF else "")
    text = header + ":\n" + "\n".join(lines)
    if len(queue) > QUEUE_SHOW_LIMIT:
        text += f"\n…и ещё {len(queue) - QUEUE_SHOW_LIMIT}"
    return text[:2000]  # лимит длины сообщения Discord


@bot.tree.command(name="queue", description="Показать очередь треков")
async def show_queue(interaction: discord.Interaction):
    queue = queues.get(interaction.guild.id, [])
    if not queue:
        await interaction.response.send_message("Очередь пуста.", ephemeral=True)
        return
    mode = loop_mode.get(interaction.guild.id, LOOP_OFF)
    await interaction.response.send_message(format_queue(queue, mode), ephemeral=True)


@bot.tree.command(name="pause", description="Поставить на паузу")
async def pause(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not voice_client.is_playing():
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    voice_client.pause()
    if interaction.guild.id in sessions:
        sessions[interaction.guild.id].pause()
    await ack_and_refresh(interaction)


@bot.tree.command(name="resume", description="Снять с паузы")
async def resume(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not voice_client.is_paused():
        await interaction.response.send_message("Сейчас не на паузе.", ephemeral=True)
        return
    last_channel[interaction.guild.id] = interaction.channel
    voice_client.resume()
    if interaction.guild.id in sessions:
        sessions[interaction.guild.id].resume()
    await ack_and_refresh(interaction)


@bot.tree.command(name="stop", description="Остановить и очистить очередь")
async def stop(interaction: discord.Interaction):
    result = finish_session(interaction.guild.id, interaction.application_id)
    reset_guild_state(interaction.guild.id)
    voice_client = interaction.guild.voice_client
    if voice_client is not None:
        voice_client.stop()
    await interaction.response.send_message("Остановлено, очередь очищена.", **result)


@bot.tree.command(name="leave", description="Бот выходит из голосового канала")
async def leave(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None:
        await interaction.response.send_message("Я не в голосовом канале.", ephemeral=True)
        return

    result = finish_session(interaction.guild.id, interaction.application_id)
    reset_guild_state(interaction.guild.id)
    await voice_client.disconnect()
    await interaction.response.send_message("Отключился.", **result)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: discord.app_commands.AppCommandError):
    original = getattr(error, "original", error)
    name = interaction.command.name if interaction.command else "?"
    if isinstance(original, discord.NotFound) and original.code == 10062:
        monitor.event("Истекло время ответа Discord", original)
        return
    monitor.event("Обработка команды", original)
    try:
        if interaction.response.is_done():
            await interaction.followup.send("Произошла ошибка, подробности в консоли бота.", ephemeral=True)
        else:
            await interaction.response.send_message("Произошла ошибка, подробности в консоли бота.", ephemeral=True)
    except discord.HTTPException:
        pass


def acquire_instance_lock(port: int = INSTANCE_LOCK_PORT) -> socket.socket:
    """Не даёт запустить вторую копию бота на этом компьютере."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        raise SystemExit(
            "Бот уже запущен на этом компьютере. Закрой старое окно с ботом "
            "(или процесс python.exe в диспетчере задач) и запусти снова."
        )
    return sock


_instance_lock: socket.socket | None = None


def main():
    global _instance_lock
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN не задан в .env")
    _instance_lock = acquire_instance_lock()  # держим сокет открытым, пока бот работает
    bot.run(TOKEN)


if __name__ == "__main__":
    main()
