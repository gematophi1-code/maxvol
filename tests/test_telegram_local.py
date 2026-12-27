from unittest.mock import AsyncMock, MagicMock

import pytest

import launcher
from telegram_panel import TelegramPanel
from test_telegram_panel import event


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    supervisor = launcher.Supervisor(local_config={"TELEGRAM_OWNER_ID":"123", "TELEGRAM_BOT_TOKEN":"test"})
    supervisor.port = 8765
    supervisor.read = AsyncMock(return_value=None)
    supervisor.ops.telegram = AsyncMock(return_value=True)
    supervisor.compose = AsyncMock()
    return TelegramPanel(supervisor.ops)


async def test_local_menu(local):
    await local.handle(event("/start"))
    payload = local.ops.telegram.await_args.args[1]
    actions = [item["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for item in row]
    assert "launch" in actions and "restart" in actions and "stop" in actions
    assert "update" not in actions and "rollback" not in actions
    for cmd in ("update", "build", "rollback", "v1.2.3", "/update v1.2.3"):
        await local.handle(event(cmd))
        assert not local.pending
    local.panel.compose.assert_not_awaited()


async def test_local_process_lifecycle(local, tmp_path):
    (tmp_path / "bot.py").write_text(
        "import sys, os\nassert 'TELEGRAM_BOT_TOKEN' not in os.environ\n"
        "assert sys.stdin.readline().strip() == 'stop'\nopen('stops','a').write('x')\n")
    panel = local.panel
    panel.read.side_effect = lambda: (dict(ready=True, guilds=1, voice=0, playing=0, queued=0, errors=0)
                                      if panel.running() else None)
    try:
        for action in ("launch", "restart", "stop"):
            await local.handle(event(action))
            yes = "yes:" + local.pending[0]
            await local.handle(event(yes, uid=555))
            assert local.pending
            await local.handle(event(yes))
            await local.job
            assert panel.running() == (action != "stop")
        assert (tmp_path / "stops").read_text() == "xx"
        assert not panel.compose.called
    finally:
        await panel.stop()


async def test_local_watch_and_external_process(local):
    panel = local.panel
    panel.local_command = AsyncMock()
    panel.read.return_value = {"ready": True}
    for cmd in ("launch", "restart", "stop"):
        await local.handle(event(cmd))
        assert not local.pending
    panel.read.return_value = None
    for _ in range(4):
        await local.ops.check()
    panel.local_command.assert_not_called()
    panel.proc = MagicMock(returncode=None)
    for _ in range(5):
        await local.ops.check()
    panel.local_command.assert_awaited_once_with("restart")


async def test_local_disabled_by_default():
    assert launcher.Supervisor().ops is None
