@echo off
cd /d "%~dp0"
rem start the dashboard only if it is not already running -- via pythonw,
rem fully hidden (no console window at all)
if exist "C:\Python314\pythonw.exe" (set "PYW=C:\Python314\pythonw.exe") else (set "PYW=pythonw")
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8637/api/state' -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }"
if errorlevel 1 (
  start "" "%PYW%" "%~dp0webapp.py"
  timeout /t 3 /nobreak >nul
)
start "" http://127.0.0.1:8637
