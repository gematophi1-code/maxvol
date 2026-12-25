"""Public VK Music widgets. Never persist CDN links in the playback queue."""
import html
import json
import os
import re
import time
from functools import lru_cache
from urllib.parse import parse_qs, urlparse

import requests

from usage_stats import VK_HOSTS as HOSTS

ID = r"(-?[1-9][0-9]{0,18})_([1-9][0-9]{0,18})"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"}


class VKError(ValueError):
    pass


def parse(url):
    p = urlparse(url)
    path = p.path.rstrip("/")
    if p.hostname not in HOSTS or p.username is not None or p.netloc.lower() != p.hostname:
        raise VKError("Некорректный адрес VK Музыки")
    if re.fullmatch(r"/(?:audio|audios-?[0-9]+|music)", path):
        q = parse_qs(p.query)
        path = "/" + (q.get("z") or q.get("act") or [""])[0]
    match = re.fullmatch(r"/(music/playlist/|audio_playlist|audio_?|music/track/)" + ID +
                         r"(?:_([a-zA-Z0-9-]{1,128}))?", path)
    if not match:
        raise VKError("Нужна ссылка VK Музыки на запись или открытый плейлист с числовым ID")
    kind, owner, number, key = match.groups()
    return "playlist" in kind, owner, number, key or ""


def row_data(row):
    if not isinstance(row, list) or len(row) < 6:
        return None
    ident = f"{row[1]}_{row[0]}"
    if not re.fullmatch(ID, ident) or not isinstance(row[3], str) or not row[3].strip():
        return None
    duration = row[5]
    if type(duration) is not int or duration <= 0:
        return None
    artist = row[4] if isinstance(row[4], str) else ""
    link = row[2] if isinstance(row[2], str) else ""
    if len(row) > 12 and isinstance(row[12], str):
        try:
            streams = json.loads(row[12]).get("audio_streams") or []
            link = next((v["url"] for v in streams if isinstance(v, dict) and
                         v.get("type") == "mp3" and isinstance(v.get("url"), str)), link)
        except (ValueError, AttributeError, TypeError):
            pass
    return ident, html.unescape(row[3]), html.unescape(artist), duration, link


def parse_widget(page):
    name = re.search(r'data-(?:playlist-)?title="([^"]+)"', page)
    rows = []
    for value in re.findall(r'data-audio="([^"]+)"', page):
        try:
            item = row_data(json.loads(html.unescape(value)))
        except ValueError:
            continue
        if item:
            rows.append(item)
        if len(rows) == 100:
            break
    if not rows:
        raise VKError("VK не вернул записи. Проверьте, что плейлист открыт.")
    count = re.search(r'audio_pl_snippet__stats">\s*([0-9]+)', page)
    return (html.unescape(name[1]) if name else "Плейлист VK Музыки",
            rows, int(count[1]) if count else None)


def api_rows(token, owner, number, key, playlist):
    method = "audio.get" if playlist else "audio.getById"
    ident = f"{owner}_{number}"
    params = dict(v="5.199", access_token=token)
    if playlist:
        params.update(owner_id=owner, album_id=number, count=100)
        if key:
            params["access_key"] = key
    else:
        params["audios"] = ident + ("_" + key if key else "")
    with requests.post("https://api.vk.com/method/" + method, data=params,
                       timeout=(5, 12), allow_redirects=False) as r:
        r.raise_for_status()
        data = r.json()
    items = data.get("response") if isinstance(data, dict) else None
    count = None
    if isinstance(items, dict):
        count = items.get("count")
        items = items.get("items")
    rows = []
    if isinstance(items, list):
        for v in items[:100]:
            if isinstance(v, dict):
                item = row_data([v.get(k) for k in ("id", "owner_id", "url", "title", "artist", "duration")])
                if item and (playlist or item[0] == ident):
                    rows.append(item)
    return rows, count if type(count) is int else None


@lru_cache(maxsize=16)
def fetch(playlist, owner, number, key, minute):
    token = os.getenv("VK_MUSIC_TOKEN", "").strip()
    if not playlist:
        if not token:
            raise VKError("Для отдельного трека нужен доступ к аудио VK API. Пришлите открытый плейлист VK.")
        rows, _ = api_rows(token, owner, number, key, False)
        if not rows:
            raise VKError("VK API не вернул трек. Проверьте доступ к аудио или пришлите открытый плейлист.")
        return None, rows[:1], None

    with requests.get("https://vk.ru/widget_playlist.php", headers=HEADERS,
                      params=dict(oid=owner, pid=number, hash=key),
                      timeout=(5, 12), allow_redirects=False) as r:
        r.raise_for_status()
        name, rows, total = parse_widget(r.text)
    if token and (not total or total > len(rows)):
        try:
            more, count = api_rows(token, owner, number, key, True)
        except (requests.RequestException, json.JSONDecodeError):
            return name, rows, total
        if len(more) > len(rows):
            links = {item[0]: item[-1] for item in rows}
            rows = [(*item[:-1], links.get(item[0]) or item[-1]) for item in more]
            total = total or count
    return name, rows, total


def resolve(url):
    try:
        return fetch(*parse(url), int(time.monotonic() // 60))
    except (requests.RequestException, json.JSONDecodeError) as exc:
        raise VKError("Не удалось получить данные VK Музыки") from exc


def mp3_url(url, origin):
    _, owner, number, _ = parse(url)
    for ident, _, _, _, link in resolve(origin or url)[1]:
        if ident == f"{owner}_{number}":
            p = urlparse(link)
            if (p.scheme == "https" and p.netloc == p.hostname and
                    (p.hostname or "").endswith((".okcdn.ru", ".vkuseraudio.net", ".vkuseraudio.ru", ".userapi.com"))
                    and "audio_api_unavailable" not in link and ".m3u8" not in p.path):
                return link
    raise VKError("VK не предоставил прямой MP3")
