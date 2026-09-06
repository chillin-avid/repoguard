"""RepoGuard 的统一数据协议。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    """生成带 UTC 时区的当前时间，避免不同机器时区造成记录歧义。"""

    return datetime.now(timezone.utc)


class Severity(str, Enum):
    """Finding 严重级别；继承 str 便于 JSON 序列化和前端展示。"""

    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"
    info = "info"


class ReviewScope(str, Enum):
    """控制扫描整个仓库，还是只扫描 Git 变更文件。"""

    all = "all"
    changed = "changed"


class RunStatus(str, Enum):
    """一次审查从只读分析到审批、修复和验证的状态机。"""

    reviewing = "reviewing"
    awaiting_approval = "awaiting_approval"
    review_complete = "review_complete"
    fixing = "fixing"
    fixed = "fixed"
    verification_failed = "verification_failed"
    apply_failed = "apply_failed"
    reverted = "reverted"
    failed = "failed"


class ReviewWorkflowMode(str, Enum):
    """中心协调 Agent 支持的审查入口，避免用空审批猜测用户意图。"""

    review_only = "review_only"
    review_and_fix_all = "review_and_fix_all"


class CodingStatus(str, Enum):
    """持续对话编程任务的生命周期。"""

    running = "running"
    ready = "ready"
    verification_failed = "verification_failed"
    applied = "applied"
    reverted = "reverted"
    failed = "failed"


class ReviewRequest(BaseModel):
    """用户发起审查时提交的输入，也是三套 Runtime 的统一入口。"""

    repository: str = Field(..., min_length=1)
    scope: ReviewScope = ReviewScope.all
    base_ref: str | None = None
    runtime: str = "native"
    include_ruff: bool = True
    workflow_mode: ReviewWorkflowMode = ReviewWorkflowMode.review_only


class ReviewFinding(BaseModel):
    """一条可审计的代码问题，而不是一段自由文本回答。"""

    finding_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    rule_id: str
    severity: Severity
    title: str
    description: str
    file_path: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    evidence: str
    suggestion: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source: str = "static_ast"
    auto_fixable: bool = False
    file_sha256: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class CommandResult(BaseModel):
    """一次 pytest、Ruff 或 compileall 子进程的结构化执行结果。"""

    name: str
    command: list[str]
    exit_code: int
    passed: bool
    duration_ms: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


class VerificationResult(BaseModel):
    """补丁验证阶段的汇总结果。"""

    passed: bool
    checks: list[CommandResult] = Field(default_factory=list)


class PatchResult(BaseModel):
    """人工批准后产生的补丁、验证、原仓库写回和撤销证据。"""

    approved_finding_ids: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    worktree_path: str = ""
    diff: str = ""

    # 修复前状态只作对照；旧失败不阻止修复，最终验证仍决定是否写回。
    baseline_verification: VerificationResult | None = None
    verification: VerificationResult | None = None
    runtime_used: str = ""
    agent_attempts: int = 0
    applied_to_repository: bool = False
    apply_error: str | None = None
    original_file_sha256: dict[str, str] = Field(default_factory=dict)
    applied_file_sha256: dict[str, str] = Field(default_factory=dict)
    reverted: bool = False


class RuntimeEvent(BaseModel):
    """Runtime 的可观察事件，用于记录节点、降级和模型调用结果。"""

    event_type: str
    message: str
    timestamp: datetime = Field(default_factory=utc_now)
    data: dict[str, Any] = Field(default_factory=dict)


class CoordinatorMessage(BaseModel):
    """中心协调 Agent 的持久化消息，只引用结构化结果而不替代 Finding。"""

    role: str
    content: str
    action: str = "message"
    finding_ids: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)


class ReviewFollowupRequest(BaseModel):
    """用户针对一次审查结果继续提问时提交的消息和可选 Finding 范围。"""

    message: str = Field(..., min_length=2, max_length=8000)
    finding_ids: list[str] = Field(default_factory=list)


class ReviewRun(BaseModel):
    """一次完整审查任务的聚合根对象。"""

    run_id: str = Field(default_factory=lambda: uuid4().hex)
    request: ReviewRequest
    repository_root: str
    repository_id: str
    commit_sha: str
    branch: str
    runtime_used: str
    status: RunStatus = RunStatus.reviewing
    findings: list[ReviewFinding] = Field(default_factory=list)
    events: list[RuntimeEvent] = Field(default_factory=list)
    activated_skills: list[str] = Field(default_factory=list)

    coordinator_messages: list[CoordinatorMessage] = Field(default_factory=list)
    patch_history: list[PatchResult] = Field(default_factory=list)
    patch: PatchResult | None = None
    report_path: str = ""
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ApprovalRequest(BaseModel):
    """用户明确选择哪些 Finding 可以进入有副作用的修复阶段。"""

    finding_ids: list[str] = Field(default_factory=list)
    run_tests: bool = True
    run_ruff: bool = True


class ExternalEvidence(BaseModel):
    """轻量网页搜索结果。"""

    claim: str
    source_url: str
    source_type: str
    applicable_version: str | None = None
    retrieved_at: datetime = Field(default_factory=utc_now)
    confidence: float = Field(ge=0.0, le=1.0)


class CodingTaskRequest(BaseModel):
    """用户创建持续对话编程任务时提交的输入。"""

    repository: str = Field(..., min_length=1)
    instruction: str = Field(..., min_length=2, max_length=8000)
    run_tests: bool = True
    run_ruff: bool = False
    allow_web_search: bool = True


class CodingFollowupRequest(BaseModel):
    """用户对同一编程任务提出的补充或返工要求。"""

    message: str = Field(..., min_length=2, max_length=8000)


class CodingMessage(BaseModel):
    """编程会话中一条可持久化的用户或 Agent 消息。"""

    role: str
    content: str
    created_at: datetime = Field(default_factory=utc_now)


class CodingSource(BaseModel):
    """编程 Agent 实际参考过的一条网页来源。"""

    title: str
    url: str
    source_type: str = "web"


class CodingSession(BaseModel):
    """一次可追问、可返工并最终写回的完整编程会话。"""

    session_id: str = Field(default_factory=lambda: uuid4().hex)
    request: CodingTaskRequest
    repository_root: str
    repository_id: str
    base_commit: str
    branch: str
    worktree_path: str
    status: CodingStatus = CodingStatus.running
    messages: list[CodingMessage] = Field(default_factory=list)
    history_summary: str = ""
    changed_files: list[str] = Field(default_factory=list)
    diff: str = ""
    verification: VerificationResult | None = None
    sources: list[CodingSource] = Field(default_factory=list)
    events: list[RuntimeEvent] = Field(default_factory=list)
    agent_turns: int = 0
    patch_submissions: int = 0

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    applied_to_repository: bool = False
    original_file_sha256: dict[str, str] = Field(default_factory=dict)
    applied_file_sha256: dict[str, str] = Field(default_factory=dict)
    reverted: bool = False
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
