"""隔离 Worktree 的补丁验证器。"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from .analyzers import (
    RUFF_BASELINE_SELECT,
    ProjectPolicyAnalyzer,
    RuffAnalyzer,
)
from .config import settings
from .models import CommandResult, ReviewFinding, ReviewScope, VerificationResult
from .workspace import GitWorkspace, process_environment

MAX_OUTPUT_CHARS = 12_000
PYTEST_IGNORED_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
}


def _policy_finding_key(finding: ReviewFinding) -> str:
    evidence = " ".join(finding.evidence.split())
    return "\0".join((finding.rule_id, finding.file_path, evidence))


def pytest_test_files(worktree: Path) -> list[Path]:
    """查找 pytest 会自动发现的 Python 测试文件。"""

    root = worktree.resolve()
    tests: list[Path] = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        if any(part in PYTEST_IGNORED_DIRECTORIES for part in relative.parts):
            continue
        if (
            path.is_file()
            and not path.is_symlink()
            and (path.name.startswith("test_") or path.name.endswith("_test.py"))
        ):
            tests.append(path)
    return sorted(tests)


class Verifier:
    """只在隔离 Worktree 内以 shell=False 运行预定义好的验证命令。"""

    def verify(
        self,
        worktree: Path,
        *,
        run_tests: bool = True,
        run_ruff: bool = True,
        ruff_baseline: dict[str, int] | None = None,
        approved_ruff_issues: dict[str, int] | None = None,
    ) -> VerificationResult:
        """按开关运行测试和 Ruff，并聚合为单个 passed 结果。"""

        checks: list[CommandResult] = [
            self._run(
                worktree,
                "compileall",
                [sys.executable, "-m", "compileall", "-q", "."],
            )
        ]
        if run_tests and pytest_test_files(worktree):
            checks.append(
                self._run(
                    worktree,
                    "pytest",
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                )
            )

        if run_ruff and importlib.util.find_spec("ruff") is not None:
            if ruff_baseline is None:
                checks.append(
                    self._run(
                        worktree,
                        "ruff",
                        [
                            sys.executable,
                            "-m",
                            "ruff",
                            "check",
                            "--no-cache",
                            # 验证阶段显式复用审查规则，避免临时仓库因没有
                            # pyproject.toml 而退回 Ruff 默认规则、漏掉安全问题。
                            "--select",
                            RUFF_BASELINE_SELECT,
                            ".",
                        ],
                    )
                )
            else:
                checks.append(
                    self._run_ruff_delta(
                        worktree,
                        ruff_baseline,
                        approved_ruff_issues or {},
                    )
                )

        return VerificationResult(
            passed=bool(checks) and all(check.passed for check in checks),
            checks=checks,
        )

    def verify_policy_delta(
        self,
        worktree: Path,
        baseline_findings: list[ReviewFinding],
        approved_findings: list[ReviewFinding],
    ) -> CommandResult | None:
        """确认获批项目规则已消失，且目标文件没有新增项目策略问题。"""

        policy_sources = {"policy_ast", "static_ast"}
        approved_policy = [
            item for item in approved_findings if item.source in policy_sources
        ]
        if not approved_policy:
            return None

        start = time.perf_counter()
        workspace = GitWorkspace(worktree)
        relative_files = sorted({item.file_path for item in approved_policy})
        files: list[Path] = []
        missing: list[str] = []
        for relative in relative_files:
            candidate = (workspace.root / relative).resolve()
            try:
                candidate.relative_to(workspace.root)
            except ValueError:
                missing.append(relative)
                continue
            if not candidate.is_file() or candidate.is_symlink():
                missing.append(relative)
                continue
            files.append(candidate)

        current_findings = ProjectPolicyAnalyzer().analyze(workspace, files) if files else []
        target_files = set(relative_files)
        baseline_counts = Counter(
            _policy_finding_key(item)
            for item in baseline_findings
            if item.source in policy_sources and item.file_path in target_files
        )
        approved_counts = Counter(_policy_finding_key(item) for item in approved_policy)
        current_counts = Counter(
            _policy_finding_key(item)
            for item in current_findings
            if item.source in policy_sources
        )
        allowed_counts = baseline_counts.copy()
        for key, count in approved_counts.items():
            allowed_counts[key] = max(allowed_counts.get(key, 0) - count, 0)
        violations = [
            (key, count, allowed_counts.get(key, 0))
            for key, count in current_counts.items()
            if count > allowed_counts.get(key, 0)
        ]
        duration = int((time.perf_counter() - start) * 1000)
        if missing or violations:
            details = [f"missing approved file: {relative}" for relative in missing]
            for key, current, allowed in sorted(violations):
                rule_id, file_path, evidence = key.split("\0", 2)
                details.append(
                    f"{rule_id} {file_path}: current={current}, allowed={allowed}, "
                    f"evidence={evidence[:200]}"
                )
            return CommandResult(
                name="policy_delta",
                command=["ProjectPolicyAnalyzer", *relative_files],
                exit_code=1,
                passed=False,
                duration_ms=duration,
                stderr="\n".join(details)[:MAX_OUTPUT_CHARS],
            )
        return CommandResult(
            name="policy_delta",
            command=["ProjectPolicyAnalyzer", *relative_files],
            exit_code=0,
            passed=True,
            duration_ms=duration,
            stdout="Approved project-policy findings disappeared without new policy findings.",
        )

    def capture_ruff_baseline(self, worktree: Path) -> dict[str, int]:
        """记录修改前的 Ruff 问题计数，供修复后做差量验证。"""

        if importlib.util.find_spec("ruff") is None:
            return {}
        workspace = GitWorkspace(worktree)
        findings = RuffAnalyzer().analyze(
            workspace,
            workspace.python_files(ReviewScope.all),
        )
        return self.ruff_issue_counts(findings)

    @staticmethod
    def ruff_issue_counts(findings: list[ReviewFinding]) -> dict[str, int]:
        """把 Ruff Finding 转成可比较的多重集合。"""

        counts: Counter[str] = Counter()
        for finding in findings:
            if finding.source != "ruff":
                continue
            code = str(finding.metadata.get("ruff_code") or finding.rule_id)
            evidence = " ".join(finding.evidence.split())
            counts["\u0000".join((code, finding.file_path, evidence))] += 1
        return dict(counts)

    def _run_ruff_delta(
        self,
        worktree: Path,
        baseline: dict[str, int],
        approved: dict[str, int],
    ) -> CommandResult:
        """只阻止未解决的获批问题和补丁新增的 Ruff 问题。"""

        start = time.perf_counter()
        try:
            current = Counter(self.capture_ruff_baseline(worktree))
            allowed_after_repair = Counter(baseline)
            allowed_after_repair.subtract(Counter(approved))
            allowed_after_repair = Counter(
                {key: count for key, count in allowed_after_repair.items() if count > 0}
            )
            violations = current - allowed_after_repair
            details = []
            for key, count in sorted(violations.items()):
                code, file_path, evidence = key.split("\u0000", 2)
                details.append(f"{code} {file_path}: {evidence} (x{count})")
            passed = not details
            duration = int((time.perf_counter() - start) * 1000)
            return CommandResult(
                name="ruff_delta",
                command=["ruff", "check", "--baseline-delta"],
                exit_code=0 if passed else 1,
                passed=passed,
                duration_ms=duration,
                stdout=(
                    f"baseline={sum(baseline.values())}, "
                    f"current={sum(current.values())}, "
                    f"approved={sum(approved.values())}"
                ),
                stderr="\n".join(details)[-MAX_OUTPUT_CHARS:],
            )
        except Exception as exc:
            duration = int((time.perf_counter() - start) * 1000)
            return CommandResult(
                name="ruff_delta",
                command=["ruff", "check", "--baseline-delta"],
                exit_code=1,
                passed=False,
                duration_ms=duration,
                stderr=f"Ruff delta verification failed: {exc}"[-MAX_OUTPUT_CHARS:],
            )

    def _run(self, cwd: Path, name: str, command: list[str]) -> CommandResult:
        """运行单条白名单命令，记录耗时并截断过长输出。"""

        start = time.perf_counter()
        try:
            result = subprocess.run(  # noqa: S603 - commands come from the allowlist above
                command,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=settings.command_timeout_seconds,
                env=process_environment(),
                shell=False,
            )

            duration = int((time.perf_counter() - start) * 1000)
            return CommandResult(
                name=name,
                command=command,
                exit_code=result.returncode,
                passed=result.returncode == 0,
                duration_ms=duration,
                stdout=result.stdout[-MAX_OUTPUT_CHARS:],
                stderr=result.stderr[-MAX_OUTPUT_CHARS:],
            )

        except subprocess.TimeoutExpired as exc:
            # 超时被当作明确失败，而不是让 Agent 服务线程无限等待。  exc 里面可能还保存着命令超时之前产生的部分输出exc.stdout exc.stderr 即使命令没有正常结束，这些输出也有助于判断它卡在了什么地方。
            duration = int((time.perf_counter() - start) * 1000)
            return CommandResult(
                name=name,
                command=command,
                exit_code=-1,
                passed=False,
                duration_ms=duration,
                stdout=_decode(exc.stdout)[-MAX_OUTPUT_CHARS:],
                stderr=_decode(exc.stderr)[-MAX_OUTPUT_CHARS:],
                timed_out=True,
            )


def _decode(value: str | bytes | None) -> str:
    """统一 TimeoutExpired 中可能为 bytes 或 str 的输出类型。"""

    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value
