@echo off
cd /d "%~dp0"
title MAXVOL
".\venv\Scripts\python.exe" launcher.py
if errorlevel 1 pause
