@echo off
chcp 65001 >nul
rem 一次性命令行 Demo：重建缺陷仓库，完成审查、审批、隔离修复和验证后退出。
cd /d "%~dp0"
set "PYTHON=python"
if exist ".venv\Scripts\python.exe" set "PYTHON=.venv\Scripts\python.exe"
"%PYTHON%" -m repoguard.cli demo
echo.
echo This was a one-time command-line demo.
echo For the visual interface, double-click start_api.cmd.
echo Pressing any key below will close this finished demo window.
pause
