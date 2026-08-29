"""创建可重复的本地缺陷仓库，用于端到端演示和人工试用。"""

# ruff: noqa: S603, S607

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

from .config import settings


def create_demo_repository() -> Path:
    """从模板重建一个干净、有初始提交的缺陷 Git 仓库。"""

    template = settings.project_root / "examples" / "vulnerable_shop_template"
    target = (settings.data_dir / "demo_repo").resolve()
    try:
        target.relative_to(settings.data_dir.resolve())
    except ValueError as exc:
        raise RuntimeError("Demo target escaped the project data directory") from exc
    if target.exists():
        # 先让 Git 正确注销受控 Worktree，再删除示例仓库目录。
        _remove_managed_worktrees(target)
        shutil.rmtree(target, onerror=_remove_readonly)
    shutil.copytree(template, target)
    _run(["git", "init", "-q"], target)
    _run(["git", "config", "user.email", "repoguard@example.local"], target)
    _run(["git", "config", "user.name", "RepoGuard Demo"], target)
    _run(["git", "add", "."], target)
    _run(["git", "commit", "-q", "-m", "Create vulnerable demo"], target)
    return target


def current_demo_repository() -> Path | None:
    """若示例仓库已经准备好则返回路径，否则返回 None。"""

    target = (settings.data_dir / "demo_repo").resolve()
    return target if (target / ".git").exists() else None


def _remove_managed_worktrees(repository: Path) -> None:
    """仅移除位于 settings.worktrees_dir 下的示例 Worktree。"""

    result = subprocess.run(  # noqa: S603, S607 - fixed Git command
        ["git", "-C", str(repository), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if result.returncode != 0:
        return
    managed_root = settings.worktrees_dir.resolve()
    for line in result.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        candidate = Path(line.removeprefix("worktree ")).resolve()
        if candidate == repository:
            continue
        try:
            candidate.relative_to(managed_root)
        except ValueError:
            continue
        subprocess.run(  # noqa: S603, S607 - path is constrained to managed_root
            [
                "git",
                "-C",
                str(repository),
                "worktree",
                "remove",
                "--force",
                str(candidate),
            ],
            capture_output=True,
            shell=False,
        )


def _remove_readonly(function, path: str, _error) -> None:
    """Windows 删除只读 Git 文件时使用的受限回调。"""

    os.chmod(path, stat.S_IWRITE)
    function(path)


def _run(command: list[str], cwd: Path) -> None:
    """执行 Demo 内部固定命令并把失败转成 RuntimeError。"""

    result = subprocess.run(  # noqa: S603 - callers provide fixed internal commands only
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "Command failed")
