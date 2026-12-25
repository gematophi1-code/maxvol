import asyncio
import os
import threading
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import yt_dlp

import bot as botmod

GUILD_ID = 111


class FakeVoiceClient:
    """Имитирует discord.VoiceClient: проигрывание, паузу, stop и after-callback."""

    def __init__(self, guild, channel):
        self.guild = guild
        self.channel = channel
        self.connected = True
        self.playing = False
        self.paused = False
        self.after = None
        self.played = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing and not self.paused

    def is_paused(self):
        return self.playing and self.paused

    def play(self, source, after=None):
        if self.playing:
            raise discord.ClientException("Already playing audio.")
        self.playing = True
        self.paused = False
        self.after = after
        self.played.append(source)

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def _end(self):
        if not self.playing:
            return
        self.playing = False
        self.paused = False
        after, self.after = self.after, None
        if after:
            after(None)

    def stop(self):
        self._end()

    def finish(self):
        """Трек доиграл до конца."""
        self._end()

    async def move_to(self, channel):
        self.channel = channel

    async def disconnect(self, force=False):
        self._end()
        self.connected = False
        self.guild.voice_client = None


class FakeDownloader:
    """Подмена resolve_and_download: создаёт настоящие временные файлы,
    умеет «зависать» на загрузке, пока тест не отпустит."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.gates: dict[str, threading.Event] = {}
        self.started: list[str] = []
        self.fail: set[str] = set()
        self.files: list[str] = []
        self._n = 0
        self._lock = threading.Lock()

    def hold(self, url):
        self.gates[url] = threading.Event()
        return self.gates[url]

    def __call__(self, track):
        url = track.query
        self.started.append(url)
        gate = self.gates.get(url)
        if gate is not None:
            assert gate.wait(5), "тест не отпустил загрузку"
        if url in self.fail:
            raise yt_dlp.utils.DownloadError("ERROR: secret C:\\Users\\path details")
        with self._lock:
            self._n += 1
            path = os.path.join(self.tmp_path, f"{self._n}.webm")
        with open(path, "w") as f:
            f.write("audio")
        self.files.append(path)
        return {"title": f"Title {url[-1]}", "webpage_url": url, "duration": 104}, path


async def wait_for(cond, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("условие не выполнилось вовремя")
        await asyncio.sleep(0.01)


async def settle():
    """Даём отработать фоновым задачам (cleanup, play_next)."""
    for _ in range(5):
        await asyncio.sleep(0.02)


@pytest.fixture
async def env(tmp_path, monkeypatch):
    for d in (botmod.queues, botmod.last_channel, botmod.prefetch_cache,
              botmod.second_cache, botmod.prefetch_tasks, botmod.inactive_since, botmod.generation,
              botmod.sessions, botmod.controls, botmod.current, botmod.loop_mode):
        d.clear()
    botmod.loading.clear()
    botmod.starting.clear()
    botmod.restore_paused.clear()
    botmod.skip_requested.clear()
    botmod.inactivity_warned.clear()

    botmod.bot.loop = asyncio.get_running_loop()

    guild = MagicMock()
    guild.id = GUILD_ID
    guild.voice_client = None

    voice_channel = MagicMock()
    voice_channel.name = "Музыка"

    async def connect(**kwargs):
        guild.voice_client = FakeVoiceClient(guild, voice_channel)
        return guild.voice_client

    voice_channel.connect = AsyncMock(side_effect=connect)

    text_channel = MagicMock()
    text_channel.send = AsyncMock()

    monkeypatch.setattr(botmod.bot, "get_guild", lambda gid: guild if gid == GUILD_ID else None)
    monkeypatch.setattr(botmod.discord, "FFmpegOpusAudio", lambda path, **kw: ("src", path, kw))

    dl = FakeDownloader(str(tmp_path))
    monkeypatch.setattr(botmod, "resolve_and_download", dl)
    monkeypatch.setattr(botmod, "get_title", lambda url: f"Title {url[-1]}")

    def make_interaction(in_voice=True):
        it = MagicMock()
        it.guild = guild
        it.channel = text_channel
        it.user.voice = MagicMock(channel=voice_channel) if in_voice else None
        it.response.send_message = AsyncMock()
        it.response.defer = AsyncMock()
        it.delete_original_response = AsyncMock()
        it.followup.send = AsyncMock()
        return it

    ns = MagicMock()
    ns.guild = guild
    ns.voice_channel = voice_channel
    ns.text_channel = text_channel
    ns.dl = dl
    ns.interaction = make_interaction
    yield ns

    for gate in dl.gates.values():
        gate.set()
    await settle()


def vc(env) -> FakeVoiceClient:
    return env.guild.voice_client


async def test_invite_without_voice(env):
    from urllib.parse import parse_qs, urlsplit

    it = env.interaction(in_voice=False)
    it.application_id = 123456789
    it.data = {"name": "invite"}
    assert await botmod.bot.tree.interaction_check(it)
    await botmod.bot.tree.get_command("invite").callback(it)
    reply = it.response.send_message.await_args.kwargs
    assert "MAXVOL" in reply["embed"].title
    assert not reply.get("ephemeral")
    button, = reply["view"].children
    assert button.label == "Добавить на свой сервер"
    url = urlsplit(button.url)
    assert (url.scheme, url.hostname, url.path) == ("https", "discord.com", "/oauth2/authorize")
    params = parse_qs(url.query)
    assert params["client_id"] == [str(it.application_id)]
    assert set(params["scope"][0].split()) == {"bot", "applications.commands"}
    assert int(params["permissions"][0]) == discord.Permissions(
        view_channel=True, send_messages=True, embed_links=True, connect=True, speak=True
    ).value
    assert vc(env) is None


URL1 = "https://youtu.be/1"


async def test_play_by_name(env, monkeypatch):
    def lookup(query):
        assert query == "Кино"
        return [botmod.Track(url, "Song", url) for url in (URL1, URL2)]

    monkeypatch.setattr(botmod, "search_youtube", lookup)
    await botmod.play.callback(env.interaction(), " Кино ")
    assert env.dl.started == [URL1]


async def test_search_select_once(env, monkeypatch):
    tracks = [botmod.Track(f"https://youtu.be/{n}", f"Song {n}", f"https://youtu.be/{n}", 125)
              for n in range(1, 6)]
    monkeypatch.setattr(botmod, "search_youtube", lambda query: tracks)
    it = env.interaction()
    it.user.id = 1234567
    await botmod.search.callback(it, "Song")
    reply = it.followup.send.await_args
    assert reply.kwargs["ephemeral"] and "02:05" in reply.args[0]
    buttons = reply.kwargs["view"].children
    assert len(buttons) == 5 and vc(env) is None and not env.dl.started
    click = env.interaction()
    click.user.id = it.user.id
    await buttons[3].callback(click)
    await buttons[0].callback(click)
    assert env.dl.started == [tracks[3].url]
    click.response.send_message.assert_awaited_once()


async def test_no_search_matches(env, monkeypatch):
    monkeypatch.setattr(botmod, "search_youtube", lambda query: [])
    for command in (botmod.play, botmod.search):
        it = env.interaction()
        await command.callback(it, "Кино")
        assert "Ничего" in it.followup.send.await_args.args[0]
    assert vc(env) is None

URL2 = "https://youtu.be/2"
URL3 = "https://youtu.be/3"


# ---------- Баг 1: /pause и /resume должны отвечать ----------

async def test_pause_and_resume_reply(env):
    await botmod.play.callback(env.interaction(), URL1)
    assert vc(env).is_playing()

    it = env.interaction()
    await botmod.pause.callback(it)
    it.response.send_message.assert_not_awaited()
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    it.delete_original_response.assert_awaited_once()
    assert vc(env).is_paused()

    it = env.interaction()
    await botmod.resume.callback(it)
    it.response.send_message.assert_not_awaited()
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    it.delete_original_response.assert_awaited_once()
    assert vc(env).is_playing()


async def test_pause_when_nothing_plays(env):
    it = env.interaction()
    await botmod.pause.callback(it)
    it.response.send_message.assert_awaited_once()
    assert it.response.send_message.await_args.kwargs.get("ephemeral") is True


# ---------- Баг 2: два /play подряд, пока первый трек качается ----------

async def test_second_play_while_first_is_loading_goes_to_queue(env):
    gate = env.dl.hold(URL1)
    first = asyncio.create_task(botmod.play.callback(env.interaction(), URL1))
    await wait_for(lambda: URL1 in env.dl.started)
    assert GUILD_ID in botmod.loading

    await botmod.play.callback(env.interaction(), URL2)
    assert [t.query for t in botmod.queues[GUILD_ID]] == [URL2]

    gate.set()
    await first  # раньше здесь было "Already playing audio"
    assert len(vc(env).played) == 1
    assert GUILD_ID not in botmod.loading

    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert vc(env).played[1][1] in env.dl.files


# ---------- Баг 3: /leave должен чистить очередь ----------

async def test_leave_clears_queue_and_does_not_crash(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await botmod.play.callback(env.interaction(), URL3)
    await settle()

    it = env.interaction()
    await botmod.leave.callback(it)  # disconnect вызывает after → play_next
    await settle()

    it.response.send_message.assert_awaited_once()
    assert env.guild.voice_client is None
    assert not botmod.queues.get(GUILD_ID)
    assert GUILD_ID not in botmod.prefetch_cache
    # все скачанные файлы удалены
    await wait_for(lambda: not any(os.path.exists(p) for p in env.dl.files))


async def test_bot_kicked_from_channel_resets_state(env, monkeypatch):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    me = MagicMock(id=999)
    monkeypatch.setattr(type(botmod.bot), "user", property(lambda self: me))
    member = MagicMock(id=999, guild=env.guild)
    after = MagicMock(channel=None)
    await botmod.on_voice_state_update(member, MagicMock(), after)
    assert not botmod.queues.get(GUILD_ID)


async def test_play_prepared_without_voice_client_cleans_file(env, tmp_path):
    path = tmp_path / "x.webm"
    path.write_text("x")
    await botmod.play_prepared(GUILD_ID, botmod.Track(URL1, "t"), {"title": "t"}, str(path))
    await settle()
    assert not path.exists()


# ---------- /stop во время загрузки ----------

async def test_stop_while_loading_discards_download(env):
    gate = env.dl.hold(URL1)
    first = asyncio.create_task(botmod.play.callback(env.interaction(), URL1))
    await wait_for(lambda: URL1 in env.dl.started)

    await botmod.stop.callback(env.interaction())
    gate.set()
    await first
    await settle()

    assert vc(env).played == []
    assert not any(os.path.exists(p) for p in env.dl.files)


# ---------- Очередь и предзагрузка ----------

async def test_queue_plays_in_order_using_prefetch(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await wait_for(lambda: GUILD_ID in botmod.prefetch_cache)
    assert env.dl.started == [URL1, URL2]

    first_file = vc(env).played[0][1]
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    await settle()

    assert env.dl.started == [URL1, URL2]  # второй трек не качали повторно
    assert not os.path.exists(first_file)  # доигравший файл удалён


async def test_skip_moves_to_next(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    it = env.interaction()
    await botmod.next_track.callback(it)
    await wait_for(lambda: len(vc(env).played) == 2)
    it.response.send_message.assert_not_awaited()
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    it.delete_original_response.assert_awaited_once()


async def test_failed_download_reports_short_error_and_plays_next(env):
    env.dl.fail.add(URL1)
    gate = env.dl.hold(URL1)
    first = asyncio.create_task(botmod.play.callback(env.interaction(), URL1))
    await wait_for(lambda: URL1 in env.dl.started)
    await botmod.play.callback(env.interaction(), URL2)
    gate.set()
    await first
    await wait_for(lambda: len(vc(env).played) == 1)

    texts = [c.args[0] for c in env.text_channel.send.await_args_list]
    err = [t for t in texts if t.startswith("Не удалось")]
    assert err and "C:\\Users" not in err[0]


async def test_stale_prefetch_is_deleted(env):
    await botmod.play.callback(env.interaction(), URL1)
    gate = env.dl.hold(URL2)
    await botmod.play.callback(env.interaction(), URL2)
    await wait_for(lambda: URL2 in env.dl.started)

    await botmod.stop.callback(env.interaction())
    gate.set()
    await settle()
    assert GUILD_ID not in botmod.prefetch_cache
    assert not any(os.path.exists(p) for p in env.dl.files)


# ---------- Проверки ввода и безопасность ----------

async def test_play_rejects_unsupported_url(env):
    it = env.interaction()
    await botmod.play.callback(it, "http://192.168.1.1/")
    it.response.defer.assert_not_awaited()
    assert it.response.send_message.await_args.kwargs.get("ephemeral") is True
    assert env.dl.started == []


async def test_play_requires_voice(env):
    it = env.interaction(in_voice=False)
    await botmod.play.callback(it, URL1)
    assert it.response.send_message.await_args.kwargs.get("ephemeral") is True


async def test_queue_limit(env, monkeypatch):
    monkeypatch.setattr(botmod, "MAX_QUEUE_LEN", 2)
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await botmod.play.callback(env.interaction(), URL3)
    it = env.interaction()
    await botmod.play.callback(it, "https://youtu.be/4")
    assert len(botmod.queues[GUILD_ID]) == 2
    assert "заполнена" in it.followup.send.await_args.args[0]


def test_allowed_mentions_disabled():
    am = botmod.bot.allowed_mentions
    assert am.everyone is False and am.roles is False and am.users is False


def test_format_queue_escapes_and_truncates():
    queue = [botmod.Track(f"https://youtu.be/{i}", "**bold** @everyone", f"https://youtu.be/{i}") for i in range(50)]
    text = botmod.format_queue(queue)
    assert "\\*\\*bold\\*\\*" in text
    assert "и ещё 30" in text
    assert len(text) <= 2000


def test_user_error_hides_internals():
    msg = botmod.user_error(yt_dlp.utils.DownloadError("C:\\Users\\Ч\\secret"))
    assert "C:\\" not in msg
    assert "консоли" in botmod.user_error(KeyError("x"))


def test_ffmpeg_path_from_env():
    assert botmod.FFMPEG_PATH == os.environ["FFMPEG_PATH"]


def test_main_requires_token(monkeypatch):
    monkeypatch.setattr(botmod, "TOKEN", None)
    with pytest.raises(SystemExit):
        botmod.main()


# ---------- 404 Unknown interaction (10062) ----------

def _unknown_interaction():
    resp = MagicMock(status=404, reason="Not Found")
    return discord.NotFound(resp, {"code": 10062, "message": "Unknown interaction"})


async def test_join_survives_unknown_interaction(env, capsys):
    it = env.interaction()
    it.created_at = discord.utils.utcnow()
    it.response.defer = AsyncMock(side_effect=_unknown_interaction())
    await botmod.join.callback(it)  # раньше здесь вылетало исключение
    env.voice_channel.connect.assert_not_awaited()
    assert "diag.py" in capsys.readouterr().out


async def test_play_survives_unknown_interaction(env):
    it = env.interaction()
    it.created_at = discord.utils.utcnow()
    it.response.defer = AsyncMock(side_effect=_unknown_interaction())
    await botmod.play.callback(it, URL1)
    assert env.dl.started == []


async def test_join_connects(env):
    it = env.interaction()
    await botmod.join.callback(it)
    env.voice_channel.connect.assert_awaited_once()
    it.followup.send.assert_awaited_once()


async def test_tree_error_handler_replies(env):
    it = env.interaction()
    it.response.is_done = MagicMock(return_value=False)
    err = discord.app_commands.CommandInvokeError(MagicMock(), ValueError("boom"))
    await botmod.on_app_command_error(it, err)
    assert it.response.send_message.await_args.kwargs.get("ephemeral") is True


async def test_tree_error_handler_ignores_expired_interaction(env):
    it = env.interaction()
    err = discord.app_commands.CommandInvokeError(MagicMock(), _unknown_interaction())
    await botmod.on_app_command_error(it, err)
    it.response.send_message.assert_not_awaited()
    it.followup.send.assert_not_awaited()


def test_second_instance_is_blocked():
    import socket as _s
    probe = _s.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    first = botmod.acquire_instance_lock(port)
    try:
        with pytest.raises(SystemExit):
            botmod.acquire_instance_lock(port)
    finally:
        first.close()
    botmod.acquire_instance_lock(port).close()  # после закрытия первой копии снова можно


async def test_event_loop_watchdog_reports_blocking(capsys):
    import time
    task = asyncio.create_task(botmod.watch_event_loop(interval=0.05, threshold=0.2))
    await asyncio.sleep(0.06)
    time.sleep(0.4)  # имитируем синхронный код, блокирующий бота
    await asyncio.sleep(0.15)
    task.cancel()
    assert "заблокирован" in capsys.readouterr().out


async def test_keep_http_warm_pings_and_survives_errors(monkeypatch):
    calls = []

    async def fake_request(route):
        calls.append(route.path)
        if len(calls) == 1:
            raise OSError("vpn down")
        return {}

    monkeypatch.setattr(botmod.bot.http, "request", fake_request)
    task = asyncio.create_task(botmod.keep_http_warm(interval=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    assert len(calls) >= 2 and calls[0] == "/gateway"


async def test_login_uses_ipv4_keepalive_connector(monkeypatch):
    async def fake_super_login(self, token):
        return None

    monkeypatch.setattr(botmod.commands.Bot, "login", fake_super_login)
    await botmod.bot.login("x")
    conn = botmod.bot.http.connector
    try:
        assert conn._family == botmod.socket.AF_INET
        assert conn._keepalive_timeout == botmod.HTTP_KEEPALIVE_SEC
    finally:
        await conn.close()


# ---------- Плейлисты ----------

PLAYLIST = "https://www.youtube.com/playlist?list=PL123"


def _fake_resolve(n, title="Мой плейлист"):
    def resolve(url):
        return title, [botmod.Track(f"https://youtu.be/{i}", f"Song {i}", f"https://youtu.be/{i}") for i in range(n)]
    return resolve


async def test_playlist_starts_first_and_queues_rest(env, monkeypatch):
    monkeypatch.setattr(botmod, "resolve_tracks", _fake_resolve(4))
    it = env.interaction()
    await botmod.play.callback(it, PLAYLIST)
    it.followup.send.assert_not_awaited()
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    it.delete_original_response.assert_awaited_once()
    assert len(vc(env).played) == 1
    assert [t.title for t in botmod.queues[GUILD_ID]] == ["Song 1", "Song 2", "Song 3"]


async def test_playlist_while_playing_goes_to_queue(env, monkeypatch):
    await botmod.play.callback(env.interaction(), URL1)
    monkeypatch.setattr(botmod, "resolve_tracks", _fake_resolve(3))
    await botmod.play.callback(env.interaction(), PLAYLIST)
    assert len(botmod.queues[GUILD_ID]) == 3
    assert len(vc(env).played) == 1


async def test_playlist_respects_queue_limit(env, monkeypatch):
    monkeypatch.setattr(botmod, "MAX_QUEUE_LEN", 5)
    monkeypatch.setattr(botmod, "resolve_tracks", _fake_resolve(10))
    it = env.interaction()
    await botmod.play.callback(it, PLAYLIST)
    assert len(botmod.queues[GUILD_ID]) == 5
    assert "не влезли" in it.followup.send.await_args.args[0]


async def test_playlist_resolve_error_is_reported(env, monkeypatch):
    def boom(url):
        raise botmod.spotify.SpotifyError("Spotify не ответил")
    monkeypatch.setattr(botmod, "resolve_tracks", boom)
    it = env.interaction()
    await botmod.play.callback(it, "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
    assert "Spotify не ответил" in it.followup.send.await_args.args[0]
    assert vc(env).played == []


async def test_single_youtube_link_is_not_resolved_first(env, monkeypatch):
    called = []
    monkeypatch.setattr(botmod, "resolve_tracks", lambda url: called.append(url))
    await botmod.play.callback(env.interaction(), URL1)
    assert called == []
    assert len(vc(env).played) == 1


# ---------- /loop ----------

def _choice(value):
    return discord.app_commands.Choice(name=value, value=value)


async def test_loop_track_replays_same_file_without_download(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await wait_for(lambda: GUILD_ID in botmod.prefetch_cache)
    await botmod.loop_cmd.callback(env.interaction(), _choice("track"))

    first_file = vc(env).played[0][1]
    for n in range(2, 5):
        vc(env).finish()
        await wait_for(lambda: len(vc(env).played) == n)
        assert vc(env).played[-1][1] == first_file
    assert os.path.exists(first_file)
    assert env.dl.started == [URL1, URL2]  # повтор не качает трек заново
    assert [t.query for t in botmod.queues[GUILD_ID]] == [URL2]


async def test_skip_with_loop_track_goes_to_next(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await botmod.loop_cmd.callback(env.interaction(), _choice("track"))
    first_file = vc(env).played[0][1]
    await botmod.next_track.callback(env.interaction())
    await wait_for(lambda: len(vc(env).played) == 2)
    assert vc(env).played[1][1] != first_file
    await settle()
    assert not os.path.exists(first_file)


async def test_loop_queue_cycles(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.play.callback(env.interaction(), URL2)
    await botmod.loop_cmd.callback(env.interaction(), _choice("queue"))
    vc(env).finish()  # 1 -> 2, 1 уходит в конец очереди
    await wait_for(lambda: len(vc(env).played) == 2)
    assert [t.query for t in botmod.queues[GUILD_ID]] == [URL1]
    vc(env).finish()  # 2 -> 1
    await wait_for(lambda: len(vc(env).played) == 3)
    assert [t.query for t in botmod.queues[GUILD_ID]] == [URL2]
    assert botmod.current[GUILD_ID].query == URL1


async def test_loop_queue_single_track_reuses_file(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.loop_cmd.callback(env.interaction(), _choice("queue"))
    f = vc(env).played[0][1]
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert vc(env).played[1][1] == f
    assert env.dl.started == [URL1]


async def test_stop_resets_loop(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.loop_cmd.callback(env.interaction(), _choice("track"))
    await botmod.stop.callback(env.interaction())
    await settle()
    assert len(vc(env).played) == 1
    assert GUILD_ID not in botmod.loop_mode
    assert not any(os.path.exists(p) for p in env.dl.files)


async def test_loop_does_not_repeat_failed_playback(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.loop_cmd.callback(env.interaction(), _choice("track"))
    v = vc(env)
    after, v.after, v.playing = v.after, None, False
    after(RuntimeError("ffmpeg died"))
    await settle()
    assert len(v.played) == 1


def test_format_queue_shows_loop_mode():
    q = [botmod.Track(URL1, "a", URL1)]
    assert "повтор очереди" in botmod.format_queue(q, "queue")


# ---------- Несколько серверов Discord одновременно ----------

async def test_guilds_are_independent(env, monkeypatch):
    other = MagicMock()
    other.id = 222
    other.voice_client = None
    other_voice = MagicMock()

    async def connect(**kwargs):
        other.voice_client = FakeVoiceClient(other, other_voice)
        return other.voice_client

    other_voice.connect = AsyncMock(side_effect=connect)
    guilds = {GUILD_ID: env.guild, 222: other}
    monkeypatch.setattr(botmod.bot, "get_guild", lambda gid: guilds.get(gid))

    def interaction_for(g, ch):
        it = env.interaction()
        it.guild = g
        it.user.voice = MagicMock(channel=ch)
        return it

    await botmod.play.callback(interaction_for(env.guild, env.voice_channel), URL1)
    await botmod.play.callback(interaction_for(env.guild, env.voice_channel), URL2)
    await botmod.play.callback(interaction_for(other, other_voice), URL3)
    await botmod.play.callback(interaction_for(other, other_voice), "https://youtu.be/4")
    await botmod.loop_cmd.callback(interaction_for(other, other_voice), _choice("track"))

    assert len(env.guild.voice_client.played) == 1 and len(other.voice_client.played) == 1
    assert [t.query for t in botmod.queues[GUILD_ID]] == [URL2]
    assert [t.query for t in botmod.queues[222]] == ["https://youtu.be/4"]

    # /stop на первом сервере не трогает второй
    await botmod.stop.callback(interaction_for(env.guild, env.voice_channel))
    await settle()
    assert not botmod.queues.get(GUILD_ID)
    assert [t.query for t in botmod.queues[222]] == ["https://youtu.be/4"]
    assert botmod.loop_mode.get(222) == "track"
    assert other.voice_client.is_playing()

    # повтор трека на втором сервере работает как раньше
    other.voice_client.finish()
    await wait_for(lambda: len(other.voice_client.played) == 2)
    assert other.voice_client.played[0][1] == other.voice_client.played[1][1]


async def test_playlist_titles_are_filled_in_background(env, monkeypatch):
    def resolve(url):
        return "Related tracks: Мюли", [
            botmod.Track(f"https://api-v2.soundcloud.com/tracks/{i}", f"Трек {i + 1} (название загружается…)",
                         f"https://api-v2.soundcloud.com/tracks/{i}", needs_meta=True)
            for i in range(5)
        ]

    def fake_meta(track):
        track.title = "Песня " + track.query[-1]
        track.url = "https://soundcloud.com/x/" + track.query[-1]
        track.needs_meta = False

    monkeypatch.setattr(botmod, "resolve_tracks", resolve)
    monkeypatch.setattr(botmod, "fetch_meta", fake_meta)
    await botmod.play.callback(env.interaction(), "https://soundcloud.com/artist/sets/x")
    await wait_for(lambda: all(not t.needs_meta for t in botmod.queues[GUILD_ID]))
    text = botmod.format_queue(botmod.queues[GUILD_ID])
    assert "Песня 1" in text and "загружается" not in text


# ---------- Автовыход через 10 минут ----------

def _members(*bots):
    return [MagicMock(bot=b) for b in bots]


async def _inactive_setup(env, people=True):
    await botmod.join.callback(env.interaction())
    env.voice_channel.members = _members(True, False) if people else _members(True)
    return vc(env)


def _texts(env):
    return [c.args[0] for c in env.text_channel.send.await_args_list]


async def test_silent_bot_warns_then_leaves(env):
    await _inactive_setup(env, people=True)
    T = botmod.AUTO_LEAVE_SEC
    await botmod.check_inactivity(env.guild, 0)
    await botmod.check_inactivity(env.guild, T - 120)
    assert _texts(env) == []
    await botmod.check_inactivity(env.guild, T - 50)
    await botmod.check_inactivity(env.guild, T - 30)  # второй раз не предупреждает
    assert len(_texts(env)) == 1 and "/play" in _texts(env)[0]
    await botmod.check_inactivity(env.guild, T)
    assert env.guild.voice_client is None
    assert "ничего не играло" in _texts(env)[-1]


async def test_alone_bot_leaves_even_while_playing(env):
    await botmod.play.callback(env.interaction(), URL1)
    await botmod.loop_cmd.callback(env.interaction(), _choice("track"))
    env.voice_channel.members = _members(True)
    T = botmod.AUTO_LEAVE_SEC
    await botmod.check_inactivity(env.guild, 0)
    await botmod.check_inactivity(env.guild, T - 30)
    assert "никого нет" in _texts(env)[-1]
    await botmod.check_inactivity(env.guild, T + 1)
    await settle()
    assert env.guild.voice_client is None
    assert "никого не было" in _texts(env)[-1]
    assert GUILD_ID not in botmod.loop_mode
    assert not any(os.path.exists(p) for p in env.dl.files)


async def test_activity_resets_timer(env):
    await _inactive_setup(env, people=True)
    T = botmod.AUTO_LEAVE_SEC
    await botmod.check_inactivity(env.guild, 0)
    await botmod.check_inactivity(env.guild, T - 30)  # предупредил
    await botmod.play.callback(env.interaction(), URL1)  # включили музыку
    await botmod.check_inactivity(env.guild, T + 10)
    assert GUILD_ID not in botmod.inactive_since and GUILD_ID not in botmod.inactivity_warned
    vc(env).finish()  # трек кончился, снова тишина — отсчёт с нуля
    await botmod.check_inactivity(env.guild, T + 20)
    await botmod.check_inactivity(env.guild, T + 20 + T - 1)
    assert env.guild.voice_client is not None


async def test_paused_counts_as_silent(env):
    await botmod.play.callback(env.interaction(), URL1)
    env.voice_channel.members = _members(True, False)
    vc(env).pause()
    assert botmod.inactivity_reason(GUILD_ID, vc(env)) == "silent"
    vc(env).resume()
    assert botmod.inactivity_reason(GUILD_ID, vc(env)) is None


async def test_loading_is_not_silence(env):
    await _inactive_setup(env, people=True)
    botmod.loading.add(GUILD_ID)
    assert botmod.inactivity_reason(GUILD_ID, vc(env)) is None


async def test_watcher_checks_all_voice_clients(env, monkeypatch):
    seen = []

    async def fake_check(guild, now):
        seen.append(guild.id)

    monkeypatch.setattr(botmod, "check_inactivity", fake_check)
    monkeypatch.setattr(type(botmod.bot), "voice_clients", property(lambda self: [MagicMock(guild=MagicMock(id=1)), MagicMock(guild=MagicMock(id=2))]))
    task = asyncio.create_task(botmod.inactivity_watcher(interval=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    assert {1, 2} <= set(seen)

@pytest.fixture
def support_settings(monkeypatch):
    for key in ("URL", "URL_50", "URL_100", "URL_200", "GOAL", "MONTH", "RAISED"):
        monkeypatch.delenv("SUPPORT_" + key, raising=False)
    return monkeypatch


async def test_every_join_includes_support_card(env, support_settings):
    for _ in range(2):
        it = env.interaction()
        it.application_id = 123456789
        await botmod.join.callback(it)
        it.followup.send.assert_awaited_once()
        opts = it.followup.send.await_args.kwargs
        assert "399" in opts["embed"].fields[0].value
        assert "%" not in opts["embed"].fields[0].value
        button, = opts["view"].children
        assert "discord.com/oauth2/authorize" in button.url
    env.voice_channel.connect.assert_awaited_once()


async def test_support_card_month_and_buttons(support_settings):
    for key in ("", "_50", "_100", "_200"):
        support_settings.setenv("SUPPORT_URL"+key, "https://example.org/pay"+key)
    support_settings.setenv("SUPPORT_MONTH", botmod.now().strftime("%Y-%m"))
    support_settings.setenv("SUPPORT_RAISED", "240")
    card, view = botmod.support_card(123456789)
    assert "60%" in card.fields[0].value
    assert len(view.children) == 4
    support_settings.setenv("SUPPORT_MONTH", "2000-01")
    assert "240" not in botmod.support_card(123456789)[0].fields[0].value


async def test_play_auto_connect_no_support_card(env):
    it = env.interaction()
    await botmod.play.callback(it, URL1)
    it.followup.send.assert_not_awaited()
    it.delete_original_response.assert_awaited_once()
