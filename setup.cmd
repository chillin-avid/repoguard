@echo off
chcp 65001 >nul
rem 项目主环境安装脚本：创建 .venv，安装 RepoGuard、测试工具和三套 Runtime 依赖。
rem 持续编程 Agent 复用主环境中的 OpenAI 客户端，网页搜索是可选工具。
cd /d "%~dp0"
rem 所有相对路径都以脚本所在项目根目录为基准。
if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
)
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -e ".[dev]"
".venv\Scripts\python.exe" -m pip install -r requirements-frameworks.txt
echo.
echo Core setup and three Runtime dependencies finished.
echo Optional HelloAgents 1.0 adapter:
echo ".venv\Scripts\python.exe" -m pip install -e ".[helloagents]"
echo Configure CODING_AGENT_* for coding mode; TAVILY_API_KEY only enables optional web search.
pause
