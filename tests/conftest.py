"""测试共享 Git Fixture。"""

from __future__ import annotations

# ruff: noqa: S603, S607
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def disable_real_agent_network_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通单元测试使用离线兜底；Agent 循环测试会显式注入 Fake 模型。"""

    monkeypatch.setenv("NATIVE_AGENT_ENABLED", "false")
    monkeypatch.setenv("LANGGRAPH_AGENT_ENABLED", "false")


def initialize_git_repository(root: Path) -> Path:
    """把已有测试文件初始化并提交为一个干净 Git 仓库。"""

    commands = [
        ["git", "init", "-q"],
        ["git", "config", "user.email", "tests@example.local"],
        ["git", "config", "user.name", "RepoGuard Tests"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "fixture"],
    ]
    for command in commands:
        subprocess.run(  # noqa: S603, S607 - fixed test fixture commands
            command,
            cwd=root,
            check=True,
            capture_output=True,
        )
    return root
