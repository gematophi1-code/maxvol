import asyncio
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from monitor import snapshot
from telegram_panel import TelegramPanel, MENU
from usage_stats import MSK, now
from vps import Operations


def event(key, uid=123, chat=123, kind="private"):
    sender = dict(id=uid, is_bot=False)
    message = {"chat": dict(id=chat, type=kind)}
    if key.startswith("/") or key.startswith("v"):
        message.update({"from": sender, "text": key})
        return {"message": message}
    return {"callback_query": {"from": sender, "message": message, "data": key, "id": "q"}}


@pytest.fixture
def remote(tmp_path):
    (tmp_path / ".panel.env").write_text(
        "TELEGRAM_BOT_TOKEN=testvalue\nTELEGRAM_OWNER_ID=123\nTELEGRAM_CHAT_ID=456")
    panel = SimpleNamespace(lock=asyncio.Lock(), compose=AsyncMock(), read=AsyncMock(return_value=None),
                            read_usage=AsyncMock(return_value=None))
    ops = Operations(panel, tmp_path)
    ops.telegram = AsyncMock(return_value=True)
    ops.inspect = AsyncMock(return_value=("cid", "image", "running", "healthy"))
    ops.image_id = AsyncMock(return_value="old")
    ops.label = AsyncMock(return_value="v1.0.0")
    return TelegramPanel(ops)


def test_config(remote, tmp_path):
    assert remote.ops.chat == "123"
    assert "testvalue" not in str(remote.ops.status()) and "123" not in str(remote.ops.status())
    for line in ["", "TELEGRAM_OWNER_ID=-100", "TELEGRAM_OWNER_ID=0", "TELEGRAM_OWNER_ID=me"]:
        (tmp_path / ".panel.env").write_text("TELEGRAM_BOT_TOKEN=test\nTELEGRAM_CHAT_ID=456\n" + line)
        ops = Operations(None, tmp_path)
        assert not ops.owner and not ops.status()["control"]
        if line:
            assert not ops.chat


@pytest.mark.parametrize("key", ["/start", "/backup", "/status", "restart", "logs", "rollback", "build"])
async def test_reject_others(remote, key):
    for update in (event(key, uid=456), event(key, chat=456), event(key, kind="group"),
                   event(key, uid=456, chat=456), {"edited_message": event("/restart")["message"]}):
        await remote.handle(update)
    remote.ops.telegram.assert_not_called()
    remote.ops.inspect.assert_not_called()
    remote.panel.compose.assert_not_called()
    remote.panel.read_usage.assert_not_called()


async def test_menu(remote):
    await remote.handle(event("/start"))
    payload = remote.ops.telegram.await_args.args[1]
    assert payload["chat_id"] == "123" and payload["reply_markup"]["inline_keyboard"] == MENU


@pytest.mark.parametrize("key,expected", [
    ("restart", ("restart", "")), ("/rollback", ("rollback", "")),
    ("build", ("update", "")), ("/update v1.2.3", ("update", "v1.2.3")),
    ("v2.0.0", ("update", "v2.0.0"))])
