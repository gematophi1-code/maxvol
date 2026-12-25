@echo off
title MAXVOL VPS
echo Connect via SSH profile maxvol. Keep this window open.
echo Open http://127.0.0.1:8768 after SSH connects.
ssh -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -N -L 127.0.0.1:8768:127.0.0.1:8768 maxvol
if errorlevel 1 pause
