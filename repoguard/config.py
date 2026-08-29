"""集中读取环境变量并计算项目受控目录。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if load_dotenv:
    load_dotenv(PROJECT_ROOT / ".env", override=False)


@dataclass(frozen=True, slots=True)
class Settings:
    """全项目共享的不可变配置快照。"""

    project_root: Path = PROJECT_ROOT
    data_dir: Path = PROJECT_ROOT / "data"
    runs_dir: Path = PROJECT_ROOT / "data" / "runs"
    worktrees_dir: Path = PROJECT_ROOT / "data" / "worktrees"
    memory_dir: Path = PROJECT_ROOT / "data" / "memory"
    benchmarks_dir: Path = PROJECT_ROOT / "data" / "benchmarks"
    coding_sessions_dir: Path = PROJECT_ROOT / "data" / "coding_sessions"
    skills_dir: Path = PROJECT_ROOT / "skills"
    app_host: str = os.getenv("APP_HOST", "127.0.0.1")
    app_port: int = int(os.getenv("APP_PORT", "8020"))
    command_timeout_seconds: int = int(os.getenv("COMMAND_TIMEOUT_SECONDS", "180"))
    max_file_bytes: int = int(os.getenv("MAX_FILE_BYTES", "1000000"))


settings = Settings()
# 启动时只创建 RepoGuard 自己管理的目录，不触碰待审查仓库。
for directory in (
    settings.runs_dir,
    settings.worktrees_dir,
    settings.memory_dir,
    settings.benchmarks_dir,
    settings.coding_sessions_dir,
):
    directory.mkdir(parents=True, exist_ok=True)
