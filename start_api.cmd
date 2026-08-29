@echo off
cd /d "%~dp0"
title RepoGuard Local Web Console
set "APP_HOST=127.0.0.1"
set "APP_PORT=8020"
echo Starting RepoGuard. The browser will open the actual available local port.
echo Keep this window open while using the web page.
echo Close this window or press Ctrl+C to stop RepoGuard.
echo.
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
"%PYTHON%" -m repoguard.launch
if errorlevel 1 (
  echo.
  echo Startup failed. Run setup.cmd first, then try again.
  pause
) else (
  echo Browser request sent successfully.
  ping -n 3 127.0.0.1 >nul
)
