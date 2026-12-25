from aiohttp.test_utils import TestClient, TestServer

import launcher


async def test_supervisor(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setenv("MONITOR_PORT", "8765")
    (tmp_path / "bot.py").write_text(
        "import sys\nassert sys.stdin.readline().strip() == 'stop'\n"
        "open('stops', 'a').write('x')\n", encoding="utf-8")
    (tmp_path / "monitor.html").write_text('data-control="off"')
    async def offline(self):
        return None
    monkeypatch.setattr(launcher.Supervisor, "read", offline)
    headers = {"Host": "127.0.0.1:8766", "Origin": launcher.ADDRESS, "X-Maxvol": "local"}
    async with TestClient(TestServer(launcher.create_app())) as client:
        page = await client.get("/", headers=headers)
        assert 'data-control="on"' in await page.text()
        for action in ("start", "restart", "stop"):
            response = await client.post("/api/" + action, headers=headers)
            assert response.status == 200
            state = await (await client.get("/api/status", headers=headers)).json()
            assert state["owned"] == (action != "stop")
        assert (tmp_path / "stops").read_text() == "xx"
