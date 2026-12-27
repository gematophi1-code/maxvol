@echo off
cd /d "%~dp0"
title MAXVOL Telegram
".\venv\Scripts\python.exe" launcher.py --telegram
if errorlevel 1 pause
