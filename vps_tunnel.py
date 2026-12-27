"""Open the local browser once the VPS panel responds over OpenSSH."""
import json
from http.client import HTTPException
from pathlib import Path
import subprocess
import time
import urllib.request
import webbrowser

URL = "http://127.0.0.1:8768/"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def available():
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with client.open(URL + "api/status", timeout=4) as response:
            data = json.load(response)
            return isinstance(data, dict) and data.get("server") is True
    except (OSError, ValueError, HTTPException):
        return False


def main():
    if available():
        webbrowser.open(URL)
        return 0
    key = Path.home() / ".ssh" / "maxvol_panel_ed25519"
    if key.is_file():
        profile = "maxvol-panel"
        print("MAXVOL · Вход по SSH-ключу")
    else:
        profile = "maxvol"
        print("MAXVOL · При запросе SSH введите пароль VPS и нажмите Enter. Ввод скрыт.")
    print("Для доступа к панели оставьте это окно открытым. Выход — Ctrl+C.")
    proc = subprocess.Popen(["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
                             "-o", "ServerAliveInterval=30", "-L",
                             "127.0.0.1:8768:127.0.0.1:8768", profile])
    try:
        attempts = 0
        while proc.poll() is None:
            time.sleep(1)
            if available() and proc.poll() is None:
                print("Панель доступна ·", URL)
                webbrowser.open(URL)
                break
            attempts += 1
            if attempts == 15:
                print("Пока нет ответа. Проверьте вход SSH и службу maxvol-panel.")
        return proc.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
