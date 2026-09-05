"""Agent runtime behavior and deterministic fallback tests."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import initialize_git_repository

from repoguard.agent_core import (
    GENERATED_TEST_MARKER,
    AgentRepairTools,
    ReviewAgentTools,
    ToolInvocation,
)
from repoguard.analyzers import ProjectPolicyAnalyzer, stable_finding_fingerprint
from repoguard.fixer import SafeFixer
from repoguard.models import ReviewFinding, ReviewRequest, RuntimeEvent, Severity
from repoguard.runtimes import claude_sdk_runtime as claude_module
from repoguard.runtimes import langgraph_runtime as langgraph_module
from repoguard.runtimes import native as native_module
from repoguard.runtimes.base import RuntimeAnalysis
from repoguard.runtimes.claude_sdk_runtime import ClaudeConnection, ClaudeSdkReviewRuntime
from repoguard.runtimes.langgraph_runtime import LangGraphReviewRuntime
from repoguard.runtimes.native import NativeReviewRuntime
from repoguard.verification import Verifier
from repoguard.workspace import GitWorkspace, file_sha256


def _repository(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "unsafe.py").write_text(
        "import os\n\ndef parse(raw: str):\n    return eval(raw)\n",
        encoding="utf-8",
    )
    return initialize_git_repository(root)


def _fingerprints(findings: list[ReviewFinding]) -> list[str]:
    return [stable_finding_fingerprint(finding) for finding in findings]


class ScriptedConversation:
    """Provider-free model double that chooses a predeclared sequence of tools."""

    def __init__(self, batches: list[list[ToolInvocation]]) -> None:
        self.batches = list(batches)
        self.model = "fake-agent-model"
        self.last_text = "Agent 调查完成"
        self.observations: list[dict[str, Any]] = []

    def decide(self) -> list[ToolInvocation]:
        return self.batches.pop(0) if self.batches else []

    def observe(self, invocation: ToolInvocation, result: dict[str, Any]) -> None:
        self.observations.append({"tool": invocation.name, "result": result})


def _review_script(include_ruff: bool = True) -> list[list[ToolInvocation]]:
    first = [
        ToolInvocation("1", "collect_scope", {}),
        ToolInvocation("2", "run_policy_review", {}),
    ]
    if include_ruff:
        first.append(ToolInvocation("3", "run_ruff_review", {}))
    return [
        first,
        [
            ToolInvocation("4", "load_skill", {"name": "python-security"}),
            ToolInvocation(
                "5",
                "read_code_context",
                {"file_path": "unsafe.py", "line_start": 4, "context_lines": 3},
            ),
            ToolInvocation("6", "search_code", {"query": "parse"}),
        ],
        [
            ToolInvocation(
                "7",
                "submit_finding",
                {
                    "rule_id": "AI-CONTEXT-001",
                    "severity": "high",
                    "title": "输入在缺少信任边界确认时进入动态执行",
                    "description": "需要确认 parse 的调用方是否允许外部输入。",
                    "file_path": "unsafe.py",
                    "evidence": "return eval(raw)",
                    "suggestion": "改用结构化解析并校验输入来源。",
                    "confidence": 0.82,
                },
            ),
            ToolInvocation("8", "finish_review", {}),
        ],
    ]


def _configure_fake_openai_agent(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    monkeypatch.setenv(f"{prefix}_BASE_URL", "http://agent.invalid")
    monkeypatch.setenv(f"{prefix}_API_KEY", "test")
    monkeypatch.setenv(f"{prefix}_MODEL_ID", "fake-agent-model")


def test_native_agent_chooses_tools_and_submits_semantic_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=True)
    monkeypatch.setenv("NATIVE_AGENT_ENABLED", "true")
    _configure_fake_openai_agent(monkeypatch, "NATIVE_AGENT")
    scripted = ScriptedConversation(_review_script())
    monkeypatch.setattr(
        native_module,
        "OpenAIAgentConversation",
        lambda **_kwargs: scripted,
    )

    analysis = NativeReviewRuntime().analyze(workspace, request)

    semantic = next(item for item in analysis.findings if item.source == "agent_semantic")
    assert semantic.metadata["fix_strategy"] == "agent"
    assert semantic.auto_fixable
    assert {item["tool"] for item in scripted.observations} >= {
        "collect_scope",
        "run_policy_review",
        "run_ruff_review",
        "read_code_context",
        "search_code",
        "submit_finding",
        "load_skill",
    }
    loaded = [event for event in analysis.events if event.event_type == "skill.loaded"]
    assert loaded and loaded[0].data["skill"] == "python-security"
    assert not any("degraded" in event.event_type for event in analysis.events)


def test_syntax_error_file_must_be_read_before_finish(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "broken.py").write_text(
        "def broken(:\n    return 1\n",
        encoding="utf-8",
    )
    (repository / "safe.py").write_text("value = 1\n", encoding="utf-8")
    initialize_git_repository(repository)

    tools = ReviewAgentTools(
        GitWorkspace(repository),
        ReviewRequest(repository=str(repository), include_ruff=False),
        runtime="test",
    )
    assert tools.execute("collect_scope", {})["ok"]
    policy_result = tools.execute("run_policy_review", {})
    assert policy_result["ok"]
    assert any(item.rule_id == "RG000" for item in tools.policy_findings)
    assert tools.unread_syntax_error_files() == {"broken.py"}

    assert tools.execute(
        "read_code_context",
        {"file_path": "safe.py", "line_start": 1, "context_lines": 1},
    )["ok"]
    assert tools.read_files == {"safe.py"}
    assert tools.unread_syntax_error_files() == {"broken.py"}

    blocked = tools.execute("finish_review", {})
    assert not blocked["ok"]
    assert not tools.finished

    assert tools.execute(
        "read_code_context",
        {"file_path": "broken.py", "line_start": 1, "context_lines": 3},
    )["ok"]
    assert tools.read_files == {"safe.py", "broken.py"}
    assert tools.unread_syntax_error_files() == set()

    finished = tools.execute("finish_review", {})
    assert finished["ok"]
    assert tools.finished
    syntax_finding = next(
        item for item in tools.findings(agent_completed=True) if item.rule_id == "RG000"
    )
    assert syntax_finding.auto_fixable
    assert syntax_finding.metadata["fix_strategy"] == "agent"


@pytest.mark.skipif(
    importlib.util.find_spec("langgraph") is None,
    reason="LangGraph is an optional framework dependency",
)
def test_langgraph_agent_loops_between_decision_and_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=True)
    monkeypatch.setenv("LANGGRAPH_AGENT_ENABLED", "true")
    _configure_fake_openai_agent(monkeypatch, "LANGGRAPH_AGENT")
    monkeypatch.setattr(
        langgraph_module,
        "OpenAIAgentConversation",
        lambda **_kwargs: ScriptedConversation(_review_script()),
    )

    analysis = LangGraphReviewRuntime().analyze(workspace, request)
    nodes = {event.data.get("node") for event in analysis.events if event.data.get("node")}

    assert {"agent_decide", "execute_tools", "finalize"} <= nodes
    assert any(item.source == "agent_semantic" for item in analysis.findings)
    assert not any("degraded" in event.event_type for event in analysis.events)


def test_offline_native_and_langgraph_retain_same_deterministic_findings(
    tmp_path: Path,
) -> None:
    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=True)

    native = NativeReviewRuntime().analyze(workspace, request)
    langgraph = LangGraphReviewRuntime().analyze(workspace, request)

    assert _fingerprints(langgraph.findings) == _fingerprints(native.findings)
    assert any("degraded" in event.event_type for event in native.events)
    assert any("degraded" in event.event_type for event in langgraph.events)


def test_load_skill_returns_real_instructions_and_rejects_unknown_name(
    tmp_path: Path,
) -> None:
    """Skill 必须通过真实工具调用进入模型上下文，名称不能被用来读取任意路径。"""

    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=False)
    tools = ReviewAgentTools(workspace, request, runtime="test")

    names = {item["function"]["name"] for item in tools.tool_specs}
    assert "load_skill" in names
    loaded = tools.execute("load_skill", {"name": "python-security"})
    assert loaded["ok"]
    assert "# Python 安全审查" in loaded["content"]
    assert any(
        event.event_type == "skill.loaded" and event.data.get("skill") == "python-security"
        for event in tools.events
    )

    rejected = tools.execute("load_skill", {"name": "../repoguard"})
    assert not rejected["ok"]


def test_agent_can_merge_semantic_context_into_a_ruff_finding(tmp_path: Path) -> None:
    """同一问题合并成一条报告，但仍保留 Ruff 身份和确定性修复能力。"""

    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    tools = ReviewAgentTools(
        workspace,
        ReviewRequest(repository=str(repository), include_ruff=True),
        runtime="test",
    )
    tools.execute("collect_scope", {})
    ruff_result = tools.execute("run_ruff_review", {})
    ruff_finding = next(
        item for item in ruff_result["findings"] if item["metadata"].get("ruff_code") == "S307"
    )

    merged = tools.execute(
        "submit_finding",
        {
            "rule_id": "AI-INPUT-FLOW",
            "severity": "high",
            "title": "外部输入进入动态执行",
            "description": "parse 的参数未经校验就进入 eval。",
            "file_path": "unsafe.py",
            "evidence": "return eval(raw)",
            "suggestion": "保留 Ruff 安全替换，并补充输入格式校验。",
            "confidence": 0.9,
            "related_finding_id": ruff_finding["finding_id"],
            "requires_agent_repair": False,
        },
    )
    findings = tools.findings(agent_completed=True)

    assert merged["ok"] and merged["merged"]
    assert len([item for item in findings if item.rule_id == "RG001"]) == 1
    combined = next(item for item in findings if item.rule_id == "RG001")
    assert combined.source == "ruff"
    assert combined.metadata["fix_strategy"] == "deterministic"
    assert combined.metadata["agent_contexts"][0]["confidence"] == 0.9
    assert not any(item.source == "agent_semantic" for item in findings)

    upgraded = tools.execute(
        "submit_finding",
        {
            "rule_id": "AI-INPUT-FLOW",
            "severity": "high",
            "title": "简单替换不足",
            "description": "还需要结合调用方约束输入格式。",
            "file_path": "unsafe.py",
            "evidence": "return eval(raw)",
            "suggestion": "由 Agent 统一完成替换和输入校验。",
            "confidence": 0.88,
            "related_finding_id": ruff_finding["finding_id"],
            "requires_agent_repair": True,
        },
    )
    assert upgraded["ok"] and upgraded["merged"]
    assert combined.metadata["fix_strategy"] == "agent"


def test_same_location_different_agent_issue_stays_separate(tmp_path: Path) -> None:
    """同一行但没有显式关联时，静态问题和语义问题仍可分别审批。"""

    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    tools = ReviewAgentTools(
        workspace,
        ReviewRequest(repository=str(repository), include_ruff=True),
        runtime="test",
    )
    tools.execute("collect_scope", {})
    tools.execute("run_ruff_review", {})
    submitted = tools.execute(
        "submit_finding",
        {
            "rule_id": "AI-AUDIT-001",
            "severity": "medium",
            "title": "缺少输入审计记录",
            "description": "该调用没有记录输入来源，属于独立的审计问题。",
            "file_path": "unsafe.py",
            "evidence": "return eval(raw)",
            "suggestion": "增加安全审计记录。",
            "confidence": 0.75,
        },
    )
    findings = tools.findings(agent_completed=True)

    assert submitted["ok"] and not submitted.get("merged", False)
    assert any(item.source == "ruff" and item.rule_id == "RG001" for item in findings)
    assert any(
        item.source == "agent_semantic" and item.rule_id == "AI-AUDIT-001" for item in findings
    )


def test_claude_sdk_failure_retains_deterministic_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=False)

    monkeypatch.setattr(
        claude_module,
        "resolve_claude_connection",
        lambda: (_ for _ in ()).throw(RuntimeError("endpoint unavailable")),
    )
    expected = ProjectPolicyAnalyzer().analyze(
        workspace, workspace.python_files(request.scope, request.base_ref)
    )
    analysis = ClaudeSdkReviewRuntime().analyze(workspace, request)

    assert _fingerprints(analysis.findings) == _fingerprints(expected)
    assert any(event.event_type == "claude_sdk.degraded" for event in analysis.events)


def test_claude_sdk_success_can_deliver_agent_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _repository(tmp_path / "repository")
    workspace = GitWorkspace(repository)
    request = ReviewRequest(repository=str(repository), include_ruff=False)
    runtime = ClaudeSdkReviewRuntime()
    connection = ClaudeConnection(
        base_url="http://agent.invalid",
        api_key="test",
        model="fake-agent-model",
        mode="test",
    )
    source = (repository / "unsafe.py").read_text(encoding="utf-8")
    semantic = ReviewFinding(
        rule_id="AI-CONTEXT-001",
        severity=Severity.high,
        title="跨调用方输入风险",
        description="Agent 调查后提交的语义候选。",
        file_path="unsafe.py",
        line_start=4,
        line_end=4,
        evidence="return eval(raw)",
        suggestion="校验输入来源。",
        confidence=0.8,
        source="agent_semantic",
        auto_fixable=True,
        file_sha256=file_sha256(source),
        metadata={"fix_strategy": "agent"},
    )

    async def fake_agent(
        _workspace: GitWorkspace,
        _request: ReviewRequest,
        _connection: ClaudeConnection,
    ) -> tuple[RuntimeAnalysis, str]:
        return (
            RuntimeAnalysis(
                files=[repository / "unsafe.py"],
                findings=[semantic],
                events=[
                    RuntimeEvent(
                        event_type="agent.tool.completed",
                        message="submit_finding completed",
                        data={"tool": "submit_finding"},
                    )
                ],
            ),
            "Agent 语义审查完成",
        )

    monkeypatch.setattr(claude_module, "resolve_claude_connection", lambda: connection)
    monkeypatch.setattr(runtime, "_run_agent", fake_agent)

    analysis = runtime.analyze(workspace, request)

    assert analysis.findings[0].source == "agent_semantic"
    completed = next(
        event for event in analysis.events if event.event_type == "claude_sdk.completed"
    )
    assert completed.data["agent_findings"] == 1


def test_native_agent_repairs_unsupported_finding_and_verifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    target = worktree / "unsafe.py"
    source = "def parse(raw):\n    return eval(raw)\n"
    target.write_text(source, encoding="utf-8")
    finding = ReviewFinding(
        rule_id="AI-CONTEXT-001",
        severity=Severity.high,
        title="Agent 发现的动态执行风险",
        description="该规则没有确定性修复模板。",
        file_path="unsafe.py",
        line_start=2,
        line_end=2,
        evidence="return eval(raw)",
        suggestion="使用安全解析器。",
        source="agent_semantic",
        auto_fixable=True,
        file_sha256=file_sha256(source),
        metadata={"fix_strategy": "agent"},
    )
    repaired = "import ast\n\ndef parse(raw):\n    return ast.literal_eval(raw)\n"
    script = [
        [ToolInvocation("1", "read_approved_files", {})],
        [ToolInvocation("2", "load_skill", {"name": "python-testing"})],
        [
            ToolInvocation(
                "3",
                "submit_patch",
                {
                    "changes": [{"file_path": "unsafe.py", "content": repaired}],
                    "rationale": "Replace dynamic execution with literal parsing",
                },
            )
        ],
        [ToolInvocation("4", "run_verification", {})],
        [ToolInvocation("5", "finish_repair", {})],
    ]
    monkeypatch.setenv("NATIVE_AGENT_ENABLED", "true")
    _configure_fake_openai_agent(monkeypatch, "NATIVE_AGENT")
    monkeypatch.setattr(
        native_module,
        "OpenAIAgentConversation",
        lambda **_kwargs: ScriptedConversation(script),
    )

    result = NativeReviewRuntime().repair(
        worktree,
        [finding],
        run_tests=True,
        run_ruff=False,
        fixer=SafeFixer(),
        verifier=Verifier(),
    )

    assert result.verification is not None and result.verification.passed
    assert result.changed_files == ["unsafe.py"]
    assert "ast.literal_eval" in target.read_text(encoding="utf-8")
    assert result.attempts == 1
    assert any(
        event.event_type == "skill.loaded"
        and event.data.get("phase") == "repair"
        and event.data.get("skill") == "python-testing"
        for event in result.events
    )


def test_repair_agent_adds_next_numbered_test_when_user_tests_are_absent(
    tmp_path: Path,
) -> None:
    """只有 RepoGuard 历史测试时，本轮可以新增下一份编号回归测试。"""

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    target = worktree / "unsafe.py"
    source = "def parse(raw):\n    return eval(raw)\n"
    target.write_text(source, encoding="utf-8")
    tests_dir = worktree / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_repoguard_001.py").write_text(
        GENERATED_TEST_MARKER + "\n\ndef test_previous_regression():\n    assert True\n",
        encoding="utf-8",
    )
    initialize_git_repository(worktree)
    finding = ReviewFinding(
        rule_id="AI-CONTEXT-001",
        severity=Severity.high,
        title="动态执行风险",
        description="需要结合上下文修复。",
        file_path="unsafe.py",
        line_start=2,
        line_end=2,
        evidence="return eval(raw)",
        suggestion="使用安全解析器。",
        source="agent_semantic",
        auto_fixable=True,
        file_sha256=file_sha256(source),
        metadata={"fix_strategy": "agent"},
    )
    tools = AgentRepairTools(
        worktree,
        [finding],
        runtime="test",
        verifier=Verifier(),
        fixer=SafeFixer(),
        run_tests=True,
        run_ruff=False,
    )

    files = tools.execute("read_approved_files", {})
    assert files["test_generation"]["file_path"] == "tests/test_repoguard_002.py"
    repaired = "import ast\n\ndef parse(raw):\n    return ast.literal_eval(raw)\n"
    submitted = tools.execute(
        "submit_patch",
        {
            "changes": [
                {"file_path": "unsafe.py", "content": repaired},
                {
                    "file_path": "tests/test_repoguard_002.py",
                    "content": (
                        "from unsafe import parse\n\n"
                        "def test_parse_literal():\n"
                        "    assert parse(\"{'value': 1}\") == {'value': 1}\n"
                    ),
                },
            ],
            "rationale": "修复风险并保留完整流程回归测试",
        },
    )

    assert submitted["ok"]
    generated = tests_dir / "test_repoguard_002.py"
    assert generated.read_text(encoding="utf-8").startswith(GENERATED_TEST_MARKER)
    verification = tools.execute("run_verification", {})
    assert verification["passed"]
    assert [item["name"] for item in verification["checks"]] == [
        "compileall",
        "pytest",
    ]
    assert tools.changed_files == {"unsafe.py", "tests/test_repoguard_002.py"}
    diff_names = subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), "diff", "--name-only", "--"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.splitlines()
    assert "tests/test_repoguard_002.py" in diff_names


def test_repair_agent_reuses_user_tests_and_rejects_new_test_file(
    tmp_path: Path,
) -> None:
    """仓库已有用户测试时，修复 Agent 只能复用，不能新增或改写测试。"""

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    source = "def parse(raw):\n    return eval(raw)\n"
    (worktree / "unsafe.py").write_text(source, encoding="utf-8")
    tests_dir = worktree / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_existing.py").write_text(
        "def test_existing():\n    assert True\n",
        encoding="utf-8",
    )
    initialize_git_repository(worktree)
    finding = ReviewFinding(
        rule_id="AI-CONTEXT-001",
        severity=Severity.high,
        title="动态执行风险",
        description="需要结合上下文修复。",
        file_path="unsafe.py",
        line_start=2,
        line_end=2,
        evidence="return eval(raw)",
        suggestion="使用安全解析器。",
        source="agent_semantic",
        auto_fixable=True,
        file_sha256=file_sha256(source),
        metadata={"fix_strategy": "agent"},
    )
    tools = AgentRepairTools(
        worktree,
        [finding],
        runtime="test",
        verifier=Verifier(),
        fixer=SafeFixer(),
        run_tests=True,
        run_ruff=False,
    )

    files = tools.execute("read_approved_files", {})
    assert not files["test_generation"]["allowed"]
    assert files["test_generation"]["existing_user_tests"] == ["tests/test_existing.py"]
    rejected = tools.execute(
        "submit_patch",
        {
            "changes": [
                {
                    "file_path": "tests/test_repoguard_001.py",
                    "content": "def test_new():\n    assert True\n",
                }
            ],
            "rationale": "不应获准的新测试",
        },
    )
    assert not rejected["ok"]
    assert not (tests_dir / "test_repoguard_001.py").exists()


def test_mixed_repairs_defer_all_changes_to_one_agent_patch(tmp_path: Path) -> None:
    """混合审批不能先做确定性编辑，避免随后提交完整文件时覆盖前一次修改。"""

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    target = worktree / "unsafe.py"
    source = "def parse(raw):\n    return eval(raw)\n"
    target.write_text(source, encoding="utf-8")
    common = {
        "severity": Severity.high,
        "file_path": "unsafe.py",
        "line_start": 2,
        "line_end": 2,
        "evidence": "return eval(raw)",
        "auto_fixable": True,
        "file_sha256": file_sha256(source),
    }
    deterministic = ReviewFinding(
        rule_id="RG001",
        title="确定性问题",
        description="支持白名单修复。",
        suggestion="使用安全解析器。",
        source="project_policy",
        metadata={"fix_strategy": "deterministic"},
        **common,
    )
    agent = ReviewFinding(
        rule_id="AI-CONTEXT-001",
        title="语义问题",
        description="需要模型综合修改。",
        suggestion="结合上下文修复。",
        source="agent_semantic",
        metadata={"fix_strategy": "agent"},
        **common,
    )
    tools = AgentRepairTools(
        worktree,
        [deterministic, agent],
        runtime="test",
        verifier=Verifier(),
        fixer=SafeFixer(),
        run_tests=False,
        run_ruff=False,
    )

    result = tools.execute("apply_deterministic_fixes", {})

    assert result["ok"]
    assert result["deferred_to_agent"]
    assert target.read_text(encoding="utf-8") == source
    assert tools.changed_files == set()
