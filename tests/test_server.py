import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

import bot
import launcher
from monitor import Monitor
from recovery import Recovery
from resources import Limits, Resources, prune_files
from test_bot import env, GUILD_ID, URL1, URL2, wait_for
from usage_stats import Usage


async def test_restore_when_human_present_and_expire(env, monkeypatch, tmp_path):
    path = tmp_path / "queues.json"
    store = Recovery(path)
    tracks = [bot.Track(URL1, "one"), bot.Track(URL2, "two")]
    await store.save([(GUILD_ID, 1111, "queue", tracks, True, None)])
    restored = Recovery(path)
    restored.load()
    entry = restored.pending[GUILD_ID]
    monkeypatch.setattr(bot, "recovery", restored)
    monkeypatch.setattr(bot.bot, "get_guild", lambda gid: env.guild)
    monkeypatch.setattr(bot.bot, "is_ready", lambda: True)
    env.guild.get_channel.return_value = env.voice_channel
    env.voice_channel.send = AsyncMock()
    env.voice_channel.members = [SimpleNamespace(bot=True)]
    await bot.restore_session(GUILD_ID, entry)
    assert not env.voice_channel.connect.called and GUILD_ID in restored.pending
    env.voice_channel.members.append(SimpleNamespace(bot=False))
    await bot.restore_session(GUILD_ID, entry)
    env.guild.get_channel.assert_called_with(1111)
    assert env.guild.voice_client.is_paused()
    env.voice_channel.send.assert_not_awaited()
    assert bot.current[GUILD_ID].query == URL1
    assert bot.queues[GUILD_ID][0].query == URL2
    assert bot.loop_mode[GUILD_ID] == "queue"
    assert not restored.pending
    old = json.loads(path.read_text())
    old[str(GUILD_ID)]["time"] -= 86401
    path.write_text(json.dumps(old))
    expired = Recovery(path)
    expired.load()
    assert not expired.pending


async def test_command_limits(env, monkeypatch):
    monkeypatch.setattr(bot.monitor, "limits", Limits())
    it = env.interaction()
    it.data = {"name":"play","options":[{"name":"url","value":URL1}]}
    it.user.id = 42
    assert await bot.bot.tree.interaction_check(it)
    assert not await bot.bot.tree.interaction_check(it)
    it.user.id = 43
    assert await bot.bot.tree.interaction_check(it)


async def test_100_downloads(monkeypatch):
    m = Monitor()
    gate = asyncio.Event()
    active = high = background = max_bg = 0

    async def work(fn, bg, service=None):
        nonlocal active, high, background, max_bg
        active += 1
        background += bg
        high = max(high, active)
        max_bg = max(max_bg, background)
        await gate.wait()
        await asyncio.sleep(.001)
        active -= 1
        background -= bg

    monkeypatch.setattr(m, "_download", work)
    tasks = [asyncio.create_task(m.download(None, i < 50, background=i < 50)) for i in range(100)]
    await wait_for(lambda: high == 4)
    assert m.limits.waiting == 96
    gate.set()
    await asyncio.gather(*tasks)
    assert high == 4 and max_bg == 2 and m.limits.waiting == 0


def test_prune_and_metrics(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "downloads"
    root.mkdir()
    files = [root / (char*32 + "_audio.webm") for char in "abc"]
    for path in files:
        path.touch()
    for path in files[:2]:
        os.utime(path, (1, 1))
    prune_files({files[0].name})
    assert files[0].exists() and not files[1].exists() and files[2].exists()
    info = Resources().read()
    assert info["disk_free"] >= 0 and 0 <= info["ram"] <= 100


def test_daily_copies(tmp_path):
    u = Usage(tmp_path / "usage.json")
    u.write('{"test":1}')
    u.write('{"test":2}')
    copies = list((tmp_path / "backups").glob("*.json"))
    assert len(copies) == 1 and json.loads(copies[0].read_text()) == {"test":1}


async def test_vps_mode(monkeypatch):
    compose = AsyncMock()
    monkeypatch.setattr(launcher.Supervisor, "compose", compose)
    monkeypatch.setenv("MONITOR_PORT", "8765")
    headers = {"Host": "127.0.0.1:8766", "Origin": launcher.ADDRESS, "X-Maxvol": "local"}
    async with TestClient(TestServer(launcher.create_app(server=True))) as client:
        for action in ["start","restart","stop","update"]:
            response = await client.post("/api/"+action, headers=headers)
            assert response.status == 200
            compose.assert_awaited_with(action)


async def test_shutdown_keeps_latest_queue(tmp_path):
    recovery = Recovery(tmp_path / "queues.json")
    tracks = [bot.Track(URL1, "one")]
    def active():
        return [(GUILD_ID, 1111, "off", list(tracks), False, 2222)]
    worker = asyncio.create_task(recovery.run(active, AsyncMock(), bot.monitor.event))
    await wait_for(lambda: recovery.previous is not None)
    tracks.append(bot.Track(URL2, "two"))
    recovery.stopping.set()
    await worker
    restored = Recovery(recovery.path)
    restored.load()
    assert len(restored.pending[GUILD_ID]["tracks"]) == 2
    await recovery.save([])
    assert json.loads(recovery.path.read_text()) == {}

async def test_recovery_announces_in_original_thread(env, tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    import discord
    chat = MagicMock(spec=discord.Thread)
    chat.id = 2222
    chat.send = AsyncMock()
    env.voice_channel.id = 1111
    env.voice_channel.send = AsyncMock()
    env.voice_channel.members = [SimpleNamespace(bot=False)]
    env.guild.get_channel.return_value = env.voice_channel
    env.guild.get_channel_or_thread.return_value = chat
    monkeypatch.setattr(bot.bot, "is_ready", lambda: True)
    await env.voice_channel.connect()
    monkeypatch.setattr(type(bot.bot), "voice_clients", property(lambda self: [env.guild.voice_client]))
    bot.last_channel[GUILD_ID] = chat
    bot.current[GUILD_ID] = bot.Track(URL1, "one")
    path = tmp_path / "queues.json"
    await Recovery(path).save(bot.active_sessions())
    bot.current.clear()
    bot.last_channel.clear()
    env.guild.voice_client = None
    store = Recovery(path)
    store.load()
    monkeypatch.setattr(bot, "recovery", store)
    await bot.restore_session(GUILD_ID, store.pending[GUILD_ID])
    env.guild.get_channel_or_thread.assert_called_once_with(2222)
    chat.send.assert_awaited_once()
    env.voice_channel.send.assert_not_awaited()


async def test_next_uses_invoking_chat(env):
    await bot.play.callback(env.interaction(), URL1)
    await bot.play.callback(env.interaction(), URL2)
    it = env.interaction()
    it.channel = SimpleNamespace(send=AsyncMock())
    await bot.next_track.callback(it)
    await wait_for(lambda: it.channel.send.await_count == 1)
    assert env.text_channel.send.await_count == 1
