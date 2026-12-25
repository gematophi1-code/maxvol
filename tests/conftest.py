import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Тесты не должны подключаться к Discord и не должны видеть настоящий токен.
os.environ["DISCORD_TOKEN"] = "test-token"
os.environ.setdefault("FFMPEG_PATH", "ffmpeg")
os.environ["YANDEX_MUSIC_TOKEN"] = ""
os.environ["VK_MUSIC_TOKEN"] = ""

# Изолируем тесты от сохранённой сессии панели.
import pytest


@pytest.fixture(autouse=True)
def isolate_youtube(monkeypatch, tmp_path_factory):
    import youtube_session
    monkeypatch.setattr(youtube_session, "SESSION", tmp_path_factory.getbasetemp() / "empty-session.txt")
