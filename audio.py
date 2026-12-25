import os
import re
import requests
import shutil
import time
import uuid
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yandex_music import Client as YandexClient

import spotify
import vk_music
import youtube_session

DOWNLOAD_DIR = "downloads"

# Ограничения, чтобы один трек не забил диск и не занял бота на часы.
MAX_DURATION_SEC = 3 * 60 * 60
MAX_FILESIZE_BYTES = 200 * 1024 * 1024
MAX_PLAYLIST_TRACKS = 100
# Сколько результатов поиска YouTube сравнивать по длительности для Spotify, VK Музыки и Яндекс Музыки.
SEARCH_CANDIDATES = 5
YANDEX_TIMEOUT = 20

# Разрешённые сайты. Без этого списка yt-dlp откроет любую ссылку,
# в том числе адреса из твоей домашней сети (192.168.x.x, роутер и т.п.).
ALLOWED_HOSTS = (
    "youtube.com",
    "youtu.be",
    "soundcloud.com",
    "open.spotify.com",
)

SEARCH_PREFIX = "ytsearch"


@dataclass(eq=False)
class Track:
    query: str  # что передать yt-dlp: ссылка или поиск "ytsearch5:исполнитель - название"
    title: str  # что показывать в очереди
    url: str | None = None  # ссылка для пользователя
    duration: float | None = None  # ожидаемая длительность (сек), чтобы выбрать верный результат поиска
    needs_meta: bool = False  # название ещё не известно (SoundCloud отдаёт плейлист без названий)

    vk_origin: str | None = None
    vk_total: int | None = None

    @property
    def is_search(self) -> bool:
        return self.query.startswith(SEARCH_PREFIX)


class NoSearchMatch(RuntimeError):
    """Поиск исчерпал варианты запроса без подходящих записей."""


class UnsupportedUrlError(ValueError):
    pass


YANDEX_HOSTS = {"music.yandex." + zone for zone in ("ru", "com", "by", "kz", "uz")}


def is_vk(url):
    return urlparse(url).hostname in vk_music.HOSTS


def is_yandex(url):
    return urlparse(url).hostname in YANDEX_HOSTS


def yandex_endpoint(path):
    path = path.rstrip("/")
    if match := re.fullmatch(r"/(?:album/[0-9]+/)?track/([0-9]+)", path):
        return "tracks/" + match[1]
    if match := re.fullmatch(r"/album/([0-9]+)", path):
        return f"albums/{match[1]}/with-tracks"
    if match := re.fullmatch(r"/playlists/((?:[a-z]{2}\.)?[0-9a-fA-F-]{36})", path):
        return "playlist/" + match[1]
    if re.fullmatch(r"/users/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/playlists/[0-9]+", path):
        return path[1:]
    raise UnsupportedUrlError("Нужна ссылка Яндекс Музыки на трек, альбом или открытый плейлист")


def yandex_tracks(url):
    endpoint = yandex_endpoint(urlparse(url).path)
    try:
        with requests.get("https://api.music.yandex.net/" + endpoint,
                          timeout=(4, 10), allow_redirects=False) as response:
            response.raise_for_status()
            result = response.json()["result"]
        title = None
        if endpoint.startswith("albums/"):
            title = result["title"]
            items = (t for volume in result["volumes"] for t in volume)
        elif endpoint.startswith(("users/", "playlist/")):
            title = result["title"]
            items = (item.get("track") for item in result["tracks"])
        else:
            items = result
        tracks = []
        for t in items:
            if not t or not t.get("title") or not str(t.get("id")).isdigit():
                continue
            artist = ", ".join(a["name"] for a in t.get("artists", []))
            name = t["title"] + (" " + t["version"] if t.get("version") else "")
            tracks.append(_search_track(dict(artists=artist, title=name,
                url=f"https://music.yandex.ru/track/{t['id']}",
                duration=(t.get("durationMs") or 0) / 1000 or None)))
            if len(tracks) >= MAX_PLAYLIST_TRACKS:
                break
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise UnsupportedUrlError("Яндекс Музыка не вернула данные. Проверьте доступность ссылки.") from exc
    if not tracks:
        raise UnsupportedUrlError("В Яндекс Музыке не найдено доступных треков.")
    return title, tracks


