from unittest.mock import AsyncMock, patch

import pytest
import yt_dlp

import audio
import bot
from test_bot import GUILD_ID, URL1, URL2, URL3, env, vc, wait_for, settle
from usage_stats import Usage


@pytest.fixture
def usage(monkeypatch, tmp_path):
    stats = Usage(tmp_path / "usage.json")
    monkeypatch.setattr(bot.monitor, "usage", stats)
    return stats


async def test_network_backoff(env, usage):
    track = audio.Track(URL1, "Track")
    with patch.object(bot.monitor, "download", AsyncMock(side_effect=[
        TimeoutError(), yt_dlp.utils.DownloadError("connection reset"), ({}, "file")
    ])), patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep:
        assert await bot.download_for_playback(GUILD_ID, track, 0) == ({}, "file")
        assert [c.args[0] for c in sleep.await_args_list] == [1, 3]
    assert next(iter(usage.days.values()))["retry"] == 2


async def test_stop_during_backoff(env):
    async def cancel(delay):
        bot.reset_guild_state(GUILD_ID)
    with patch.object(bot.monitor, "download", AsyncMock(side_effect=TimeoutError())) as download, \
            patch("bot.asyncio.sleep", side_effect=cancel):
        await bot.start_track(GUILD_ID, audio.Track(URL1, "Track"))
        download.assert_awaited_once()
    assert GUILD_ID not in bot.loading
    env.text_channel.send.assert_not_awaited()


async def test_next_single_queue_loop(env):
    await bot.play.callback(env.interaction(), URL1)
    bot.loop_mode[GUILD_ID] = bot.LOOP_QUEUE
    await bot.next_track.callback(env.interaction())
    await settle()
    assert not vc(env).is_playing()
    assert not bot.queues[GUILD_ID]
    assert env.dl.started == [URL1]


async def test_retry_once(env, usage):
    env.dl.fail.add(URL1)
    await bot.play.callback(env.interaction(), URL1)
    await settle()
    view = env.text_channel.send.await_args.kwargs["view"]
    env.dl.fail.clear()
    it = env.interaction()
    it.guild_id, it.data = GUILD_ID, {}
    it.response.edit_message = AsyncMock()
    await view.retry.callback(it)
    await view.retry.callback(it)
    await wait_for(lambda: vc(env).is_playing())
    assert env.dl.started == [URL1, URL1]
    day = next(iter(usage.days.values()))
    assert day["retry_click"] == day["skip_unknown"] == day["auto_skip"] == 1
    assert not bot.queues[GUILD_ID]


async def test_stale_retry(env):
    await bot.play.callback(env.interaction(), URL1)
    view = bot.RetryTrack(GUILD_ID, audio.Track(URL2, "Track"))
    await bot.stop.callback(env.interaction())
    it = env.interaction()
    it.guild_id = GUILD_ID
    await view.retry.callback(it)
    assert it.response.send_message.await_args.kwargs["ephemeral"]
    assert GUILD_ID not in bot.queues


async def test_backup_source(env, usage, monkeypatch):
    url = "https://soundcloud.com/artist/song"
    env.dl.fail.add(url)
    monkeypatch.setattr(bot, "soundcloud_backup", lambda track: audio.Track(URL1, "Artist Song"))
    await bot.play.callback(env.interaction(), url)
    assert env.dl.started == [url, URL1]
    assert "YouTube" in env.text_channel.send.await_args.kwargs["embed"].description
    day = next(iter(usage.days.values()))
    assert day["backup_ok"] == day["backup_try"] == 1
    assert "auto_skip" not in day


