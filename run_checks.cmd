@echo off
chcp 65001 >nul
rem 本地回归检查：先运行功能测试，再运行 Ruff 静态检查。
cd /d "%~dp0"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
"%PYTHON%" -m pytest -q
"%PYTHON%" -m ruff check repoguard tests
pause