def validate_url(url: str) -> str:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedUrlError("Нужна ссылка, которая начинается с http:// или https://")
    host = (parsed.hostname or "").lower()
    if is_vk(url):
        try:
            vk_music.parse(url)
        except vk_music.VKError as exc:
            raise UnsupportedUrlError(str(exc)) from exc
        return url
    if is_yandex(url):
        yandex_endpoint(parsed.path)
        return url
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise UnsupportedUrlError("Поддерживаются только ссылки YouTube, SoundCloud, Spotify, VK Музыки и Яндекс Музыки")
    return url


def is_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path
    if is_vk(url):
        return vk_music.parse(url)[0]
    if is_yandex(url):
        return "/track/" not in path
    if spotify.is_spotify_url(url):
        return "/album/" in path or "/playlist/" in path
    if host.endswith("soundcloud.com"):
        # трек — это ровно /исполнитель/трек; всё остальное (sets, albums, recommended, likes,
        # страница исполнителя) — список треков
        parts = [p for p in path.split("/") if p]
        return len(parts) != 2 or parts[1] in ("sets", "albums", "tracks", "likes", "reposts")
    if host.endswith("youtube.com"):
        query = parse_qs(parsed.query)
        # watch?v=...&list=... — это один трек из плейлиста, играем только его
        return "list" in query and "v" not in query
    return False


def _duration_filter(info, *, incomplete):
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SEC:
        return f"Трек слишком длинный (больше {MAX_DURATION_SEC // 3600} ч)"
    return None


def _base_opts() -> dict:
    opts = {
        "js_runtimes": {"deno": {}, "node": {}},
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "max_filesize": MAX_FILESIZE_BYTES,
        "match_filter": _duration_filter,
    }
    # Настройки для сервера (см. DEPLOY.md). YouTube часто не пускает IP дата-центров,
    # и тогда помогают куки запасного аккаунта, сервис PO-токенов или прокси.
    cookies = youtube_session.snapshot() or os.getenv("YTDLP_COOKIES")
    if cookies:
        opts["cookiefile"] = cookies
    pot_url = os.getenv("YTDLP_POT_URL")
    if pot_url:
        opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [pot_url]}}
    proxy = os.getenv("YTDLP_PROXY")
    if proxy:
        opts["proxy"] = proxy
    return opts


