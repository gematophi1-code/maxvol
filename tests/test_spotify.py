import json

import pytest

import spotify


def _html(entity):
    data = {"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


PLAYLIST_ENTITY = {
    "type": "playlist",
    "name": "Today’s Top Hits",
    "trackList": [
        {"uri": "spotify:track:0KZi2EIPlUGzm75Mcp9MGo", "title": "VOGUE", "subtitle": "Don Toliver, Tame Impala",
         "duration": 187906, "entityType": "track"},
        {"uri": "spotify:episode:xyz", "title": "Подкаст", "subtitle": "Автор", "duration": 1000},
        {"uri": "spotify:track:abc", "title": "", "subtitle": "нет названия"},
    ],
}

TRACK_ENTITY = {
    "type": "track",
    "id": "0KZi2EIPlUGzm75Mcp9MGo",
    "name": "VOGUE",
    "artists": [{"name": "Don Toliver"}, {"name": "Tame Impala"}],
    "duration": 187906,
}


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://open.spotify.com/track/0KZi2EIPlUGzm75Mcp9MGo?si=123", ("track", "0KZi2EIPlUGzm75Mcp9MGo")),
        ("https://open.spotify.com/intl-ru/album/4aawyAB9vmqN3uQ7FjRGTy", ("album", "4aawyAB9vmqN3uQ7FjRGTy")),
        ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", ("playlist", "37i9dQZF1DXcBWIGoYBM5M")),
    ],
)
def test_parse_spotify_url(url, expected):
    assert spotify.parse_spotify_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://open.spotify.com/artist/4Gso3d4CscCijv0lmajZWs",
    "https://open.spotify.com/track/short",
    "https://open.spotify.com/",
])
def test_parse_spotify_url_rejects(url):
    with pytest.raises(spotify.SpotifyError):
        spotify.parse_spotify_url(url)


def test_playlist_tracks():
    title, tracks = spotify.entity_to_tracks(spotify.parse_embed(_html(PLAYLIST_ENTITY)), limit=100)
    assert title == "Today’s Top Hits"
    assert len(tracks) == 1  # подкаст и трек без названия пропущены
    assert tracks[0] == {
        "artists": "Don Toliver, Tame Impala",
        "title": "VOGUE",
        "duration": 187.906,
        "url": "https://open.spotify.com/track/0KZi2EIPlUGzm75Mcp9MGo",
    }


def test_playlist_limit():
    _, tracks = spotify.entity_to_tracks(PLAYLIST_ENTITY, limit=1)
    assert len(tracks) == 1


def test_single_track():
    title, tracks = spotify.entity_to_tracks(TRACK_ENTITY, limit=100)
    assert title is None
    assert tracks[0]["artists"] == "Don Toliver, Tame Impala"
    assert tracks[0]["title"] == "VOGUE"


def test_empty_playlist():
    with pytest.raises(spotify.SpotifyError):
        spotify.entity_to_tracks({"type": "playlist", "name": "x", "trackList": []}, limit=100)


def test_broken_page():
    with pytest.raises(spotify.SpotifyError):
        spotify.parse_embed("<html>капча</html>")


def test_get_spotify_tracks_uses_embed(monkeypatch):
    seen = []

    def fake_download(kind, item_id):
        seen.append((kind, item_id))
        return _html(TRACK_ENTITY)

    monkeypatch.setattr(spotify, "_download_embed", fake_download)
    title, tracks = spotify.get_spotify_tracks("https://open.spotify.com/track/0KZi2EIPlUGzm75Mcp9MGo", 100)
    assert seen == [("track", "0KZi2EIPlUGzm75Mcp9MGo")]
    assert tracks[0]["title"] == "VOGUE"
