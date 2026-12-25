"""Offline load and boundary checks. Run with pytest -s for timings."""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot
import recovery
from monitor import Monitor
from test_bot import FakeVoiceClient, URL1, env, wait_for


@pytest.mark.parametrize("count", [3, 6, 10, 15])
async def test_parallel_playlists(env, monkeypatch, count):
    monitor = Monitor()
    monkeypatch.setattr(bot, "monitor", monitor)
    guilds = {}
    calls = []
    for gid in range(1, count + 1):
        it = env.interaction()
        guild = guilds[gid] = SimpleNamespace(id=gid)
        guild.voice_client = FakeVoiceClient(guild, it.user.voice.channel)
        it.guild = guild
        calls.append(it)
    monkeypatch.setattr(bot.bot, "get_guild", guilds.get)

    async def playlist(url):
        return "list", [bot.Track(url, str(i), url) for i in range(100)]

    monkeypatch.setattr(bot, "tracks_for_url", playlist)
    gate = env.dl.hold(URL1)
    start = time.perf_counter()
    tasks = [asyncio.create_task(bot.play.callback(it, URL1)) for it in calls]
    try:
        await wait_for(lambda: monitor.active + monitor.limits.waiting == count)
        assert monitor.active == min(count, 4)
        print(f"guilds={count} active={monitor.active} waiting={monitor.limits.waiting}")
    finally:
        gate.set()
        await asyncio.gather(*tasks)
    await asyncio.gather(*(bot.play.callback(it, URL1) for it in calls))
    assert all(len(bot.queues[g]) == 100 for g in guilds)
    heads = {g: bot.queues[g][0] for g in guilds}
    assert len(set(heads.values())) == count
    for guild in guilds.values():
        guild.voice_client.finish()
    await wait_for(lambda: all(bot.current.get(g) is heads[g] for g in guilds))
    assert all(len(bot.queues[g]) == 99 for g in guilds)
    print(f"through first transition: {time.perf_counter()-start:.3f}s")
    await asyncio.gather(*(bot.stop.callback(it) for it in calls))
    await wait_for(lambda: not monitor.active and not monitor.limits.waiting
                   and not any(Path(p).exists() for p in env.dl.files))
    assert not bot.current and not bot.queues and not bot.loading
    assert not monitor.errors


async def test_snapshot_boundaries(tmp_path, monkeypatch):
    clock = SimpleNamespace(time=lambda: 100000)
    monkeypatch.setattr(recovery, "time", clock)
    state = recovery.Recovery(tmp_path / "queues.json")
    await state.save([(n, 123, "off", [bot.Track(URL1, "song") for _ in range(n)],
                       False, None) for n in (0, 1, 100, 101, 102)])
    for age in (86399, 86400, 86401):
        clock.time = lambda: 100000 + age
        restored = recovery.Recovery(state.path)
        restored.load()
        assert set(restored.pending) == ({1, 100, 101} if age < 86400 else set())
