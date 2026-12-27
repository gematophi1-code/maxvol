@echo off
cd /d "%~dp0"
title MAXVOL VPS
setlocal
set "MAXVOL_PROFILE=maxvol"
if exist "%USERPROFILE%\.ssh\maxvol_panel_ed25519" set "MAXVOL_PROFILE=maxvol-panel"
if exist ".\venv\Scripts\python.exe" (
    ".\venv\Scripts\python.exe" -u vps_tunnel.py
) else (
    echo Open http://127.0.0.1:8768 after SSH connects. Keep this window open.
    ssh -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -N -L 127.0.0.1:8768:127.0.0.1:8768 %MAXVOL_PROFILE%
)
if errorlevel 1 pause
