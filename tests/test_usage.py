import json
from datetime import timedelta
from types import SimpleNamespace

import discord
from aiohttp.test_utils import TestClient, TestServer

import bot
from monitor import Monitor
from test_bot import env, PLAYLIST, _fake_resolve, wait_for, GUILD_ID
from usage_stats import Usage, now, source


def test_source_and_retention(tmp_path):
    assert source("https://music.youtube.com/watch?v=secret") == "youtube"
    assert source("https://m.soundcloud.com/private") == "soundcloud"
    assert source("https://open.spotify.com/track/private") == "spotify"
    u = Usage(tmp_path / "usage.json")
    today = now().date()
    u.write(json.dumps({(today-timedelta(days=i)).isoformat():
                        {"play": 3, "personal": 123} for i in [0, 89, 90]}))
    u.load()
    assert len(u.days) == 2
    assert all(v == {"play": 3} for v in u.days.values())


async def test_playlist_counts_once(env, monkeypatch):
    usage = Usage()
    monkeypatch.setattr(bot.monitor, "usage", usage)
    monkeypatch.setattr(bot, "resolve_tracks", _fake_resolve(5))
    monkeypatch.setattr(bot, "MAX_QUEUE_LEN", 2)
    await bot.on_interaction(SimpleNamespace(type=discord.InteractionType.application_command,
                                             data={"name":"play","id":123456789}))
    await bot.play.callback(env.interaction(), PLAYLIST)
    await wait_for(lambda: GUILD_ID in bot.prefetch_cache)
    data = usage.days[now().date().isoformat()]
    assert data["play"] == data["youtube"] == data["lists"] == 1
    assert data["youtube_tracks"] == 3 and data["dropped"] == 2
    assert data["youtube_ok"] == 2
    assert sum(v for k, v in data.items() if k.startswith("hour")) == 1
    assert "123456789" not in json.dumps(usage.days)


async def test_usage_api_and_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MONITOR_PORT", "0")
    m = Monitor()
    await m.start(dict)
    try:
        m.usage.request("spotify")
        m.usage.add("private")
        await m.download(lambda t: True, bot.Track("ytsearch5:private", "private"))
        async with TestClient(TestServer(m.app(dict))) as client:
            response = await client.get("/api/usage")
            report = await response.json()
            assert report["days"][report["today"]]["spotify_ok"] == 1
    finally:
        await m.close()
    saved = Usage()
    saved.load()
    assert saved.days == report["days"]
    assert "private" not in saved.path.read_text()


async def test_next_command_keeps_transition_count_separate(monkeypatch):
    usage = Usage()
    monkeypatch.setattr(bot.monitor, "usage", usage)
    assert bot.bot.tree.get_command("next") is bot.next_track
    assert bot.bot.tree.get_command("skip") is None
    await bot.on_interaction(SimpleNamespace(type=discord.InteractionType.application_command,
                                             data={"name": "next"}))
    day = usage.days[now().date().isoformat()]
    assert day == {"skip": 1}