def test_backup_checks_title_and_duration():
    track = audio.Track("https://soundcloud.com/artist/song", "Artist Song", duration=160)
    with patch("audio.yt_dlp.YoutubeDL") as dl:
        entries = [dict(title="Other", duration=160, url=URL1),
                   dict(title="Artist Song", duration=190, url=URL2)]
        dl.return_value.__enter__.return_value.extract_info.return_value = {"entries": entries}
        with pytest.raises(RuntimeError):
            audio.soundcloud_backup(track)
        entries.append(dict(title="Song", uploader="Artist", duration=162, url=URL3))
        assert audio.soundcloud_backup(track).query == URL3


@pytest.mark.parametrize("free,depth", [(1, 1), (10, 2)])
async def test_read_ahead(env, monkeypatch, free, depth):
    monkeypatch.setattr(bot.monitor, "metrics", dict(cpu=10, free_mb=1024, disk_free=free))
    await bot.play.callback(env.interaction(), URL1)
    bot.queues[GUILD_ID] = [audio.Track(u, "track") for u in (URL2, URL3)]
    bot.maybe_start_prefetch(GUILD_ID)
    await wait_for(lambda: GUILD_ID not in bot.prefetch_tasks)
    assert len(env.dl.started) == 1 + depth
    vc(env).finish()
    await wait_for(lambda: GUILD_ID in bot.prefetch_cache and len(vc(env).played) == 2)
    assert bot.prefetch_cache[GUILD_ID][0].query == URL3
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 3)
    assert env.dl.started == [URL1, URL2, URL3]


async def test_slow_primary_prepares_next_in_parallel(env):
    await bot.play.callback(env.interaction(), URL1)
    gate = env.dl.hold(URL2)
    bot.queues[GUILD_ID] = [audio.Track(u, "track") for u in (URL2, URL3)]
    vc(env).finish()
    try:
        await wait_for(lambda: GUILD_ID in bot.prefetch_cache, timeout=4)
        assert bot.prefetch_cache[GUILD_ID][0].query == URL3
        assert len(vc(env).played) == 1
    finally:
        gate.set()
    await wait_for(lambda: len(vc(env).played) == 2)
    assert bot.current[GUILD_ID].query == URL2
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 3)
    assert env.dl.started == [URL1, URL2, URL3]


@pytest.mark.parametrize("with_next", [False, True])
async def test_empty_search_during_transition(env, monkeypatch, with_next):
    await bot.play.callback(env.interaction(), URL1)
    missing = audio.Track("ytsearch5:Artist - Song", "Song")
    bot.queues[GUILD_ID] = [missing] + ([audio.Track(URL3, "next")] if with_next else [])
    gate = env.dl.hold(missing.query)

    def download(track):
        if track is missing:
            env.dl.started.append(track.query)
            assert gate.wait(5)
            raise audio.NoSearchMatch("на YouTube ничего не нашлось")
        return env.dl(track)

    monkeypatch.setattr(bot, "resolve_and_download", download)
    bot.maybe_start_prefetch(GUILD_ID)
    await wait_for(lambda: missing.query in env.dl.started)
    vc(env).finish()
    await wait_for(lambda: GUILD_ID in bot.loading)
    gate.set()
    await wait_for(lambda: GUILD_ID not in bot.loading and not bot.queues[GUILD_ID])
    assert env.dl.started == [URL1, missing.query] + ([URL3] if with_next else [])
    if with_next:
        assert bot.current[GUILD_ID].query == URL3


async def test_second_download_does_not_block_first(env, monkeypatch):
    monkeypatch.setattr(bot.monitor, "metrics", dict(cpu=10, free_mb=1024, disk_free=10))
    await bot.play.callback(env.interaction(), URL1)
    gate = env.dl.hold(URL3)
    bot.queues[GUILD_ID] = [audio.Track(u, "track") for u in (URL2, URL3)]
    bot.maybe_start_prefetch(GUILD_ID)
    await wait_for(lambda: URL3 in env.dl.started)
    vc(env).finish()
    await wait_for(lambda: len(vc(env).played) == 2)
    await bot.stop.callback(env.interaction())
    gate.set()
    await settle()
    assert GUILD_ID not in bot.second_cache and GUILD_ID not in bot.prefetch_cache


