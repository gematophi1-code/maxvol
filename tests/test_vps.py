import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import backup
import launcher
import vps

OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64
HEADERS = {"Host": launcher.ADDRESS.split("//")[1], "Origin": launcher.ADDRESS, "X-Maxvol": "local"}


@pytest.fixture
def ops(tmp_path, monkeypatch):
    monkeypatch.setattr(vps.rc, "snapshot", AsyncMock())
    panel = SimpleNamespace(read=AsyncMock(return_value=None), client=MagicMock())
    item = vps.Operations(panel, tmp_path)
    item.docker = AsyncMock(return_value=vps.CURRENT)
    item.inspect = AsyncMock(return_value=("cid", OLD, "running", "unhealthy"))
    item.versions = AsyncMock()
    item.notify = AsyncMock()
    return item


async def test_hang_and_recovery(ops):
    for _ in range(2):
        await ops.check()
    ops.docker.assert_not_called()
    for _ in range(6):
        await ops.check()
    ops.docker.assert_awaited_once_with("restart", "-t", "30", "cid", timeout=75)
    ops.panel.read.return_value = {"ready": True, "resources": {"disk_free": 2}}
    for _ in range(3):
        await ops.check()
    assert not ops.failures
    assert ops.notify.await_count == 4
    assert ops.incidents == {"disk"}


@pytest.mark.parametrize("state,health,data", [
    ("exited", "unhealthy", None), ("running", "starting", None),
    ("running", "healthy", None), ("running", "unhealthy", {"ready": False}),
    ("restarting", "unhealthy", None)])
async def test_no_spurious_restart(ops, state, health, data):
    ops.inspect.return_value = ("cid", OLD, state, health)
    ops.panel.read.return_value = data
    for _ in range(6):
        await ops.check()
    ops.docker.assert_not_called()
    assert ops.notify.await_count <= 1


async def test_restart_budget_and_race(ops):
    for _ in range(15):
        ops.next_restart = 0
        await ops.check()
    assert ops.docker.await_count == 3
    assert "limit" in ops.incidents
    ops.restarts.clear()
    ops.inspect.side_effect = [ops.inspect.return_value, ("other", NEW, "running", "unhealthy")]
    await ops.check()
    assert ops.docker.await_count == 3


@pytest.mark.parametrize("action,version", [("rollback", ""), ("update", ""), ("update", "v1.2.3")])
async def test_switch_image(ops, action, version):
    ops.image_id = AsyncMock(return_value=NEW)
    ops.activate = AsyncMock()
    await ops.deploy(action, version)
    ops.activate.assert_awaited_once_with(NEW)
    ops.docker.assert_any_await("image", "tag", OLD, vps.RESCUE)
    ops.docker.assert_any_await("image", "tag", OLD, vps.PREVIOUS)
    if version:
        ops.docker.assert_any_await("pull", vps.REGISTRY + ":" + version, timeout=600)
    if action == "rollback":
        ops.image_id.assert_awaited_once_with(vps.PREVIOUS)


async def test_failed_release_returns_to_old_image(ops):
    ops.image_id = AsyncMock(return_value=NEW)
    ops.activate = AsyncMock(side_effect=[web.HTTPBadGateway(), None])
    with pytest.raises(web.HTTPBadGateway) as exc:
        await ops.deploy("update")
    assert "восстановлена" in exc.value.text
    assert ops.activate.await_args_list == [call(NEW), call(OLD)]
    assert call("image", "tag", OLD, vps.PREVIOUS) not in ops.docker.await_args_list


async def test_wait_for_actual_image_and_discord(ops, monkeypatch):
    monkeypatch.setattr(vps.asyncio, "sleep", AsyncMock())
    ops.panel.read.side_effect = [None, {"ready":False}, {"ready":True}, {"ready":True}]
    ops.inspect.side_effect = [("cid", OLD, "running", "healthy"), ("cid2", NEW, "running", "healthy")]
    await ops.activate(NEW)
    assert ops.panel.read.await_count == 4
    ops.docker.assert_any_await("image", "tag", NEW, vps.CURRENT)


