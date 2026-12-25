import os
from unittest.mock import MagicMock, patch

import pytest

import audio


def test_search_youtube_filters_and_preserves_order():
    with patch.object(audio.yt_dlp, "YoutubeDL") as factory:
        extract = factory.return_value.__enter__.return_value.extract_info
        first = {"id": "abcdefghijk", "title": "First", "duration": 120}
        extract.return_value = {"entries": [
            None, {"id": "../invalid"}, {"id": "12345678901", "live_status": "is_live"},
            first, first, {"id": "98765432101", "title": "Second"},
        ]}
        tracks = audio.search_youtube("Кино")
        extract.assert_called_once_with("ytsearch5:Кино", download=False)
    assert [t.title for t in tracks] == ["First", "Second"]
    assert tracks[0].query == tracks[0].url == "https://www.youtube.com/watch?v=abcdefghijk"
    assert tracks[0].duration == 120


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.yandex.ru/album/1/track/2",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://soundcloud.com/artist/track",
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "  https://youtu.be/dQw4w9WgXcQ  ",
    ],
)
def test_validate_url_accepts_supported_sites(url):
    assert audio.validate_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "file:///C:/Windows/win.ini",
        "http://192.168.1.1/admin",
        "http://localhost:8080/",
        "https://evil-youtube.com/watch?v=1",
        "https://youtube.com.evil.com/watch?v=1",
        "ftp://youtube.com/x",
        "https://music.yandex.ru/album/bad",
        "https://music.yandex.ru.evil.com/track/2",
        "просто текст",
        "",
    ],
)
def test_validate_url_rejects_other_urls(url):
    with pytest.raises(audio.UnsupportedUrlError):
        audio.validate_url(url)


def test_duration_filter():
    assert audio._duration_filter({"duration": 200}, incomplete=False) is None
    assert audio._duration_filter({}, incomplete=False) is None
    assert audio._duration_filter({"duration": audio.MAX_DURATION_SEC + 1}, incomplete=False)


def _fake_ydl(info, create_file=True):
    """Подменяет yt_dlp.YoutubeDL и запоминает переданные опции."""
    calls = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            calls.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True, process=True):
            self.download = download
            self.process = process
            return info

        def prepare_filename(self, info):
            path = self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", "webm")
            if create_file:
                with open(path, "w") as f:
                    f.write("x")
            return path

    return FakeYDL, calls


@pytest.fixture
def tmp_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "DOWNLOAD_DIR", str(tmp_path))
    return tmp_path


def test_resolve_and_download_uses_unique_file_names(tmp_downloads):
    fake, calls = _fake_ydl({"id": "abc", "title": "Song"})
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        _, path1 = audio.resolve_and_download(audio.Track("https://youtu.be/abc", "t"))
        _, path2 = audio.resolve_and_download(audio.Track("https://youtu.be/abc", "t"))
    assert path1 != path2
    assert os.path.exists(path1) and os.path.exists(path2)
    assert calls[0]["max_filesize"] == audio.MAX_FILESIZE_BYTES
    assert calls[0]["noplaylist"] is True


def test_resolve_and_download_rejects_bad_url_without_calling_ytdlp(tmp_downloads):
    fake = MagicMock()
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        with pytest.raises(audio.UnsupportedUrlError):
            audio.resolve_and_download(audio.Track("http://127.0.0.1/", "t"))
    fake.assert_not_called()


def test_resolve_and_download_filtered_track(tmp_downloads):
    fake, _ = _fake_ydl(None)
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        with pytest.raises(RuntimeError):
            audio.resolve_and_download(audio.Track("https://youtu.be/abc", "t"))


def test_resolve_and_download_missing_file(tmp_downloads):
    fake, _ = _fake_ydl({"id": "abc"}, create_file=False)
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        with pytest.raises(RuntimeError):
            audio.resolve_and_download(audio.Track("https://youtu.be/abc", "t"))


def test_get_title_is_metadata_only():
    fake, calls = _fake_ydl({"id": "abc", "title": "Song"})
    instances = []

    class Spy(fake):
        def __init__(self, opts):
            super().__init__(opts)
            instances.append(self)

    with patch.object(audio.yt_dlp, "YoutubeDL", Spy):
        assert audio.get_title("https://youtu.be/abc") == "Song"
    assert instances[0].download is False
    assert instances[0].process is False


def test_get_title_falls_back_to_url():
    fake, _ = _fake_ydl({"id": "abc"})
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        assert audio.get_title("https://youtu.be/abc") == "https://youtu.be/abc"


def test_cleanup_download_dir(tmp_downloads):
    (tmp_downloads / "old1.webm").write_text("x")
    (tmp_downloads / "old2.m4a").write_text("x")
    audio.cleanup_download_dir()
    assert list(tmp_downloads.iterdir()) == []


# ---------- Плейлисты ----------

