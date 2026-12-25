"""Regression cases for concurrency and playback failures."""
import asyncio
import os
import threading
from unittest.mock import Mock

import bot
from test_bot import GUILD_ID, URL1, URL2, URL3, env, settle, vc, wait_for


async def test_stop_during_discord_reply(env):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_reply(*args):
        entered.set()
        await release.wait()

    interaction = env.interaction()
    interaction.delete_original_response.side_effect = delayed_reply
    pending = asyncio.create_task(bot.play.callback(interaction, URL1))
    await entered.wait()
    await bot.stop.callback(env.interaction())
    await bot.play.callback(env.interaction(), URL2)
    release.set()
    await pending
    assert env.dl.started == [URL2]
    assert bot.current[GUILD_ID].query == URL2


async def test_burst_respects_remaining_slot(env, monkeypatch):
    await bot.play.callback(env.interaction(), URL1)
    bot.queues[GUILD_ID] = [bot.Track(URL2, "queued") for _ in range(99)]
    release = threading.Event()
    monkeypatch.setattr(bot, "get_title", lambda url: release.wait(5) and "title")
    tasks = [asyncio.create_task(bot.play.callback(env.interaction(), URL2))
             for _ in range(100)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*tasks)
    assert len(bot.queues[GUILD_ID]) == bot.MAX_QUEUE_LEN


async def test_play_immediately_after_stop(env):
    gate = env.dl.hold(URL1)
    old = asyncio.create_task(bot.play.callback(env.interaction(), URL1))
    await wait_for(lambda: URL1 in env.dl.started)
    await bot.stop.callback(env.interaction())
    await bot.play.callback(env.interaction(), URL2)
    gate.set()
    await old
    await settle()
    assert vc(env).is_playing()


async def test_stop_during_resolution(env, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def resolve(url):
        started.set()
        await release.wait()
        return "list", [bot.Track(URL1, "one")]

    monkeypatch.setattr(bot, "tracks_for_url", resolve)
    pending = asyncio.create_task(bot.play.callback(env.interaction(), URL1))
    await started.wait()
    await bot.stop.callback(env.interaction())
    release.set()
    await pending
    assert not vc(env).is_playing()


async def test_ffmpeg_failure_cleanup(env, monkeypatch):
    monkeypatch.setattr(bot.discord, "FFmpegOpusAudio", Mock(side_effect=OSError("ffmpeg")))
    await bot.play.callback(env.interaction(), URL1)
    await settle()
    assert not any(map(os.path.exists, env.dl.files))
    assert GUILD_ID not in bot.current


async def test_skip_during_prefetch(env):
    await bot.play.callback(env.interaction(), URL1)
    gate = env.dl.hold(URL2)
    await bot.play.callback(env.interaction(), URL2)
    await wait_for(lambda: URL2 in env.dl.started)
    await bot.next_track.callback(env.interaction())
    await settle()
    gate.set()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert env.dl.started.count(URL2) == 1


async def test_failed_prefetch_retries_same_track_before_advancing(env):
    await bot.play.callback(env.interaction(), URL1)
    env.dl.fail.add(URL2)
    bot.queues[GUILD_ID] = [bot.Track(url, "Song") for url in (URL2, URL3)]
    bot.maybe_start_prefetch(GUILD_ID)
    await wait_for(lambda: GUILD_ID not in bot.prefetch_tasks)
    assert env.dl.started == [URL1, URL2]
    assert [t.query for t in bot.queues[GUILD_ID]] == [URL2, URL3]
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert env.dl.started == [URL1, URL2, URL2, URL3]
    assert bot.current[GUILD_ID].query == URL3
    assert not bot.queues[GUILD_ID]


async def test_recovered_prefetch_keeps_order(env):
    await bot.play.callback(env.interaction(), URL1)
    env.dl.fail.add(URL2)
    bot.queues[GUILD_ID] = [bot.Track(url, "Song") for url in (URL2, URL3)]
    bot.maybe_start_prefetch(GUILD_ID)
    await wait_for(lambda: GUILD_ID not in bot.prefetch_tasks)
    env.dl.fail.clear()
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert bot.current[GUILD_ID].query == URL2
    assert [t.query for t in bot.queues[GUILD_ID]] == [URL3]