@pytest.mark.parametrize("message,reason", [
    ("HTTP Error 403: Forbidden", "restricted"),
    ("HTTP Error 404: Not Found", "missing"),
    ("HTTP Error 503: Service Unavailable", "network"),
    ("Недостаточно места для загрузки", "limit"),
    ("soundcloud.com/tracks/1404100", "unknown"),
])
def test_failure_classification(message, reason):
    assert bot.failure_reason(yt_dlp.utils.DownloadError(message)) == reason


async def test_prefetch_before_panel(env, monkeypatch):
    await bot.play.callback(env.interaction(), URL1)
    bot.queues[GUILD_ID] = [audio.Track(URL2, "Track"), audio.Track(URL3, "Track")]
    async def delayed_send(*args, **kwargs):
        await wait_for(lambda: URL3 in env.dl.started)
        return AsyncMock()
    env.text_channel.send.side_effect = delayed_send
    vc(env).finish()
    await wait_for(lambda: URL3 in env.dl.started)
    await settle()
    assert bot.current[GUILD_ID].query == URL2


async def test_retry_respects_channel(env):
    await bot.play.callback(env.interaction(), URL1)
    view = bot.RetryTrack(GUILD_ID, audio.Track(URL2, "Track"))
    it = env.interaction(in_voice=False)
    it.guild_id, it.data = GUILD_ID, {}
    await view.retry.callback(it)
    assert it.response.send_message.await_args.kwargs["ephemeral"]
    assert not view.used
    assert not bot.queues[GUILD_ID]


async def test_backup_failure_preserves_original_reason(env, usage, monkeypatch):
    url = "https://soundcloud.com/artist/song"
    def missing(track):
        raise yt_dlp.utils.DownloadError("HTTP Error 404: Not Found")
    def no_match(track):
        raise RuntimeError("no match")
    monkeypatch.setattr(bot, "resolve_and_download", missing)
    monkeypatch.setattr(bot, "soundcloud_backup", no_match)
    await bot.play.callback(env.interaction(), url)
    day = next(iter(usage.days.values()))
    assert day["skip_missing"] == day["auto_skip"] == day["backup_try"] == 1
    assert "backup_ok" not in day
    backup, original = [row["message"] for row in list(bot.monitor.events)[:2]]
    assert "SoundCloud · загрузка · HTTP 404" in original
    assert "SoundCloud → YouTube · резерв · подготовка и поиск · нет подходящей записи" in backup
    assert backup.split()[0] == original.split()[0]
    assert url not in backup + original


def test_error_detail_redacts_service_response():
    exc = yt_dlp.utils.DownloadError("secret https://example.org Requested format is not available")
    assert bot.error_detail(exc) == "нет доступного формата"
    assert bot.track_label(audio.Track(URL1, "same")) != bot.track_label(audio.Track(URL1, "same"))


def test_track_event_title(monkeypatch, capsys):
    monitor = bot.Monitor()
    monkeypatch.setattr(bot, "monitor", monitor)
    track = audio.Track(URL1, "Artist — Song")
    bot.track_event(track, "download", RuntimeError())
    assert monitor.events[0]["title"] == "Artist — Song"
    assert "Artist" not in capsys.readouterr().out
    track.title = URL1
    bot.track_event(track, "download", RuntimeError())
    assert monitor.events[0]["title"] == "Название неизвестно"


