"""Run an isolated copy of the current checkout with a personal Discord test app."""
import argparse
from getpass import getpass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import webbrowser

from dotenv import dotenv_values
import requests

from release import FILES, ROOT

DEV = ROOT / ".maxvol-dev"


def validate(app):
    owner = app.get("owner", {}).get("id", "")
    if (app.get("name") != "MAXVOL DEV" or app.get("team") or not owner.isdecimal()
            or not app.get("id", "").isdecimal()):
        raise ValueError("Нужно личное приложение с именем MAXVOL DEV.")
    return app["id"], owner


def settings(token):
    if not re.fullmatch(r"[A-Za-z0-9._-]{30,200}", token):
        raise ValueError("Скопируйте токен целиком.")
    try:
        response = requests.get("https://discord.com/api/v10/oauth2/applications/@me",
                                headers={"Authorization": "Bot " + token},
                                allow_redirects=False, timeout=12)
        if response.status_code != 200:
            raise ValueError(f"Discord ответил HTTP {response.status_code}. Проверьте токен DEV.")
        return validate(response.json())
    except requests.RequestException:
        raise ValueError("Не удалось проверить приложение в Discord.") from None


def ask_token():
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except ImportError:
        return getpass("Токен MAXVOL DEV (скрытый ввод): ").strip()
    root = tk.Tk()
    root.withdraw()
    try:
        value = simpledialog.askstring(
            "MAXVOL DEV · Первый запуск",
            "Discord Developer Portal → MAXVOL DEV → Bot → Reset Token\n"
            "Вставьте токен тестового бота через Ctrl+V.\n"
            "После проверки токен сохранится в .maxvol-dev/.env на этом ПК.",
            show="*", parent=root)
        if not value:
            raise SystemExit("Настройка отменена.")
        return value.strip()
    finally:
        root.destroy()


def prepare(folder):
    folder.mkdir(exist_ok=True, mode=0o700)
    for name in FILES:
        if name.endswith((".py", ".html")):
            shutil.copyfile(ROOT / name, folder / name)
    for name in ("logs", "downloads"):
        (folder / name).mkdir(exist_ok=True)


def environment(token, app_id, owner):
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA",
            "LOCALAPPDATA", "HOME", "PATHEXT", "COMSPEC", "SYSTEMDRIVE", "PROGRAMFILES"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    return dict(env, MAXVOL_DEV="1", MAXVOL_DEV_ID=app_id, MAXVOL_DEV_OWNER=owner,
                MONITOR_PORT="8775", DISCORD_TOKEN=token, PYTHONUTF8="1")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true")
    args = parser.parse_args()
    prepare(DEV)
    config = DEV / ".env"
    token = dotenv_values(config, interpolate=False).get("DISCORD_TOKEN")
    first = args.setup or not token
    if first:
        print("Discord Developer Portal → MAXVOL DEV → Bot → Reset Token.")
        token = ask_token()
    app_id, owner = settings(token)
    if first:
        config.write_text("DISCORD_TOKEN=" + token + "\n", encoding="ascii")
        invite = ("https://discord.com/oauth2/authorize?client_id=" + app_id
                  + "&scope=bot%20applications.commands&permissions=3165184")
        print("Выберите тестовый сервер:", invite)
        webbrowser.open(invite)
    print("MAXVOL DEV · http://127.0.0.1:8776 · После правок перезапустите это окно.")
    return subprocess.call([sys.executable, "-u", "launcher.py"], cwd=DEV,
                           env=environment(token, app_id, owner))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, EOFError, KeyboardInterrupt) as exc:
        sys.exit(str(exc) or "Запуск отменён.")
