"""Треки, альбомы и плейлисты Spotify без ключей API.

С февраля 2026 года официальный Spotify Web API требует Premium у владельца приложения
и не отдаёт список треков чужих плейлистов. Поэтому берём данные со встраиваемой
страницы open.spotify.com/embed/..., которую Spotify отдаёт без авторизации.
Сам звук Spotify скачать нельзя, поэтому каждый трек потом ищется на YouTube.
"""
import json
import re
import urllib.request
from urllib.parse import urlparse

EMBED_URL = "https://open.spotify.com/embed/{kind}/{id}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
TIMEOUT_SEC = 15

_PATH_RE = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-zA-Z]{2})?/)?(track|album|playlist)/([A-Za-z0-9]{22})")
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL
)


class SpotifyError(RuntimeError):
    pass


def is_spotify_url(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() == "open.spotify.com"


def parse_spotify_url(url: str) -> tuple[str, str]:
    """'https://open.spotify.com/playlist/ID?si=...' -> ('playlist', 'ID')"""
    match = _PATH_RE.match(urlparse(url).path)
    if not match:
        raise SpotifyError("это не ссылка на трек, альбом или плейлист Spotify")
    return match.group(1), match.group(2)


def _download_embed(kind: str, item_id: str) -> str:
    request = urllib.request.Request(
        EMBED_URL.format(kind=kind, id=item_id),
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as response:
            return response.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise SpotifyError("Spotify не ответил (проверь, что ссылка открывается и плейлист публичный)") from e


def parse_embed(html: str) -> dict:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        raise SpotifyError("Spotify изменил страницу, не удалось прочитать данные")
    try:
        return json.loads(match.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except (ValueError, KeyError, TypeError) as e:
        raise SpotifyError("Spotify изменил страницу, не удалось прочитать данные") from e


def entity_to_tracks(entity: dict, limit: int) -> tuple[str | None, list[dict]]:
    """Возвращает (название альбома/плейлиста или None для одного трека, список треков).
    Трек: {"artists", "title", "duration" (сек или None), "url"}."""
    kind = entity.get("type")
    if kind == "track":
        artists = ", ".join(a.get("name", "") for a in entity.get("artists") or []) or entity.get("subtitle", "")
        return None, [_track(artists, entity.get("name") or entity.get("title"), entity.get("duration"), entity.get("id"))]

    tracks = []
    for item in (entity.get("trackList") or [])[:limit]:
        uri = item.get("uri") or ""
        if uri.startswith("spotify:episode:"):
            continue  # подкасты пропускаем, на YouTube их не найти
        track_id = uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else None
        if not item.get("title"):
            continue
        tracks.append(_track(item.get("subtitle", ""), item["title"], item.get("duration"), track_id))
    if not tracks:
        raise SpotifyError("в этом альбоме или плейлисте не нашлось треков")
    return entity.get("name") or entity.get("title"), tracks


def _track(artists: str, title: str | None, duration_ms, track_id: str | None) -> dict:
    return {
        "artists": artists or "",
        "title": title or "неизвестный трек",
        "duration": duration_ms / 1000 if duration_ms else None,
        "url": f"https://open.spotify.com/track/{track_id}" if track_id else None,
    }


def get_spotify_tracks(url: str, limit: int) -> tuple[str | None, list[dict]]:
    kind, item_id = parse_spotify_url(url)
    return entity_to_tracks(parse_embed(_download_embed(kind, item_id)), limit)