@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/playlist?list=PL1", True),
        ("https://www.youtube.com/watch?v=abc&list=PL1", False),
        ("https://youtu.be/abc", False),
        ("https://soundcloud.com/artist/sets/album", True),
        ("https://soundcloud.com/artist/track", False),
        ("https://soundcloud.com/artist/track?in=x", False),
        ("https://soundcloud.com/artist/track/recommended", True),
        ("https://soundcloud.com/artist", True),
        ("https://soundcloud.com/artist/albums", True),
        ("https://soundcloud.com/artist/likes", True),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", True),
        ("https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy", True),
        ("https://open.spotify.com/track/0KZi2EIPlUGzm75Mcp9MGo", False),
    ],
)
def test_is_playlist_url(url, expected):
    assert audio.is_playlist_url(url) is expected


def _flat_ydl(info):
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen["opts"] = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True, process=True):
            seen["url"] = url
            return info

    return FakeYDL, seen


def test_resolve_tracks_youtube_playlist():
    info = {
        "title": "Мой плейлист",
        "entries": [
            {"url": "https://www.youtube.com/watch?v=a", "title": "A", "duration": 100},
            None,  # удалённое видео
            {"url": "https://www.youtube.com/watch?v=b", "title": None},
            {"url": "https://evil.example/x", "title": "чужой сайт"},
        ],
    }
    fake, seen = _flat_ydl(info)
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        title, tracks = audio.resolve_tracks("https://www.youtube.com/playlist?list=PL1")
    assert title == "Мой плейлист"
    assert [t.query for t in tracks] == ["https://www.youtube.com/watch?v=a", "https://www.youtube.com/watch?v=b"]
    assert tracks[0].title == "A"
    assert tracks[1].title.startswith("Трек 2") and tracks[1].needs_meta
    assert not tracks[0].needs_meta
    assert seen["opts"]["extract_flat"] == "in_playlist"
    assert seen["opts"]["playlistend"] == audio.MAX_PLAYLIST_TRACKS


def test_resolve_tracks_single_video():
    fake, _ = _flat_ydl({"title": "Song", "webpage_url": "https://www.youtube.com/watch?v=a"})
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        title, tracks = audio.resolve_tracks("https://youtu.be/a")
    assert title is None and tracks[0].title == "Song"


def test_resolve_tracks_spotify(monkeypatch):
    monkeypatch.setattr(
        audio.spotify, "get_spotify_tracks",
        lambda url, limit: ("Hits", [{"artists": "Artist", "title": "Song", "duration": 200.0,
                                      "url": "https://open.spotify.com/track/x"}]),
    )
    title, tracks = audio.resolve_tracks("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
    assert title == "Hits"
    t = tracks[0]
    assert t.is_search and t.query == "ytsearch5:Artist - Song"
    assert t.title == "Artist - Song" and t.duration == 200.0


def test_pick_search_result_prefers_closest_duration():
    entries = [
        {"url": "u1", "duration": 600},  # клип с длинным вступлением
        {"url": "u2", "duration": 205},
        {"url": "u3", "duration": 100},
    ]
    assert audio.pick_search_result(entries, 200)["url"] == "u2"
    assert audio.pick_search_result(entries, None)["url"] == "u1"
    with pytest.raises(RuntimeError):
        audio.pick_search_result([], 200)


@pytest.mark.parametrize("code,duration", [(403, 202), (429, 202), (403, 900)])
def test_search_alternate_after_denial(code, duration):
    track = audio.Track("ytsearch5:Artist", "Song", duration=200)
    first, second = "https://youtu.be/one", "https://youtu.be/two"
    denied = audio.yt_dlp.utils.DownloadError(f"HTTP Error {code}")
    with patch.object(audio.yt_dlp, "YoutubeDL") as ydl, patch.object(
            audio, "_download_source", side_effect=[denied, ({}, "file")]) as download:
        search = ydl.return_value.__enter__.return_value.extract_info
        search.return_value = {"entries": [
            {"url": first, "duration": 200},
            {"url": "https://www.youtube.com/watch?v=one", "duration": 200},
            {"url": second, "duration": duration},
        ]}
        if code == 403 and duration == 202:
            assert audio.resolve_and_download(track) == ({}, "file")
            assert [c.args[1] for c in download.call_args_list] == [first, second]
        else:
            with pytest.raises(audio.yt_dlp.utils.DownloadError):
                audio.resolve_and_download(track)
            download.assert_called_once_with(track, first)
        search.assert_called_once_with(track.query, download=False)


def test_search_rephrases_empty_results():
    track = audio.Track("ytsearch5:Artist - My favourite song", "Song", duration=200)
    with patch.object(audio.yt_dlp, "YoutubeDL") as ydl:
        search = ydl.return_value.__enter__.return_value.extract_info
        search.side_effect = [{"entries": []}, {"entries": [{"url": "https://youtu.be/mix", "duration": 900}]},
                              {"entries": [{"url": "https://youtu.be/song", "duration": 201}]}]
        assert next(audio._find_on_youtube(track)) == "https://youtu.be/song"
        assert [c.args[0] for c in search.call_args_list] == [
            track.query, "ytsearch5:artist my favourite song", "ytsearch5:Artist favourite"]


def test_search_limits_unique_attempts_across_queries():
    track = audio.Track("ytsearch5:Artist - Song", "Song", duration=200)
    entries = [{"url": f"https://youtu.be/{n}", "duration": 200} for n in range(6)]
    denied = audio.yt_dlp.utils.DownloadError("HTTP Error 403")
    with patch.object(audio.yt_dlp, "YoutubeDL") as ydl, patch.object(
            audio, "_download_source", side_effect=denied) as download:
        search = ydl.return_value.__enter__.return_value.extract_info
        search.side_effect = [{"entries": entries[:2]}, {"entries": entries[1:]}]
        with pytest.raises(audio.yt_dlp.utils.DownloadError, match="403"):
            audio.resolve_and_download(track)
        assert [c.args[1] for c in download.call_args_list] == [e["url"] for e in entries[:5]]


def test_search_track_downloads_best_match(tmp_downloads):
    calls = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True, process=True):
            calls.append((url, download))
            if url.startswith("ytsearch"):
                return {"entries": [
                    {"url": "https://www.youtube.com/watch?v=long", "duration": 900},
                    {"url": "https://www.youtube.com/watch?v=good", "duration": 199},
                ]}
            return {"id": "good"}

        def prepare_filename(self, info):
            path = self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", "webm")
            open(path, "w").close()
            return path

    track = audio.Track("ytsearch5:Artist - Song", "Artist - Song", duration=200)
    with patch.object(audio.yt_dlp, "YoutubeDL", FakeYDL):
        audio.resolve_and_download(track)
    assert calls == [("ytsearch5:Artist - Song", False), ("https://www.youtube.com/watch?v=good", True)]


