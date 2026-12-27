import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

from aiohttp.test_utils import TestClient, TestServer

from monitor import Monitor, snapshot


async def test_panel_and_private_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MONITOR_PORT", "0")
    m = Monitor()
    client = Mock()
    client.channel.members = []
    client.is_playing.return_value = True
    client.is_paused.return_value = False
    bot = SimpleNamespace(voice_clients=[client], latency=float("nan"), is_ready=lambda: True)

    def state():
        return snapshot(bot, {123456789: ["private title"]}, {})

    await m.start(state)
    try:
        m.event("FFmpeg", OSError("private title https://private/123456789"))
        async with TestClient(TestServer(m.app(state))) as http:
            page = await http.get("/")
            assert page.status == 200 and "MAXVOL" in await page.text()
            response = await http.get("/api/status")
            data = await response.json()
            assert data["ping"] is None and data["queued"] == data["playing"] == 1
            assert data["errors"] == 1
            assert (await http.post("/api/status")).status == 405
    finally:
        await m.close()
    log = (tmp_path / "logs/monitor.jsonl").read_text(encoding="utf-8")
    assert json.loads(log)["message"].endswith("OSError")
    for text in [log, json.dumps(data)]:
        assert "123456789" not in text and "private" not in text


async def test_history_and_download(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads/a").write_bytes(bytes(1048576))
    m = Monitor()
    task = asyncio.create_task(m.sample(lambda: {"playing": 2}))
    try:
        assert await m.download(str, 3) == "3"
        assert m.active == 0 and len(m.times) == 1
        for _ in range(100):
            if m.samples:
                break
            await asyncio.sleep(.01)
        assert m.samples[-1]["mb"] == 1
        assert m.samples[-1]["playing"] == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
