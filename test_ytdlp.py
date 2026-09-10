import yt_dlp

YDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
}

def resolve(url: str) -> dict:
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(url, download=False)
        return info

if __name__ == "__main__":
    link = input("Ссылка на трек: ")
    try:
        info = resolve(link)
    except yt_dlp.utils.DownloadError as e:
        print(f"Не удалось получить трек: {e}")
    else:
        print("Название:", info.get("title"))
        print("Длительность (сек):", info.get("duration"))
        print("Прямая ссылка на поток:", info.get("url"))