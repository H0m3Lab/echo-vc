@echo off
rem Echo-VC GPU worker - started at boot by the "Echo-VC Worker" scheduled task.
rem C:\Echo-VC\worker.env (not in git) holds ECHO_VC_URL=... and ECHO_VC_WORKER_TOKEN=...
rem Only lines that start with ECHO_VC_<A-Z, 0-9, _>= are used (findstr picks them; nothing is echoed or re-parsed).
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /r /b /c:"ECHO_VC_[A-Z0-9_]*=" "C:\Echo-VC\worker.env"`) do set "%%a=%%b"
set ECHO_VC_ROOT=C:\Echo-VC
cd /d C:\Echo-VC\worker
rem -E: ignore PYTHON* variables, -s: no per-user site-packages
C:\Echo-VC\venv-tts\Scripts\python.exe -E -s -u worker.py >> C:\Echo-VC\worker.log 2>&1
