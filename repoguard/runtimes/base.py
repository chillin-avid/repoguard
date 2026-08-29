"""三套审查 Runtime 的最小公共协议。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..models import ReviewFinding, ReviewRequest, RuntimeEvent, VerificationResult
from ..workspace import GitWorkspace


@dataclass(slots=True)
class RuntimeAnalysis:
    """Runtime 的统一只读输出。"""

    files: list[Path] = field(default_factory=list)
    findings: list[ReviewFinding] = field(default_factory=list)
    events: list[RuntimeEvent] = field(default_factory=list)


@dataclass(slots=True)
class RuntimeRepair:
    """统一的 Agent 修复输出，由外层 Workflow 负责持久化和交付。"""

    changed_files: list[str] = field(default_factory=list)
    verification: VerificationResult | None = None
    events: list[RuntimeEvent] = field(default_factory=list)
    attempts: int = 0


class ReviewRuntime(ABC):
    """所有审查编排器必须实现的抽象接口。"""

    runtime_name: str

    def set_memory_context(self, context: dict[str, Any]) -> None:
        """接收 ReviewService 在审查前召回的非敏感项目历史摘要。"""

        self._memory_context = context

    def memory_event(self) -> RuntimeEvent:
        """把工作、短期和长期记忆的实际使用情况写入 Runtime 轨迹。"""

        context = getattr(self, "_memory_context", {})
        recent = context.get("recent_runs", [])
        same_commit = context.get("same_commit_runs", [])
        return RuntimeEvent(
            event_type="memory.recalled",
            message=f"Recalled {len(recent)} previous review summaries",
            data={
                "runtime": self.runtime_name,
                "working_memory": "current review files, findings, and events",
                "short_term_same_commit_runs": len(same_commit),
                "long_term_recent_runs": len(recent),
            },
        )

    def apply_memory_context(self, findings: list[ReviewFinding]) -> None:
        """为重复出现的规则和文件增加历史命中次数，供报告与模型顾问参考。"""

        context = getattr(self, "_memory_context", {})
        recent = context.get("recent_runs", [])
        same_commit_count = len(context.get("same_commit_runs", []))
        for finding in findings:
            rule_hits = 0
            file_hits = 0
            pair_hits = 0
            for record in recent:
                rules = set(record.get("finding_rules", []))
                files = set(record.get("finding_files", []))
                pairs = {
                    (str(item.get("rule_id")), str(item.get("file_path")))
                    for item in record.get("findings", [])
                    if isinstance(item, dict)
                }
                rule_hits += finding.rule_id in rules
                file_hits += finding.file_path in files
                pair_hits += (finding.rule_id, finding.file_path) in pairs
            if rule_hits or file_hits:
                finding.metadata["memory"] = {
                    "previous_rule_hits": rule_hits,
                    "previous_file_hits": file_hits,
                    "previous_same_finding_hits": pair_hits,
                    "same_commit_review_count": same_commit_count,
                }

    @abstractmethod
    def analyze(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
    ) -> RuntimeAnalysis:
        """收集证据并返回归一化 Finding，禁止修改仓库。"""

    def repair(
        self,
        worktree: Path,
        findings: list[ReviewFinding],
        *,
        run_tests: bool,
        run_ruff: bool,
        fixer: Any,
        verifier: Any,
    ) -> RuntimeRepair:
        """在审批后的隔离 Worktree 中运行 Agent 修复循环。"""

        raise NotImplementedError(f"{self.runtime_name} does not implement agent repair")