@pytest.mark.parametrize("background", [True, False])
async def test_yandex_direct_and_backup(env, usage, monkeypatch, background):
    from unittest.mock import Mock
    track = audio.Track("ytsearch5:Artist - Track", "Artist - Track", "https://music.yandex.ru/track/2", 120)
    direct = Mock(return_value=({"_yandex": True}, "original.mp3"))
    youtube = Mock(return_value=({}, "backup.webm"))
    monkeypatch.setattr(bot, "download_yandex", direct)
    monkeypatch.setattr(bot, "resolve_and_download", youtube)
    assert (await bot.download_track(track, lambda: True, background=background))[1] == "original.mp3"
    youtube.assert_not_called()
    direct.side_effect = audio.YandexUnavailable("нет полной записи MP3")
    assert (await bot.download_track(track, lambda: True, background=background))[1] == "backup.webm"
    youtube.assert_called_once_with(track)
    day = next(iter(usage.days.values()))
    assert day["yandex_direct"] == day["yandex_backup_ok"] == day["youtube_ok"] == 1
    direct.side_effect = RuntimeError("Недостаточно места для загрузки")
    with pytest.raises(RuntimeError):
        await bot.download_track(track, lambda: True, background=background)
    youtube.assert_called_once_with(track)


async def test_yandex_third_attempt_succeeds(env, usage):
    track = audio.Track("ytsearch5:Artist", "Song", "https://music.yandex.ru/track/2", 120)
    with patch.object(bot.monitor, "download", AsyncMock(side_effect=[
        TimeoutError(), TimeoutError(), ({}, "song.mp3")
    ])) as download, patch("bot.asyncio.sleep", new_callable=AsyncMock):
        assert await bot.download_for_playback(GUILD_ID, track, 0) == ({}, "song.mp3")
        assert [c.args[0] for c in download.await_args_list] == [bot.download_yandex] * 3


async def test_yandex_third_attempt_and_discord_details(env, usage):
    track = audio.Track("ytsearch5:Artist", "Song", "https://music.yandex.ru/track/2", 120)
    bot.last_channel[GUILD_ID] = env.text_channel
    denied = yt_dlp.utils.DownloadError("HTTP Error 403: secret https://example.org")
    with patch.object(bot.monitor, "download", AsyncMock(side_effect=[
        TimeoutError(), TimeoutError(), TimeoutError(), denied
    ])) as download, patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep:
        await bot.start_track(GUILD_ID, track)
        assert [c.args[0] for c in sleep.await_args_list] == [1, 3]
        assert [c.args[0] for c in download.await_args_list] == [bot.download_yandex] * 3 + [bot.resolve_and_download]
    await settle()
    message = env.text_channel.send.await_args.args[0]
    assert "Яндекс Музыка — истекло время ожидания" in message
    assert "YouTube — HTTP 403" in message
    assert "secret" not in message and "https" not in message
    assert next(iter(usage.days.values()))["skip_restricted"] == 1


def test_yandex_rejects_preview_and_cleans_partial(tmp_path, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv("YANDEX_MUSIC_TOKEN", "test")
    monkeypatch.setattr(audio, "DOWNLOAD_DIR", str(tmp_path))
    track = audio.Track("ytsearch5:Music", "Music", "https://music.yandex.ru/track/2", 120)
    variant = Mock(codec="mp3", preview=True, bitrate_in_kbps=192)
    client = Mock()
    client.return_value.tracks_download_info.return_value = [variant]
    monkeypatch.setattr(audio, "YandexClient", client)
    with pytest.raises(audio.YandexUnavailable):
        audio.download_yandex(track)
    variant.get_direct_link.assert_not_called()
    client.return_value.tracks_download_info.assert_called_once_with("2", timeout=20)
    variant.preview = False
    variant.get_direct_link.return_value = "https://example.org/song"
    from unittest.mock import patch
    with patch("audio.requests.get") as get:
        response = get.return_value.__enter__.return_value
        response.headers = {"Content-Length": "50"}
        response.iter_content.return_value = [b"short"]
        with pytest.raises(audio.YandexUnavailable):
            audio.download_yandex(track)
        variant.get_direct_link.assert_called_once_with(timeout=20)
        assert get.call_args.kwargs["timeout"] == (5, 20)
    assert not list(tmp_path.iterdir())
