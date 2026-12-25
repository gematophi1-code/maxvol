"""Fetch only validated daily totals over the existing SSH profile."""
from datetime import date
import json
from pathlib import Path
import subprocess

from usage_stats import KEYS


def save(raw, folder):
    report = json.loads(raw)
    days = report["days"]
    day = date.fromisoformat(report["today"])
    if report["failed"] is not False or not isinstance(days, dict) or not days:
        raise ValueError("Нет исправной статистики")
    for key, values in days.items():
        if date.fromisoformat(key).isoformat() != key or not isinstance(values, dict):
            raise ValueError("Неверная дата или формат")
        if any(k not in KEYS or type(v) is not int or v < 0 for k, v in values.items()):
            raise ValueError("Неизвестный показатель")
    folder.mkdir(exist_ok=True, mode=0o700)
    path = folder / f"usage-{day}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(days), encoding="utf-8")
    tmp.replace(path)
    return path


if __name__ == "__main__":
    data = subprocess.check_output([
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "maxvol",
        "curl -fsS --max-time 10 http://127.0.0.1:8768/api/usage"
    ], timeout=30)
    print(save(data, Path(__file__).resolve().parent / "backups"))
