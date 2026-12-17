@echo off
setlocal
set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo Virtuelle Umgebung nicht gefunden unter "%PY%".
    exit /b 1
)

"%PY%" "%ROOT%run_server.py" %*
