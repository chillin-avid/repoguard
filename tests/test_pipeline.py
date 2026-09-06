"""审查、显式审批、隔离修复和过期检测的端到端业务测试。"""

from __future__ import annotations

# ruff: noqa: S603, S607
import subprocess
from pathlib import Path

import pytest
from conftest import initialize_git_repository

import repoguard.pipeline as pipeline_module
from repoguard.analyzers import ProjectPolicyAnalyzer
from repoguard.config import settings
from repoguard.memory import ProjectMemory
from repoguard.models import ApprovalRequest, ReviewRequest, RunStatus
from repoguard.pipeline import ReviewService
from repoguard.runtimes.base import RuntimeRepair
from repoguard.storage import RunStore
from repoguard.workspace import GitWorkspace


def _repository(root: Path) -> Path:
    """创建带 eval 缺陷和可通过测试的最小仓库。"""

    root.mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "unsafe.py").write_text(
        "def parse(raw: str):\n    return eval(raw)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_unsafe.py").write_text(
        "from unsafe import parse\n\n"
        "def test_parse():\n"
        "    assert parse(\"{'ok': True}\") == {'ok': True}\n",
        encoding="utf-8",
    )
    return initialize_git_repository(root)


def _service(tmp_path: Path) -> ReviewService:
    """使用临时 Store/Memory 构造完全隔离的 ReviewService。"""

    return ReviewService(
        store=RunStore(tmp_path / "run_store"),
        memory=ProjectMemory(tmp_path / "memory"),
    )


def test_approval_applies_verified_fix_and_allows_safe_undo(tmp_path: Path) -> None:
    """空审批必须失败；一次批准后写回验证补丁，并且能够安全撤销。"""

    repository = _repository(tmp_path / "repository")
    service = _service(tmp_path)
    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    assert run.status == RunStatus.awaiting_approval
    assert "eval(raw)" in (repository / "unsafe.py").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="Select at least one"):
        service.approve_and_fix(run.run_id, ApprovalRequest(finding_ids=[]))

    finding = next(item for item in run.findings if item.rule_id == "RG001")
    fixed = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(
            finding_ids=[finding.finding_id],
            run_tests=True,
            run_ruff=False,
        ),
    )
    assert fixed.status == RunStatus.fixed
    assert fixed.patch is not None
    assert fixed.patch.verification is not None
    assert fixed.patch.verification.passed
    assert fixed.patch.applied_to_repository
    assert "ast.literal_eval(raw)" in fixed.patch.diff
    assert "return ast.literal_eval(raw)" in (repository / "unsafe.py").read_text(encoding="utf-8")

    reverted = service.undo_fix(run.run_id)
    assert reverted.status == RunStatus.reverted
    assert reverted.patch is not None
    assert reverted.patch.reverted
    assert not reverted.patch.applied_to_repository
    assert "return eval(raw)" in (repository / "unsafe.py").read_text(encoding="utf-8")

    subprocess.run(  # noqa: S603, S607 - cleanup of the exact test worktree
        [
            "git",
            "-C",
            str(repository),
            "worktree",
            "remove",
            "--force",
            reverted.patch.worktree_path,
        ],
        check=True,
        capture_output=True,
    )


