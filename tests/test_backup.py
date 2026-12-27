import json
from unittest.mock import Mock

import pytest

import backup
from usage_stats import Usage, now


def test_scheduled_backup(tmp_path, monkeypatch):
    day = now().date().isoformat()
    report = dict(today=day, failed=False, days={})
    monkeypatch.setattr(backup, "fetch", lambda: json.dumps(report))
    status = tmp_path / "last-run.json"
    backup.run(tmp_path)
    assert json.loads(status.read_bytes())["status"] == "empty"
    report["days"] = {day: {"ping": 1}}
    backup.run(tmp_path)
    path = tmp_path / json.loads(status.read_bytes())["file"]
    restored = Usage(path)
    restored.load()
    assert restored.days == report["days"]
    original = path.read_bytes()
    for bad in [{}, {day: {"private": 1}}, {day: {"ping": False}}]:
        report["days"] = bad
        with pytest.raises(ValueError):
            backup.run(tmp_path)
        assert path.read_bytes() == original
        assert json.loads(status.read_bytes())["status"] == "failed"


def test_fetch_uses_panel_tunnel(monkeypatch):
    ssh = Mock(return_value=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
    monkeypatch.setattr(backup.subprocess, "check_output", ssh)
    assert backup.fetch() == b"{}"
    assert ssh.call_args.args[0][-3:] == ["-W", "127.0.0.1:8768", "maxvol-panel"]
    assert b"Host: 127.0.0.1:8768" in ssh.call_args.kwargs["input"]
    ssh.return_value = b"HTTP/1.1 503 Service Unavailable\r\n\r\n"
    with pytest.raises(RuntimeError):
        backup.fetch()