def test_server_options_from_env(monkeypatch):
    monkeypatch.setenv("YTDLP_COOKIES", "/app/secrets/cookies.txt")
    monkeypatch.setenv("YTDLP_POT_URL", "http://bgutil:4416")
    monkeypatch.setenv("YTDLP_PROXY", "socks5://proxy:1080")
    opts = audio._base_opts()
    assert opts["cookiefile"] == "/app/secrets/cookies.txt"
    assert opts["extractor_args"] == {"youtubepot-bgutilhttp": {"base_url": ["http://bgutil:4416"]}}
    assert opts["proxy"] == "socks5://proxy:1080"


def test_no_server_options_by_default(monkeypatch):
    for name in ("YTDLP_COOKIES", "YTDLP_POT_URL", "YTDLP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    opts = audio._base_opts()
    assert "cookiefile" not in opts and "extractor_args" not in opts and "proxy" not in opts


def test_soundcloud_set_without_titles_then_meta_filled():
    info = {"title": "Related tracks: Мюли", "entries": [
        {"url": "https://api-v2.soundcloud.com/tracks/1"},
        {"url": "https://api-v2.soundcloud.com/tracks/2"},
    ]}
    fake, _ = _flat_ydl(info)
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        _, tracks = audio.resolve_tracks("https://soundcloud.com/artist/sets/x")
    assert [t.needs_meta for t in tracks] == [True, True]
    assert tracks[0].title == "Трек 1 (название загружается…)"

    meta = {"title": "Песня", "uploader": "Мюли", "webpage_url": "https://soundcloud.com/myuli/pesnya"}
    fake, seen = _flat_ydl(meta)
    with patch.object(audio.yt_dlp, "YoutubeDL", fake):
        audio.fetch_meta(tracks[0])
    assert tracks[0].title == "Мюли - Песня"
    assert tracks[0].url == "https://soundcloud.com/myuli/pesnya"
    assert not tracks[0].needs_meta


def test_apply_meta_keeps_known_title():
    t = audio.Track("https://youtu.be/a", "Известное название")
    audio.apply_meta(t, {"title": "другое"})
    assert t.title == "Известное название"


def test_apply_meta_does_not_duplicate_artist():
    t = audio.Track("https://soundcloud.com/a/b", "x", needs_meta=True)
    audio.apply_meta(t, {"title": "Мюли - Песня", "uploader": "Мюли"})
    assert t.title == "Мюли - Песня"


def test_download_sets_title_and_never_downloads_whole_playlist(tmp_downloads):
    opts_seen = {}

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            opts_seen.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True, process=True):
            return {"entries": [{"id": "t1", "title": "Песня", "uploader": "Мюли",
                                 "webpage_url": "https://soundcloud.com/myuli/pesnya"}]}

        def prepare_filename(self, info):
            path = self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", "mp3")
            open(path, "w").close()
            return path

    track = audio.Track("https://api-v2.soundcloud.com/tracks/1", "Трек 1", needs_meta=True)
    with patch.object(audio.yt_dlp, "YoutubeDL", FakeYDL):
        info, path = audio.resolve_and_download(track)
    assert opts_seen["playlist_items"] == "1"
    assert info["id"] == "t1" and os.path.exists(path)
    assert track.title == "Мюли - Песня"