async def test_preflight_failure_and_invalid_tag(ops):
    with pytest.raises(web.HTTPBadRequest):
        await ops.deploy("update", "other/image:latest")
    ops.docker.assert_not_called()
    ops.docker.side_effect = web.HTTPBadGateway()
    with pytest.raises(web.HTTPBadGateway):
        await ops.deploy("update")
    assert ops.docker.await_count == 1


async def test_telegram(tmp_path):
    (tmp_path / ".panel.env").write_text("TELEGRAM_BOT_TOKEN=synthetic\nTELEGRAM_CHAT_ID=12345678")
    panel = MagicMock()
    response = panel.client.post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(return_value={"ok":True})
    ops = vps.Operations(panel, tmp_path)
    assert await ops.notify("Проверка")
    assert panel.client.post.call_args.kwargs["allow_redirects"] is False
    panel.client.post.side_effect = OSError("synthetic")
    assert not await ops.notify("Проверка")
    assert "synthetic" not in str(ops.status()) and "12345678" not in str(ops.status())


@pytest.mark.parametrize("server", [True, False])
async def test_routes(server, monkeypatch):
    monkeypatch.setattr(vps.Operations, "watch", AsyncMock())
    execute = AsyncMock()
    monkeypatch.setattr(launcher.Supervisor, "compose", execute)
    async with TestClient(TestServer(launcher.create_app(server))) as client:
        for path in ["rollback", "telegram", "update?version=v1.0.0"]:
            denied = await client.post("/api/"+path, headers={**HEADERS, "Origin":"https://example.org"})
            assert denied.status == 403
            response = await client.post("/api/"+path, headers=HEADERS)
            assert response.status == (200 if server else 404)
        if server:
            execute.assert_awaited_with("update", "v1.0.0")
        else:
            execute.assert_not_called()


def test_offsite_backup(tmp_path):
    report = dict(today="2026-01-01", failed=False, days={"2026-01-01":{"play":1}})
    path = backup.save(json.dumps(report), tmp_path)
    report["days"]["2026-01-01"]["private"] = 1
    with pytest.raises(ValueError):
        backup.save(json.dumps(report), tmp_path)
    assert json.loads(path.read_text()) == {"2026-01-01":{"play":1}}


async def test_backup_failure_prevents_switch(ops):
    ops.activate = AsyncMock()
    ops.image_id = AsyncMock(return_value=NEW)
    vps.rc.snapshot.side_effect = web.HTTPServiceUnavailable()
    with pytest.raises(web.HTTPServiceUnavailable):
        await ops.deploy("update", "v1.0.0")
    ops.activate.assert_not_awaited()


async def test_deferred_rechecks_voice_after_backup(ops):
    ops.activate = AsyncMock()
    ops.image_id = AsyncMock(return_value=NEW)
    ops.scheduled = ("v1.1.0", ("cid", OLD))
    idle = {"ready": True, "voice": 0}
    busy = {"ready": True, "voice": 1}
    ops.panel.read.side_effect = [busy, idle, idle, busy, idle, idle, idle]
    await ops.deferred()
    vps.rc.snapshot.assert_not_awaited()
    await ops.deferred()
    ops.activate.assert_not_awaited()
    assert ops.scheduled
    await ops.deferred()
    ops.activate.assert_awaited_once_with(NEW)
    assert not ops.scheduled


def test_catalog():
    items = [{"tag_name": tag} for tag in ["v2.1.0", "v10.0.0", "v1.0.0-beta", "other"]]
    items.append({"tag_name":"v3.0.0", "draft":True})
    assert list(vps.rc.catalog(items, vps.VERSION)) == ["v10.0.0", "v2.1.0"]


def test_panel_staging(tmp_path):
    import release
    archive = tmp_path / "source.zip"
    release.build(archive)
    raw = archive.read_bytes()
    vps.rc.unpack(raw, tmp_path)
    (tmp_path / ".env").write_text("private")
    vps.rc.stage(tmp_path, raw)
    assert not (tmp_path / ".panel-next/.env").exists()
    assert (tmp_path / ".panel-next/rollback/launcher.py").is_file()
    assert (tmp_path / ".env").read_text() == "private"
