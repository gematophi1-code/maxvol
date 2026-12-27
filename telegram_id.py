"""Find the owner's ID through a new, dedicated bot before polling starts."""
from getpass import getpass
import re
import secrets
import sys

import requests


def extract_token(text):
    # Accept a token, a .env assignment or a single BotFather message.
    matches = set(re.findall(r"(?<![0-9])[0-9]+:[A-Za-z0-9_-]{20,}", text))
    return matches.pop() if len(matches) == 1 else None


def ask_token(title="MAXVOL · Telegram ID"):
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return console_token()
    try:
        window = tk.Tk()
    except tk.TclError:
        return console_token()
    window.title(title)
    frame = ttk.Frame(window, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Скопируйте токен из @BotFather и нажмите «Вставить».").pack(anchor="w")
    field = ttk.Entry(frame, show="*", width=55, exportselection=False)
    field.pack(fill="x", pady=(12, 4))
    hint = ttk.Label(frame, text="Токен не сохраняется на диске.")
    hint.pack(anchor="w", pady=(0, 12))
    token = None

    def paste():
        try:
            text = window.clipboard_get()
        except tk.TclError:
            hint.configure(text="В буфере нет текста. Скопируйте токен ещё раз.")
            return
        field.delete(0, "end")
        field.insert(0, extract_token(text) or text)
        field.icursor("end")
        field.focus_set()

    def accept(event=None):
        nonlocal token
        token = extract_token(field.get())
        if token:
            window.destroy()
        else:
            hint.configure(text="Нужен один полный токен, включая цифры перед двоеточием.")
            field.selection_range(0, "end")
            field.focus_set()

    ttk.Button(frame, text="Вставить", command=paste).pack(side="left")
    ttk.Button(frame, text="Продолжить", command=accept).pack(side="right")
    window.bind("<Return>", accept)
    window.bind("<Escape>", lambda event: window.destroy())
    field.focus_set()
    window.mainloop()
    return token


def console_token():
    while True:
        text = getpass("Вставьте токен правой кнопкой мыши и нажмите Enter (ввод скрыт) ")
        token = extract_token(text)
        if token:
            return token
        print("Токен не распознан. Повторите вставку или нажмите Ctrl+C для выхода.")


def identify(updates, phrase):
    owners = set()
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        sender = message.get("from", {})
        if (message.get("text") == phrase and "forward_origin" not in message
                and chat.get("type") == "private" and sender.get("is_bot") is False
                and sender.get("id") == chat.get("id") and chat.get("id")):
            owners.add(chat["id"])
    return owners.pop() if len(owners) == 1 else None


def main():
    if not sys.stdin.isatty():
        print("Запустите MAXVOL-Telegram-ID.cmd в отдельном окне.")
        return
    token = ask_token()
    if not token:
        return
    url = f"https://api.telegram.org/bot{token}/"
    try:
        with requests.Session() as session:
            session.trust_env = False
            def call(method):
                response = session.post(url + method, timeout=12, allow_redirects=False)
                if response.status_code in (401, 404):
                    raise PermissionError
                if response.status_code == 409:
                    raise ConnectionAbortedError
                if response.status_code != 200:
                    raise ValueError
                return response.json()["result"]

            name = call("getMe")["username"]
            phrase = "MAXVOL-" + secrets.token_hex(6)
            print(f"Откройте личный чат https://t.me/{name} и отправьте только эту строку:")
            print(phrase)
            input("После отправки нажмите Enter здесь. ")
            owner = identify(call("getUpdates"), phrase)
            if owner:
                print(f"Ваш Telegram ID — {owner}\nTELEGRAM_OWNER_ID={owner}")
            else:
                print("Сообщение не найдено. Повторите запуск до включения панели Telegram.")
    except PermissionError:
        print("Telegram отклонил токен. Скопируйте действующий токен из @BotFather.")
    except ConnectionAbortedError:
        print("Получению сообщений мешает другой обработчик бота или webhook.")
    except requests.RequestException:
        print("Не удалось подключиться к api.telegram.org. Проверьте соединение.")
    except (ValueError, KeyError, TypeError):
        print("Проверьте токен, доступ к Telegram и отсутствие другого обработчика бота.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("Отменено.")