def cleanup_download_dir() -> None:
    """Удаляет файлы, оставшиеся от прошлого запуска."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    for name in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def _search_track(t: dict) -> Track:
    name = f"{t['artists']} - {t['title']}" if t["artists"] else t["title"]
    return Track(
        query=f"{SEARCH_PREFIX}{SEARCH_CANDIDATES}:{name}",
        title=name,
        url=t["url"],
        duration=t["duration"],
    )


def resolve_tracks(url: str) -> tuple[str | None, list[Track]]:
    """Превращает ссылку в список треков.
    Возвращает (название плейлиста или None для одного трека, треки)."""
    url = validate_url(url)
    if is_vk(url):
        try:
            name, rows, total = vk_music.resolve(url)
        except vk_music.VKError as exc:
            raise UnsupportedUrlError(str(exc)) from exc
        tracks = []
        playlist, owner, number, key = vk_music.parse(url)
        path = "music/playlist/" if playlist else "audio"
        origin = f"https://vk.ru/{path}{owner}_{number}" + ("_" + key if key else "")
        for ident, title, artist, duration, _ in rows[:MAX_PLAYLIST_TRACKS]:
            item = _search_track(dict(title=title, artists=artist, duration=duration,
                                      url=f"https://vk.ru/audio{ident}"))
            item.vk_origin = origin
            item.vk_total = total
            tracks.append(item)
        return name, tracks
    if is_yandex(url):
        return yandex_tracks(url)

    if spotify.is_spotify_url(url):
        title, items = spotify.get_spotify_tracks(url, MAX_PLAYLIST_TRACKS)
        return title, [_search_track(t) for t in items]

    opts = _base_opts()
    opts["extract_flat"] = "in_playlist"  # у плейлиста берём только список, без скачивания
    opts["playlistend"] = MAX_PLAYLIST_TRACKS
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info is None:
        raise RuntimeError("не удалось получить данные по ссылке")

    if "entries" not in info:
        return None, [Track(query=url, title=info.get("title") or url, url=info.get("webpage_url") or url)]

    tracks = []
    for entry in info.get("entries") or []:
        if not entry:
            continue
        entry_url = entry.get("webpage_url") or entry.get("url")
        if not entry_url:
            continue
        try:
            entry_url = validate_url(entry_url)
        except UnsupportedUrlError:
            continue
        title = entry.get("title")
        artist = entry.get("artist") or entry.get("uploader")
        if (title and artist and (urlparse(entry_url).hostname or "").endswith("soundcloud.com")
                and artist.casefold() not in title.casefold()):
            title = f"{artist} - {title}"
        tracks.append(Track(
            query=entry_url,
            title=title or f"Трек {len(tracks) + 1} (название загружается…)",
            url=entry_url,
            duration=entry.get("duration"),
            needs_meta=not title,
        ))
    if not tracks:
        raise RuntimeError("в плейлисте нет доступных треков")
    return info.get("title") or "плейлист", tracks[:MAX_PLAYLIST_TRACKS]


def pick_search_result(entries: list[dict], duration: float | None) -> dict:
    """Из результатов поиска YouTube выбирает видео с длительностью ближе всего к оригиналу."""
    entries = [e for e in entries if e]
    if not entries:
        raise NoSearchMatch("на YouTube ничего не нашлось")
    if not duration:
        return entries[0]
    # стабильная сортировка: при равной разнице остаётся порядок YouTube
    return min(entries, key=lambda e: abs((e.get("duration") or 0) - duration))


def _search_queries(query: str):
    yield query
    prefix, _, name = query.partition(":")
    artist, sep, title = name.partition(" - ")
    if sep and artist.strip() and title.strip():
        plain = f"{artist} {title}".casefold()
        yield f"{prefix}:{plain}"
        short = f"{artist.split(',')[0]} {title}".casefold()
        if short == plain:
            keyword = max(title.split(), key=len)
            short = f"{artist} {keyword}" if len(keyword) >= 5 else plain + " audio"
        yield f"{prefix}:{short}"


def search_youtube(query: str) -> list[Track]:
    """Сохраняем порядок YouTube и фиксируем конкретное видео для очереди."""
    opts = _base_opts()
    opts["extract_flat"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{SEARCH_CANDIDATES}:{query}", download=False)
    tracks = {}
    for entry in (info or {}).get("entries") or []:
        if not entry or entry.get("live_status") in ("is_live", "is_upcoming"):
            continue
        video_id = entry.get("id") or ""
        if not re.fullmatch(r"[\w-]{11}", video_id, re.ASCII) or video_id in tracks:
            continue
        duration = entry.get("duration")
        if (duration or 0) > MAX_DURATION_SEC:
            continue
        url = f"https://www.youtube.com/watch?v={video_id}"
        tracks[video_id] = Track(url, entry.get("title") or url, url, duration)
        if len(tracks) == SEARCH_CANDIDATES:
            break
    return list(tracks.values())


def _find_on_youtube(track: Track):
    opts = _base_opts()
    opts["extract_flat"] = True
    seen = set()
    for query in _search_queries(track.query):
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)
        entries = [e for e in (info or {}).get("entries") or [] if e]
        yield from _rank_candidates(entries, track, seen)
        if len(seen) >= SEARCH_CANDIDATES:
            return
    if not seen:
        raise NoSearchMatch("на YouTube ничего не нашлось")


def _rank_candidates(entries, track, seen):
    while entries:
        best = pick_search_result(entries, track.duration)
        entries.remove(best)
        url = best.get("url") or best.get("webpage_url")
        if not url:
            continue
        parsed = urlparse(url)
        key = best.get("id") or parse_qs(parsed.query).get("v", [None])[0] or (
            parsed.path.strip("/") if parsed.hostname == "youtu.be" else url)
        if key in seen:
            continue
        # Не заменяем песню длинным миксом или коротким фрагментом.
        duration = best.get("duration")
        if track.duration and duration and abs(duration - track.duration) > max(15, track.duration * .1):
            continue
        seen.add(key)
        yield validate_url(url)
        if len(seen) >= SEARCH_CANDIDATES:
            return


def soundcloud_backup(track):
    # Не подставляем название из URL или временную подпись очереди.
    item = replace(track)
    if item.needs_meta or item.title == item.query or not item.duration:
        item.needs_meta = True
        fetch_meta(item)
    if item.needs_meta or item.title == item.query or not item.duration:
        raise RuntimeError("Недостаточно данных для подбора")
    opts = _base_opts()
    opts["extract_flat"] = True
    with yt_dlp.YoutubeDL(opts) as ydl:
        results = ydl.extract_info(f"ytsearch{SEARCH_CANDIDATES}:{item.title}", download=False)

    def words(text):
        return set(re.findall(r"[^\W_]+", text.casefold()))

    wanted = words(item.title)
    matches = []
    for entry in (results or {}).get("entries") or []:
        if not entry or not entry.get("duration") or not wanted:
            continue
        if abs(entry["duration"] - item.duration) > min(10, item.duration * .05):
            continue
        found = words(f"{entry.get('title') or ''} {entry.get('uploader') or ''}")
        if len(found & wanted) / len(wanted) >= .75:
            matches.append(entry)
    best = pick_search_result(matches, item.duration)
    url = validate_url(best.get("url") or best.get("webpage_url") or "")
    host = urlparse(url).hostname or ""
    if not (host in ("youtube.com", "youtu.be") or host.endswith(".youtube.com")):
        raise UnsupportedUrlError("Нет совпадения на YouTube")
    return Track(url, item.title, url, item.duration)


class YandexUnavailable(RuntimeError):
    pass


def _check_download_limits(track):
    if (track.duration or 0) > MAX_DURATION_SEC:
        raise RuntimeError("Слишком длинный трек")
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    if shutil.disk_usage(DOWNLOAD_DIR).free < 1024**3 + MAX_FILESIZE_BYTES:
        raise RuntimeError("Недостаточно места для загрузки")


def download_yandex(track: Track) -> tuple[dict, str]:
    _check_download_limits(track)
    token = os.getenv("YANDEX_MUSIC_TOKEN", "").strip()
    if not token:
        raise YandexUnavailable("не настроен токен Яндекс Музыки")
    track_id = yandex_endpoint(urlparse(track.url).path).split("/")[-1]
    variants = YandexClient(token).tracks_download_info(track_id, timeout=YANDEX_TIMEOUT)
    best = max((v for v in variants or [] if v.codec == "mp3" and not v.preview),
               key=lambda v: v.bitrate_in_kbps, default=None)
    if not best:
        raise YandexUnavailable("нет полной записи MP3")
    link = best.get_direct_link(timeout=YANDEX_TIMEOUT)
    return _download_mp3(track, link, "_yandex")


def download_vk(track: Track) -> tuple[dict, str]:
    _check_download_limits(track)
    return _download_mp3(track, vk_music.mp3_url(track.url, track.vk_origin), "_vk")


def _download_mp3(track, link, flag):
    deadline = time.monotonic() + 90
    path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}.mp3")
    try:
        if not link.startswith("https://"):
            raise YandexUnavailable("нет ссылки HTTPS")
        timeout = (5, YANDEX_TIMEOUT if flag == "_yandex" else 12)
        with requests.get(link, stream=True, timeout=timeout, allow_redirects=flag != "_vk") as response:
            if flag == "_vk" and 300 <= response.status_code < 400:
                raise vk_music.VKError("VK перенаправил запрос MP3")
            response.raise_for_status()
            size = int(response.headers.get("Content-Length", 0))
            if size > MAX_FILESIZE_BYTES:
                raise RuntimeError("Превышен размер загрузки")
            with open(path, "xb") as out:
                for chunk in response.iter_content(65536):
                    if out.tell() + len(chunk) > MAX_FILESIZE_BYTES:
                        raise RuntimeError("Превышен размер загрузки")
                    if time.monotonic() > deadline:
                        raise TimeoutError("timeout")
                    out.write(chunk)
                if not out.tell() or (size and out.tell() != size):
                    raise YandexUnavailable("неполная загрузка")
        from mutagen.mp3 import MP3
        duration = MP3(path).info.length
        if duration > MAX_DURATION_SEC:
            raise RuntimeError("Слишком длинный трек")
        if track.duration and duration < track.duration - 5:
            raise YandexUnavailable("неполная запись")
        return {"title": track.title, "webpage_url": track.url, "duration": duration,
                flag: True}, path
    except Exception:
        if os.path.isfile(path):
            os.remove(path)
        raise


def resolve_and_download(track: Track) -> tuple[dict, str]:
    if not track.is_search:
        return _download_source(track, validate_url(track.query))
    last_error = None
    for candidate in _find_on_youtube(track):
        try:
            return _download_source(track, candidate)
        except yt_dlp.utils.DownloadError as exc:
            message = str(exc).casefold()
            if "http error 429" in message or not any(marker in message for marker in (
                    "http error 403", "http error 401", "private video", "geo-restricted",
                    "video unavailable", "sign in", "requested format is not available")):
                raise
            last_error = exc
    raise last_error or NoSearchMatch("на YouTube ничего не нашлось")


def _download_source(track: Track, source: str) -> tuple[dict, str]:
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    opts = _base_opts()
    if shutil.disk_usage(DOWNLOAD_DIR).free < 1024**3 + MAX_FILESIZE_BYTES:
        raise RuntimeError("Недостаточно места для загрузки")
    deadline = time.monotonic() + 90

    def check_progress(status):
        if time.monotonic() > deadline or (status.get("downloaded_bytes") or 0) > MAX_FILESIZE_BYTES:
            raise RuntimeError("Превышено время или размер загрузки")

    opts["progress_hooks"] = [check_progress]
    # Уникальное имя файла: один и тот же трек дважды в очереди (или на двух серверах)
    # не будет делить один файл, который удаляется сразу после проигрывания.
    opts["outtmpl"] = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex}_%(id)s.%(ext)s")
    opts["playlist_items"] = "1"  # если по ошибке пришёл плейлист, не качаем его целиком
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(source, download=True)
        if info and "entries" in info:
            info = next((e for e in info["entries"] if e), None)
        if info is None:
            raise RuntimeError("трек отклонён (слишком длинный или недоступен)")
        filepath = ydl.prepare_filename(info)
        if not os.path.exists(filepath):
            raise RuntimeError("трек не скачался (возможно, файл слишком большой)")
        apply_meta(track, info)
        return info, filepath


def apply_meta(track: Track, info: dict) -> None:
    """Подставляет настоящее название и ссылку, когда они стали известны."""
    if info and not track.duration and isinstance(info.get("duration"), (int, float)):
        track.duration = info["duration"]
    if not track.needs_meta or not info:
        return
    title = info.get("title")
    artist = info.get("uploader") or info.get("artist")
    if title:
        track.title = f"{artist} - {title}" if artist and artist not in title else title
    link = info.get("webpage_url")
    if link:
        track.url = link
    track.needs_meta = False


def fetch_meta(track: Track) -> None:
    """Догружает название трека (один быстрый запрос без скачивания)."""
    with yt_dlp.YoutubeDL(_base_opts()) as ydl:
        apply_meta(track, ydl.extract_info(validate_url(track.query), download=False, process=False))


def get_title(url: str) -> str:
    url = validate_url(url)
    with yt_dlp.YoutubeDL(_base_opts()) as ydl:
        # process=False: только метаданные, без разбора форматов, это заметно быстрее.
        info = ydl.extract_info(url, download=False, process=False)
        return (info or {}).get("title") or url
