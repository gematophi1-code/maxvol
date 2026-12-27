@echo off
cd /d "%~dp0"
title MAXVOL DEV
".\venv\Scripts\python.exe" -X utf8 dev.py %*
if errorlevel 1 pause
