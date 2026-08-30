"""Git 仓库访问与隔离 Worktree 安全边界。"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from .config import settings
from .models import ReviewScope


class WorkspaceError(RuntimeError):
    """仓库无效、路径越界或 Git 状态不满足安全要求。"""

    pass


def _run_git(root: Path, *args: str, timeout: int = 30) -> str:
    """执行固定的 Git 程序并统一处理编码、超时和错误。"""

    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(root), *args],  # noqa: S607 - fixed Git executable    拼起来 这是实际要执行的命令  "-C"先切换到指定仓库目录，再执行后面的 Git 命令  git -C C:/projects/my-project status
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise WorkspaceError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


class GitWorkspace:
    """封装只读仓库访问，并负责创建受控的隔离 Git Worktree。"""

    def __init__(self, repository: str | Path) -> None:
        """把用户输入路径归一化为真实 Git 顶层目录。"""

        requested = Path(repository).expanduser().resolve()
        if not requested.exists():
            raise WorkspaceError(f"Repository does not exist: {requested}")
        try:
            top = _run_git(requested, "rev-parse", "--show-toplevel")
        except WorkspaceError as exc:
            raise WorkspaceError(f"Not a Git repository: {requested}") from exc
        self.root = Path(top).resolve()

    @property
    def commit_sha(self) -> str:
        """当前 HEAD，用于阻止审查后代码变化导致补丁过期。"""

        return _run_git(self.root, "rev-parse", "HEAD")

    @property
    def branch(self) -> str:
        """当前分支名；detached HEAD 使用显式占位符。"""

        return _run_git(self.root, "branch", "--show-current") or "(detached)"

    @property
    def repository_id(self) -> str:
        """根据远程地址生成稳定且不直接暴露仓库信息的项目 ID。"""

        try:
            identity = _run_git(self.root, "config", "--get", "remote.origin.url")
        except WorkspaceError:
            identity = str(self.root).lower()
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]

    @property
    def is_clean(self) -> bool:
        """修复前要求原仓库没有未提交改动，避免混淆用户改动和 Agent 改动。"""

        return not _run_git(self.root, "status", "--porcelain=v1")

    def python_files(
        self,
        scope: ReviewScope,
        base_ref: str | None = None,
    ) -> list[Path]:
        """根据 ReviewScope 收集受 Git 跟踪且大小受限的 Python 文件。"""

        if scope == ReviewScope.all:
            output = _run_git(self.root, "ls-files", "--", "*.py")
        else:
            if base_ref:
                output = _run_git(
                    self.root,
                    "diff",
                    "--name-only",
                    "--diff-filter=ACMRT",
                    f"{base_ref}...HEAD",
                    "--",
                    "*.py",
                )
            else:
                output = _run_git(
                    self.root,
                    "diff",
                    "--name-only",
                    "--diff-filter=ACMRT",
                    "HEAD",
                    "--",
                    "*.py",
                )

        paths: list[Path] = []
        for relative in output.splitlines():
            relative = relative.strip()
            if not relative:
                continue
            path = self.safe_path(relative)
            if path.is_file() and path.stat().st_size <= settings.max_file_bytes:
                paths.append(path)
        return sorted(paths)

    def safe_path(self, relative: str | Path) -> Path:
        """把相对路径限制在仓库内，并拒绝路径穿越和符号链接。"""

        raw = self.root / relative
        cursor = self.root
        for part in Path(relative).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise WorkspaceError(f"Symbolic links are not read automatically: {relative}")
        candidate = raw.resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise WorkspaceError(f"Path escapes repository: {relative}") from exc
        return candidate

    def relative(self, path: Path) -> str:
        """把绝对路径转成跨平台、适合报告的 POSIX 相对路径。"""

        return path.resolve().relative_to(self.root).as_posix()

    def read_text(self, path: Path) -> str:
        """以 UTF-8 容错方式读取小文件，拒绝超出上限的输入。"""

        if path.stat().st_size > settings.max_file_bytes:
            raise WorkspaceError(f"File is too large: {self.relative(path)}")
        return path.read_text(encoding="utf-8", errors="replace")

    def create_isolated_worktree(
        self,
        destination: Path,
        expected_commit: str,
        *,
        require_clean: bool = True,
    ) -> Path:
        """在受控目录创建绑定审查提交的 detached Worktree。"""

        if self.commit_sha != expected_commit:
            raise WorkspaceError(
                "Repository HEAD changed after review; run a new review before applying fixes."
            )
        if require_clean and not self.is_clean:
            raise WorkspaceError(
                "Repository has uncommitted changes. Commit or stash them before approved fixes."
            )
        destination = destination.resolve()
        allowed_root = settings.worktrees_dir.resolve()
        try:
            destination.relative_to(allowed_root)
        except ValueError as exc:
            raise WorkspaceError(
                "Worktree destination is outside RepoGuard data directory"
            ) from exc
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise WorkspaceError(f"Worktree already exists: {destination}")
        _run_git(
            self.root,
            "worktree",
            "add",
            "--detach",
            str(destination),
            expected_commit,
            timeout=60,
        )

        return destination


def file_sha256(content: str) -> str:
    """计算代码内容哈希，用于 Finding 级别的过期检测。"""

    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def process_environment() -> dict[str, str]:
    """为工具子进程创建稳定的 UTF-8、无 pyc 输出环境。"""

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env
