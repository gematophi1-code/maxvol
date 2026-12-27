from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot
import dev


def test_dev_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "production")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "production")
    monkeypatch.setenv("YTDLP_COOKIES", "production")
    env = dev.environment("test", "1", "2")
    assert "production" not in env.values()
    assert env["MONITOR_PORT"] == "8775"
    dev.prepare(tmp_path)
    assert (tmp_path / "bot.py").exists()
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / ".panel.env").exists()


def test_dev_only():
    app = dict(id="1", owner=dict(id="2"), name="MAXVOL DEV")
    assert dev.validate(app) == ("1", "2")
    for changes in (dict(name="MAXVOL"), dict(team={"id":"3"}), dict(owner={})):
        with pytest.raises(ValueError):
            dev.validate({**app, **changes})


async def test_dev_owner(monkeypatch):
    monkeypatch.setattr(bot, "DEV", True)
    monkeypatch.setenv("MAXVOL_DEV_OWNER", "2")
    user = SimpleNamespace(id=1)
    interaction = SimpleNamespace(user=user, response=AsyncMock())
    assert not await bot.dev_access(interaction)
    user.id = 2
    assert await bot.dev_access(interaction)