def test_undo_refuses_to_overwrite_user_changes(tmp_path: Path) -> None:
    """修复写回后用户又修改了目标文件时，自动撤销必须拒绝覆盖新内容。"""

    repository = _repository(tmp_path / "repository")
    service = _service(tmp_path)
    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    finding = next(item for item in run.findings if item.rule_id == "RG001")
    fixed = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(finding_ids=[finding.finding_id], run_ruff=False),
    )
    target = repository / "unsafe.py"
    target.write_text(
        target.read_text(encoding="utf-8") + "\n# user change after RepoGuard\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="changed after RepoGuard"):
        service.undo_fix(run.run_id)
    assert "user change after RepoGuard" in target.read_text(encoding="utf-8")

    assert fixed.patch is not None
    subprocess.run(  # noqa: S603, S607 - cleanup of the exact test worktree
        [
            "git",
            "-C",
            str(repository),
            "worktree",
            "remove",
            "--force",
            fixed.patch.worktree_path,
        ],
        check=True,
        capture_output=True,
    )


def test_verified_patch_writeback_failure_is_persisted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证通过但原仓库不可写时统一进入 apply_failed，并保留可审计 Diff。"""

    repository = _repository(tmp_path / "repository")
    service = _service(tmp_path)
    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    finding = next(item for item in run.findings if item.rule_id == "RG001")

    def deny_writeback(*_args: object, **_kwargs: object) -> object:
        raise PermissionError("repository is read-only")

    monkeypatch.setattr(pipeline_module, "_apply_verified_patch", deny_writeback)
    result = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(finding_ids=[finding.finding_id], run_ruff=False),
    )

    assert result.status == RunStatus.apply_failed
    assert result.patch is not None
    assert result.patch.verification is not None and result.patch.verification.passed
    assert not result.patch.applied_to_repository
    assert "read-only" in (result.patch.apply_error or "")
    assert "return eval(raw)" in (repository / "unsafe.py").read_text(encoding="utf-8")

    subprocess.run(  # noqa: S603, S607 - cleanup of the exact test worktree
        [
            "git",
            "-C",
            str(repository),
            "worktree",
            "remove",
            "--force",
            result.patch.worktree_path,
        ],
        check=True,
        capture_output=True,
    )


def test_stale_commit_cannot_be_fixed(tmp_path: Path) -> None:
    """审查后 HEAD 变化时，旧 Finding 不得继续用于修复。"""

    repository = _repository(tmp_path / "repository")
    service = _service(tmp_path)
    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    (repository / "new_file.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(  # noqa: S603, S607 - fixed test fixture commands
        ["git", "-C", str(repository), "add", "."],
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603, S607 - fixed test fixture commands
        ["git", "-C", str(repository), "commit", "-q", "-m", "advance"],
        check=True,
        capture_output=True,
    )
    finding = next(item for item in run.findings if item.rule_id == "RG001")

    with pytest.raises(RuntimeError, match="HEAD changed"):
        service.approve_and_fix(
            run.run_id,
            ApprovalRequest(finding_ids=[finding.finding_id], run_ruff=False),
        )


def test_review_recalls_previous_project_memory(tmp_path: Path) -> None:
    """第二次审查应召回历史，并把重复规则和文件标记到 Finding 元数据。"""

    repository = _repository(tmp_path / "repository")
    service = _service(tmp_path)
    service.review(ReviewRequest(repository=str(repository), include_ruff=True))

    repeated = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    finding = next(item for item in repeated.findings if item.rule_id == "RG001")
    recalled = next(event for event in repeated.events if event.event_type == "memory.recalled")

    assert recalled.data["short_term_same_commit_runs"] == 1
    assert recalled.data["long_term_recent_runs"] == 1
    assert finding.metadata["memory"]["previous_rule_hits"] == 1
    assert finding.metadata["memory"]["previous_same_finding_hits"] == 1


def test_worktree_root_is_project_controlled() -> None:
    """Worktree 根目录必须位于 RepoGuard 项目管理范围。"""

    assert settings.worktrees_dir.resolve().is_relative_to(settings.project_root.resolve())


def test_ruff_safe_fix_is_verified_applied_and_reversible(tmp_path: Path) -> None:
    """Ruff safe edit 必须经过审批和验证，写回原仓库后仍可安全撤销。"""

    repository = tmp_path / "ruff_repository"
    repository.mkdir()
    (repository / "module.py").write_text(
        "import os\n\nVALUE = 1\n",
        encoding="utf-8",
    )
    initialize_git_repository(repository)
    service = _service(tmp_path)

    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    finding = next(item for item in run.findings if item.rule_id == "RUFF-F401")

    assert finding.auto_fixable
    assert "import os" in (repository / "module.py").read_text(encoding="utf-8")

    fixed = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(
            finding_ids=[finding.finding_id],
            run_tests=False,
            run_ruff=True,
        ),
    )

    assert fixed.status == RunStatus.fixed
    assert fixed.patch is not None
    assert fixed.patch.verification is not None
    assert fixed.patch.verification.passed
    assert fixed.patch.applied_to_repository
    assert "-import os" in fixed.patch.diff
    assert "import os" not in (repository / "module.py").read_text(encoding="utf-8")

    reverted = service.undo_fix(run.run_id)
    assert reverted.status == RunStatus.reverted
    assert "import os" in (repository / "module.py").read_text(encoding="utf-8")

    subprocess.run(  # noqa: S603, S607 - cleanup of the exact test worktree
        [
            "git",
            "-C",
            str(repository),
            "worktree",
            "remove",
            "--force",
            reverted.patch.worktree_path,
        ],
        check=True,
        capture_output=True,
    )


def test_failed_test_baseline_is_recorded_without_blocking_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧失败保留为基线，修复仍执行；最终失败时不写回原仓库。"""

    repository = _repository(tmp_path / "repository")
    (repository / "tests" / "test_existing_failure.py").write_text(
        "def test_existing_failure():\n    assert False\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(repository), "add", "."],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "commit", "-q", "-m", "broken baseline"],
        check=True,
        capture_output=True,
    )
    service = _service(tmp_path)
    run = service.review(ReviewRequest(repository=str(repository), include_ruff=True))
    finding = next(item for item in run.findings if item.auto_fixable)

    repair_started = False

    class FakeRepairRuntime:
        runtime_name = "native"

        def set_memory_context(self, _context: object) -> None:
            return None

        def repair(
            self,
            worktree: Path,
            findings,
            *,
            run_tests: bool,
            run_ruff: bool,
            fixer,
            verifier,
        ) -> RuntimeRepair:
            nonlocal repair_started
            repair_started = True
            changed_files = fixer.apply(worktree, findings)
            verification = verifier.verify(
                worktree,
                run_tests=run_tests,
                run_ruff=run_ruff,
            )
            return RuntimeRepair(
                changed_files=changed_files,
                verification=verification,
                events=[],
                attempts=1,
            )

    monkeypatch.setattr(
        pipeline_module,
        "build_runtime",
        lambda _name: FakeRepairRuntime(),
    )
    result = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(
            finding_ids=[finding.finding_id],
            run_tests=True,
            run_ruff=False,
        ),
    )

    assert result.status == RunStatus.verification_failed
    assert result.patch is not None
    assert result.patch.baseline_verification is not None
    assert not result.patch.baseline_verification.passed
    assert repair_started
    assert result.patch.changed_files == ["unsafe.py"]
    assert result.patch.verification is not None
    assert not result.patch.verification.passed
    assert "return eval(raw)" in (repository / "unsafe.py").read_text(encoding="utf-8")
    assert any(event.event_type == "verification.baseline_recorded" for event in result.events)