async def test_one_time_confirmation(remote, key, expected):
    await remote.handle(event(key))
    yes = remote.ops.telegram.await_args.args[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    await remote.handle(event(yes, uid=456))
    await remote.handle(event("yes:invalid"))
    remote.panel.compose.assert_not_called()
    await remote.handle(event(yes))
    await remote.job
    await remote.handle(event(yes))
    remote.panel.compose.assert_awaited_once_with(*expected)


async def test_expiry_cancel_and_changed_container(remote):
    for action in ["expired", "cancel", "replaced", "busy"]:
        remote.ops.inspect.return_value = ("cid", "image", "running", "healthy")
        await remote.handle(event("restart"))
        yes = "yes:" + remote.pending[0]
        if action == "expired":
            remote.pending = (remote.pending[0], 0, *remote.pending[2:])
        if action == "cancel":
            await remote.handle(event("cancel"))
        if action == "replaced":
            remote.ops.inspect.return_value = ("other", "image", "running", "healthy")
        if action == "busy":
            await remote.panel.lock.acquire()
        await remote.handle(event(yes))
        if remote.job:
            await remote.job
    remote.panel.compose.assert_not_called()


async def test_invalid_update(remote):
    for key in ["update", "/update private/other:latest", "/update v1.2.3;exit", "/yes:fake"]:
        await remote.handle(event(key))
    assert remote.pending is None
    remote.ops.inspect.assert_not_called()


async def test_private_status_and_logs(remote):
    remote.panel.read.return_value = dict(ready=True, guilds=4, playing=2, voice=3, listeners=5,
        queued=9, errors=1, events=[dict(level="error", title="private title", message="FFmpeg · OSError",
        time="2026-01-01T10:00:00+00:00")])
    await remote.handle(event("/status"))
    assert "Слушателей · 5" in remote.ops.telegram.await_args.args[1]["text"]
    await remote.handle(event("/logs"))
    message = remote.ops.telegram.await_args.args[1]["text"]
    assert "FFmpeg" in message and "13:00" in message and "private" not in message


def test_listener_counts():
    def member(bot=False, deaf=False, self_deaf=False):
        return SimpleNamespace(bot=bot, voice=SimpleNamespace(deaf=deaf, self_deaf=self_deaf))
    channel = SimpleNamespace(members=[member(), member(True), member(deaf=True), member(self_deaf=True)])
    client = SimpleNamespace(channel=channel, is_playing=lambda: True, is_paused=lambda: False)
    bot = SimpleNamespace(voice_clients=[client], latency=.1, is_ready=lambda: True)
    assert snapshot(bot, {}, {})["listeners"] == 1
    client.is_playing = lambda: False
    assert snapshot(bot, {}, {})["listeners"] == 0


async def test_daily_and_backup(remote):
    today = now().date().isoformat()
    days = {"2025-01-01": {"starts": 22}, today: {"starts": 37}}
    remote.panel.read_usage.return_value = dict(today=today, days=days, failed=False)
    await remote.handle(event("/stats"))
    assert "37" in remote.ops.telegram.await_args.args[1]["text"]
    remote.ops.telegram.reset_mock()
    await remote.report_if_due(datetime(2025, 1, 2, 8, 59, tzinfo=MSK))
    remote.ops.telegram.assert_not_called()
    stamp = datetime(2025, 1, 2, 9, 0, tzinfo=MSK)
    await remote.report_if_due(stamp)
    await TelegramPanel(remote.ops).report_if_due(stamp)
    remote.ops.telegram.assert_awaited_once()
    assert "22" in remote.ops.telegram.await_args.args[1]["text"]
    await remote.handle(event("/backup"))
    method, form = remote.ops.telegram.await_args.args
    assert method == "sendDocument"
    assert json.loads(form._fields[-1][2]) == days
    days[today]["private"] = 1
    await remote.handle(event("/backup"))
    assert remote.ops.telegram.await_args.args[0] == "sendMessage"


async def test_bot_api_loop(remote):
    # Exercise polling and responses without contacting Telegram.
    client = remote.panel.client = MagicMock()
    del remote.ops.telegram
    incoming, outgoing = MagicMock(), MagicMock()
    for context, result in [(incoming, [dict(update_id=22, **event("/menu"))]),
                            (outgoing, {"message_id": 10})]:
        response = context.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(return_value={"ok": True, "result": result})
    client.post.side_effect = [incoming, outgoing, asyncio.CancelledError]
    with pytest.raises(asyncio.CancelledError):
        await remote.poll()
    first, menu, second = client.post.call_args_list
    assert first.args[0].endswith("/getUpdates") and not first.kwargs["allow_redirects"]
    assert menu.args[0].endswith("/sendMessage")
    assert menu.kwargs["json"]["chat_id"] == "123"
    assert second.kwargs["json"]["offset"] == 23


async def test_poll_offset(remote):
    remote.ops.telegram.side_effect = [[dict(update_id=88, **event("/status", uid=456))], asyncio.CancelledError]
    with pytest.raises(asyncio.CancelledError):
        await remote.poll()
    assert remote.ops.telegram.await_args.args[1]["offset"] == 89


async def test_select_release_and_schedule(remote):
    remote.ops.releases = {"v1.1.0": {"notes": "New feature"}}
    await remote.handle(event("pick:v1.1.0"))
    assert "New feature" in remote.ops.telegram.await_args.args[1]["text"]
    await remote.handle(event("later:v1.1.0"))
    remote.panel.compose.assert_not_awaited()
    await remote.handle(event("yes:" + remote.pending[0]))
    await remote.job
    remote.panel.compose.assert_awaited_once_with("schedule", "v1.1.0")
