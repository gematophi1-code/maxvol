from datetime import datetime, timezone
from io import BytesIO
import zipfile

import pytest
from pyrage import encrypt, x25519

import full_backup as client
import restore_maxvol as restore
import snapshot_vps as server


def test_recovery_roundtrip(tmp_path, monkeypatch):
    stamp = datetime(2026, 12, 27, tzinfo=timezone.utc)
    root = tmp_path / "host"
    root.mkdir()
    for name in server.HOST + ["unknown-secret"]:
        (root / name).write_bytes(b"example = 1")
    monkeypatch.setattr(server, "ROOT", root)
    monkeypatch.setattr(server, "docker", lambda cmd, *args:
                        b"sha256:" + b"a"*64 if cmd == "inspect" else b"container")
    monkeypatch.setattr(server, "read_container", lambda cid, name:
                        b"{}" if name.startswith("logs/") else b"example = 2")
    plain = server.bundle(stamp)
    key = x25519.Identity.generate()
    ciphertext = encrypt(plain, [key.to_public()])

    def transport(data):
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("maxvol-2026-12-27.zip.age", data)
        return buf.getvalue()

    date, filename = client.sync(tmp_path, transport(ciphertext), key)
    assert date == stamp
    with pytest.raises(Exception):
        client.sync(tmp_path, transport(ciphertext[:-10]), key)
    assert (tmp_path / filename).read_bytes() == ciphertext
    _, raw = client.verify(ciphertext, key)
    restore.verify(raw)
    ns = {"__name__": "test"}
    exec(restore.STAGE, ns)
    dest = tmp_path / "restored"
    ns["stage"](raw, dest, None)
    assert (dest / "bot.py").read_bytes() == b"example = 1"
    assert (dest / ".runtime/bot.py").read_bytes() == b"example = 2"
    assert (dest / ".state/queues.json").read_bytes() == b"{}"
    assert not (dest / "unknown-secret").exists()
    with pytest.raises(FileExistsError):
        ns["stage"](raw, dest, None)