def test_policy_delta_requires_approved_ast_findings_to_disappear(
    tmp_path: Path,
) -> None:
    """获批 RG000、RG010 在修复后必须消失。"""

    repository = tmp_path / "policy-repository"
    repository.mkdir()
    (repository / "broken.py").write_text(
        "def broken(:\n    return 1\n",
        encoding="utf-8",
    )
    (repository / "worker.py").write_text(
        "import subprocess\n\nsubprocess.run(['echo', 'ok'])\n",
        encoding="utf-8",
    )
    initialize_git_repository(repository)
    workspace = GitWorkspace(repository)
    files = [repository / "broken.py", repository / "worker.py"]
    baseline = ProjectPolicyAnalyzer().analyze(workspace, files)
    approved = [item for item in baseline if item.rule_id in {"RG000", "RG010"}]
    verifier = pipeline_module.Verifier()

    unchanged = verifier.verify_policy_delta(repository, baseline, approved)
    assert unchanged is not None and not unchanged.passed

    (repository / "broken.py").write_text(
        "def broken():\n    return 1\n",
        encoding="utf-8",
    )
    (repository / "worker.py").write_text(
        "import subprocess\n\nsubprocess.run(['echo', 'ok'], timeout=5)\n",
        encoding="utf-8",
    )
    fixed = verifier.verify_policy_delta(repository, baseline, approved)
    assert fixed is not None and fixed.passed


def test_ruff_delta_allows_old_unapproved_issue_but_rejects_new_issue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruff 差量验证忽略未获批旧问题，但阻止补丁新增问题。"""

    verifier = pipeline_module.Verifier()
    approved_key = "F401\0approved.py\0import os"
    old_key = "F401\0legacy.py\0import sys"
    new_key = "F821\0approved.py\0return missing_name"
    baseline = {approved_key: 1, old_key: 1}
    approved = {approved_key: 1}

    monkeypatch.setattr(
        verifier,
        "capture_ruff_baseline",
        lambda _worktree: {old_key: 1},
    )
    passed = verifier._run_ruff_delta(tmp_path, baseline, approved)
    assert passed.passed

    monkeypatch.setattr(
        verifier,
        "capture_ruff_baseline",
        lambda _worktree: {old_key: 1, new_key: 1},
    )
    failed = verifier._run_ruff_delta(tmp_path, baseline, approved)
    assert not failed.passed
    assert "F821 approved.py" in failed.stderr
