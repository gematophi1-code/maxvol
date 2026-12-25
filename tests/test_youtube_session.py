import pytest
import yt_dlp
from aiohttp.test_utils import TestClient, TestServer
from unittest.mock import AsyncMock, MagicMock

import audio
import launcher
import youtube_session as yt

VALID = (b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tsynthetic\n"
         b"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tplaceholder\n")
HEADERS = {"Host": launcher.ADDRESS.split("//")[1], "Origin": launcher.ADDRESS, "X-Maxvol": "local"}


@pytest.mark.asyncio
@pytest.mark.parametrize("server", [True, False])
async def test_manage_session(server, monkeypatch, tmp_path):
    monkeypatch.setattr(yt, "SESSION", tmp_path / "private/shared/session.txt")
    monkeypatch.delenv("YTDLP_COOKIES", raising=False)
    check = AsyncMock(return_value="ok")
    monkeypatch.setattr(launcher.Supervisor, "probe_youtube", check)
    async with TestClient(TestServer(launcher.create_app(server))) as client:
        url = "/api/youtube/"
        assert (await client.post(url+"upload", headers={**HEADERS, "Origin":"https://example.org"}, data=VALID)).status == 403
        assert (await client.get(url+"upload", headers=HEADERS)).status == 405
        assert (await client.post(url+"upload", headers=HEADERS, data=b"x"*(yt.LIMIT+1))).status == 413
        assert not yt.SESSION.exists()
        response = await client.post(url+"upload", headers=HEADERS, data=VALID)
        assert await response.json() == {"state":"saved", "result":None}
        assert "synthetic" not in await (await client.get("/api/status", headers=HEADERS)).text()
        for bad in (VALID.replace(b"\t0\t", b"\t1\t"), VALID + VALID.replace(b"youtube", b"example"), b"broken"):
            response = await client.post(url+"upload", headers=HEADERS, data=bad)
            assert response.status == 400 and "synthetic" not in await response.text()
            assert yt.SESSION.read_bytes() == VALID.replace(b"#HttpOnly_", b"")
        response = await client.post(url+"check", headers=HEADERS)
        assert (await response.json())["result"] == "ok"
        check.assert_awaited_once()
        with yt_dlp.YoutubeDL(audio._base_opts()) as reader:
            assert len(reader.cookiejar) == 2
            await client.post(url+"upload", headers=HEADERS, data=VALID.replace(b"synthetic", b"changed"))
        assert "changed" in audio._base_opts()["cookiefile"].read()
        with yt_dlp.YoutubeDL(audio._base_opts()) as reader:
            assert len(reader.cookiejar) == 2
            await client.post(url+"delete", headers=HEADERS)
        assert not yt.SESSION.exists()
        assert "cookiefile" not in audio._base_opts()


def test_session_check(monkeypatch, tmp_path):
    monkeypatch.setattr(yt, "SESSION", tmp_path / "private/shared/session.txt")
    yt.install(VALID, False)
    factory = MagicMock()
    monkeypatch.setattr(yt_dlp, "YoutubeDL", factory)
    reader = factory.return_value.__enter__.return_value
    response = reader.urlopen.return_value.__enter__.return_value
    response.read.return_value = b'{"LOGGED_IN": false}'
    assert yt.probe() == "anonymous"
    reader.extract_info.assert_not_called()
    response.read.return_value = b'{"LOGGED_IN":true}'
    reader.extract_info.return_value = {"formats":[{"acodec":"opus"}]}
    assert yt.probe() == "ok"
    reader.extract_info.side_effect = RuntimeError()
    assert yt.probe() == "limited"


async def test_auto_check(monkeypatch, tmp_path):
    import asyncio
    import time
    monkeypatch.setattr(yt, "SESSION", tmp_path / "private/shared/session.txt")
    supervisor = launcher.Supervisor()
    supervisor.probe_youtube = AsyncMock(side_effect=["anonymous", "unknown", "anonymous", "limited"])
    yt.install(VALID, False)
    watcher = asyncio.create_task(supervisor.watch_youtube())
    try:
        for _ in range(65):
            await asyncio.sleep(.1)
            if supervisor.checked:
                break
        assert supervisor.check_result == "anonymous"
        assert 115 < supervisor.next_check - time.monotonic() <= 120
        assert supervisor.youtube_status()[1]["warning"] is None
        await supervisor.check_session()
        assert supervisor.youtube_status()[1]["warning"] is None
        await supervisor.check_session()
        assert supervisor.youtube_status()[1]["warning"] == "anonymous"
        await supervisor.check_session()
        assert supervisor.youtube_status()[1]["warning"] is None
        assert 3595 < supervisor.next_check - time.monotonic() <= 3600
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher


def test_expiry_reminder(monkeypatch, tmp_path):
    import time
    monkeypatch.setattr(yt, "SESSION", tmp_path / "private/shared/session.txt")
    supervisor = launcher.Supervisor()
    assert supervisor.youtube_status()[1]["warning"] is None
    now = int(time.time())
    yt.install(VALID.replace(b"\t0\t", f"\t{now+3600}\t".encode()), False)
    assert supervisor.youtube_status()[1]["warning"] == "soon"
    monkeypatch.setattr(yt.time, "time", lambda: now+3601)
    assert supervisor.youtube_status()[1]["warning"] == "expired"
    yt.SESSION.unlink()
    assert supervisor.youtube_status()[1]["warning"] is None
