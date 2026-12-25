import html
import json
from unittest.mock import Mock, patch

import pytest

import audio
import bot
import vk_music
from test_bot import env, GUILD_ID, wait_for
from usage_stats import Usage, source

URL = "https://vk.com/music/playlist/-15_22_key"
MP3 = "https://cdn.okcdn.ru/music/song.mp3"


def widget(n=2, total=15):
    page = f'<div data-title="Mix &amp; More"><div class="audio_pl_snippet__stats">{total} аудиозаписей</div>'
    for i in range(n):
        streams = json.dumps({"audio_streams": [{"type": "mp3", "url": MP3}]})
        row = [i+1, -15, "", "Song", "Artist", 123] + [None]*6 + [streams]
        page += '<div data-audio="' + html.escape(json.dumps(row)) + '"></div>'
    return page


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    vk_music.fetch.cache_clear()
    monkeypatch.setattr(bot.monitor, "usage", Usage(tmp_path / "stats.json"))
    with patch("vk_music.requests.get") as get, patch("vk_music.requests.post") as post:
        get.return_value.__enter__.return_value.text = widget()
        yield get, post
    vk_music.fetch.cache_clear()


@pytest.mark.parametrize("url,playlist", [
    (URL, True), ("https://vk.ru/audio_playlist-12_9", True),
    ("https://m.vk.com/audio?act=audio_playlist-12_9", True),
    ("https://vk.ru/music/track/-1_2", False), ("https://vk.com/audio-1_2", False),
    ("https://vk.ru/audios2?z=audio_-1_2", False),
])
def test_url(url, playlist):
    assert source(audio.validate_url(url)) == "vk"
    assert audio.is_playlist_url(url) == playlist


@pytest.mark.parametrize("url", ["https://vk.ru.example.org/audio1_2", "https://vk.com/wall-1_2",
                                 "https://vk.com/audio1_2/foo", "https://vk.ru/music/playlist/0_0",
                                 "https://a@vk.com/audio1_2", "https://vk.com/music/track/abc"])
def test_invalid(url):
    with pytest.raises(audio.UnsupportedUrlError):
        audio.validate_url(url)


def test_widget(isolated):
    name, tracks = audio.resolve_tracks(URL)
    assert name == "Mix & More" and len(tracks) == 2
    assert tracks[0].query == "ytsearch5:Artist - Song"
    assert tracks[0].duration == 123 and tracks[0].vk_total == 15
    assert "okcdn" not in json.dumps(vars(tracks[0]))
    assert vk_music.mp3_url(tracks[0].url, tracks[0].vk_origin) == MP3
    assert len(vk_music.parse_widget(widget(101))[1]) == 100
    with pytest.raises(vk_music.VKError):
        vk_music.parse_widget('<div data-audio="bad"></div><div data-audio="[]"></div>')


def test_single_and_api(isolated, monkeypatch):
    _, post = isolated
    with pytest.raises(audio.UnsupportedUrlError, match="VK API"):
        audio.resolve_tracks("https://vk.ru/audio-1_2")
    monkeypatch.setenv("VK_MUSIC_TOKEN", "test-token")
    item = dict(owner_id=-1, id=2, artist="A", title="B", duration=160, url=MP3)
    response = post.return_value.__enter__.return_value
    response.json.return_value = {"response": [item]}
    _, tracks = audio.resolve_tracks("https://vk.ru/audio-1_2")
    assert vk_music.mp3_url(tracks[0].url, None) == MP3
    assert "test-token" not in json.dumps(vars(tracks[0]))
    response.json.return_value = {"response": {"items": [item]*15, "count": 15}}
    assert len(audio.resolve_tracks(URL)[1]) == 15


@pytest.mark.parametrize("bad", ["http://localhost/song", "https://cdn.okcdn.ru.evil.org/file", ""])
def test_no_unsafe_stream(bad, isolated):
    isolated[0].return_value.__enter__.return_value.text = widget().replace(MP3, bad)
    with pytest.raises(vk_music.VKError):
        vk_music.mp3_url("https://vk.ru/audio-15_1", URL)


async def test_play_and_prefetch_vk(env, monkeypatch):
    monkeypatch.setattr(bot, "resolve_tracks", audio.resolve_tracks)
    direct = Mock(return_value=({"_vk": True}, "original.mp3"))
    monkeypatch.setattr(bot, "download_vk", direct)
    interaction = env.interaction()
    await bot.play.callback(interaction, URL)
    await wait_for(lambda: GUILD_ID in bot.prefetch_cache)
    day = next(iter(bot.monitor.usage.days.values()))
    assert day["vk"] == day["vk_partial"] == 1
    assert day["vk_tracks"] == day["vk_ok"] == day["vk_direct"] == 2
    assert "2 из 15" in interaction.followup.send.await_args.args[0]


async def test_fallback(isolated, monkeypatch):
    track = audio.resolve_tracks(URL)[1][0]
    monkeypatch.setattr(bot, "download_vk", Mock(side_effect=vk_music.VKError("нет MP3")))
    backup = Mock(return_value=({}, "backup.webm"))
    monkeypatch.setattr(bot, "resolve_and_download", backup)
    assert (await bot.download_track(track, lambda: True))[1] == "backup.webm"
    backup.assert_called_once_with(track)
    day = next(iter(bot.monitor.usage.days.values()))
    assert day["vk_fail"] == day["vk_backup_try"] == day["vk_backup_ok"] == day["youtube_ok"] == 1
    with pytest.raises(RuntimeError):
        await bot.download_track(track, lambda: False)
    backup.assert_called_once_with(track)


def test_api_denied_keeps_widget(isolated, monkeypatch):
    monkeypatch.setenv("VK_MUSIC_TOKEN", "test-token")
    isolated[1].return_value.__enter__.return_value.json.return_value = {"error": {"error_code": 15}}
    tracks = audio.resolve_tracks(URL)[1]
    assert len(tracks) == 2 and tracks[0].vk_total == 15
    with pytest.raises(audio.UnsupportedUrlError):
        audio.resolve_tracks("https://vk.ru/audio-1_2")


async def test_long_vk_track_never_starts_backup(monkeypatch, tmp_path):
    track = audio.resolve_tracks(URL)[1][0]
    track.duration = audio.MAX_DURATION_SEC + 1
    monkeypatch.setattr(audio, "DOWNLOAD_DIR", str(tmp_path))
    backup = Mock()
    monkeypatch.setattr(bot, "resolve_and_download", backup)
    with pytest.raises(RuntimeError, match="длинный"):
        await bot.download_track(track, lambda: True)
    backup.assert_not_called()


@pytest.mark.parametrize("status,size", [(200, 500), (200, audio.MAX_FILESIZE_BYTES + 1), (302, 0)])
def test_bad_stream_cleanup(status, size, isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "DOWNLOAD_DIR", str(tmp_path))
    track = audio.resolve_tracks(URL)[1][0]
    response = isolated[0].return_value.__enter__.return_value
    response.status_code = status
    response.headers = {"Content-Length": str(size)}
    response.iter_content.return_value = [b"short"]
    with pytest.raises((RuntimeError, vk_music.VKError)):
        audio.download_vk(track)
    assert not list(tmp_path.iterdir())
