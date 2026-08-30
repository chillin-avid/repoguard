"""中心协调 Agent 的结构化交接、一键修复和追问回归测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from conftest import initialize_git_repository

from repoguard.coordinator import ReviewCoordinator
from repoguard.memory import ProjectMemory
from repoguard.models import (
    ReviewFollowupRequest,
    ReviewRequest,
    ReviewWorkflowMode,
    RunStatus,
)
from repoguard.pipeline import ReviewService
from repoguard.storage import RunStore


def _repository(root: Path) -> Path:
    """创建一份带 RG001 问题和可通过测试的最小 Git 仓库。"""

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


def _coordinator(tmp_path: Path) -> ReviewCoordinator:
    """构造使用临时 RunStore 和 ProjectMemory 的中心协调层。"""

    service = ReviewService(
        store=RunStore(tmp_path / "runs"),
        memory=ProjectMemory(tmp_path / "memory"),
    )
    return ReviewCoordinator(service)


def test_review_only_preserves_findings_and_supports_read_only_question(
    tmp_path: Path,
) -> None:
    """中心 Agent 消息不能替代、删除或改写审查 Agent 的 Finding。"""

    repository = _repository(tmp_path / "repository")
    coordinator = _coordinator(tmp_path)
    run = coordinator.start(
        ReviewRequest(
            repository=str(repository),
            include_ruff=True,
            workflow_mode=ReviewWorkflowMode.review_only,
        )
    )
    assert run.status == RunStatus.awaiting_approval
    original = [item.model_dump(mode="json") for item in run.findings]
    finding = next(item for item in run.findings if item.rule_id == "RG001")

    answered = coordinator.answer(
        run.run_id,
        ReviewFollowupRequest(
            message="这个问题为什么需要修复？",
            finding_ids=[finding.finding_id],
        ),
    )

    assert [item.model_dump(mode="json") for item in answered.findings] == original
    assert finding.finding_id in answered.coordinator_messages[-1].finding_ids
    assert "eval" in answered.coordinator_messages[-1].content
    assert "ast.literal_eval" in answered.coordinator_messages[-1].content


def test_one_click_hands_exact_stored_finding_ids_to_repair_agent(tmp_path: Path) -> None:
    """一键模式必须通过共享状态按 ID交接，并完成验证和写回。"""

    repository = _repository(tmp_path / "repository")
    coordinator = _coordinator(tmp_path)
    run = coordinator.start(
        ReviewRequest(
            repository=str(repository),
            include_ruff=True,
            workflow_mode=ReviewWorkflowMode.review_and_fix_all,
        )
    )
    try:
        assert run.status == RunStatus.fixed
        assert run.patch is not None
        expected = [item.finding_id for item in run.findings if item.auto_fixable]
        assert run.patch.approved_finding_ids == expected
        handoff = next(
            event
            for event in run.events
            if event.event_type == "coordinator.handoff.review_to_repair"
        )
        assert handoff.data["finding_ids"] == expected
        assert run.patch.verification and run.patch.verification.passed
        assert "ast.literal_eval" in (repository / "unsafe.py").read_text(encoding="utf-8")
    finally:
        if run.patch and run.patch.worktree_path:
            subprocess.run(  # noqa: S603, S607 - fixed Git command in a test fixture
                [
                    "git",
                    "-C",
                    str(repository),
                    "worktree",
                    "remove",
                    "--force",
                    run.patch.worktree_path,
                ],
                check=False,
                capture_output=True,
            )
