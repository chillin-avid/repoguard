"""实现 RepoGuard 的 Native 自研 Agent Runtime   这个脚本主要负责“怎样组织 Agent 完成一次审查或修复”，具体工具的安全检查仍由 agent_core.py 负责"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..agent_core import (
    AgentRepairTools,
    OpenAIAgentConversation,
    ReviewAgentTools,
    deterministic_review,
    model_configured,
    run_conversation,
    safe_model_error,
)
from ..models import ReviewFinding, ReviewRequest, RuntimeEvent
from ..workspace import GitWorkspace
from .base import ReviewRuntime, RuntimeAnalysis, RuntimeRepair


def _enabled() -> bool:
    """判断 Native Agent 功能是否开启。"""
    return os.getenv("NATIVE_AGENT_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class NativeReviewRuntime(ReviewRuntime):
    """这是 RepoGuard 的 Native 自研 Agent Runtime。"""

    runtime_name = "native"

    def analyze(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
    ) -> RuntimeAnalysis:
        """使用 Native Agent 审查仓库，让模型自主调用工具、读取代码上下文并提交有真实证据的语义 Finding。"""

        started = RuntimeEvent(
            event_type="native_agent.started",
            message="Self-developed agent review started",
            data={"runtime": self.runtime_name, "loop": "model -> tool -> observation"},
        )
        if not _enabled() or not model_configured("NATIVE_AGENT"):
            files, findings, events = deterministic_review(
                workspace, request, runtime=self.runtime_name
            )
            self.apply_memory_context(findings)
            events = [started, self.memory_event(), *events]
            events.append(
                RuntimeEvent(
                    event_type="native_agent.degraded",
                    message="Agent model unavailable; deterministic evidence was retained",
                    data={"runtime": self.runtime_name},
                )
            )
            return RuntimeAnalysis(files=files, findings=findings, events=events)

        tools = ReviewAgentTools(workspace, request, runtime=self.runtime_name)
        memory = getattr(self, "_memory_context", {})

        def make_conversation() -> OpenAIAgentConversation:
            """为每次完整 Native Agent 尝试创建新的模型对话。"""
            return OpenAIAgentConversation(
                prefix="NATIVE_AGENT",
                system_prompt=(
                    "你是 RepoGuard 自研 Python 代码审查 Agent。你必须自主决定工具调用顺序，"
                    "先收集范围并运行适用的静态工具，再对高风险或不确定问题读取上下文、搜索"
                    "定义和调用关系。发现静态规则未覆盖的真实语义风险时必须调用 submit_finding；"
                    "若调查结论只是补充已有静态 Finding，填写 related_finding_id 合并，"
                    "同位置但属于不同问题时不要关联；只有简单修复不足时才设置 requires_agent_repair。"
                    "静态工具返回 recommended_skills 时，先调用 load_skill 读取相关领域说明，再形成结论。"
                    "证据必须逐字来自代码。无论静态工具是否发现问题，都必须至少调用一次 "
                    "read_code_context（可从收集到的第一个文件第 1 行开始），不得只运行静态"
                    "工具就结束。run_policy_review 若返回 RG000 语法错误，必须对每个对应文件"
                    "调用 read_code_context，结合错误位置检查其他明显语法问题；补充结论必须"
                    "引用真实代码，且不得声称已经穷尽该文件的全部语法错误。不得修改仓库。"
                    "完成后调用 finish_review。"
                ),
                user_prompt=(
                    "审查当前 Git 仓库。Ruff="
                    f"{request.include_ruff}。审查范围={request.scope.value}。"
                    "请输出结构化证据并用中文总结。历史记忆摘要："
                    + json.dumps(memory, ensure_ascii=False)[:5000]
                ),
                tools=tools.tool_specs,
            )

        events = [started, self.memory_event()]
        try:
            required = {"collect_scope", "run_policy_review", "read_code_context"}
            if request.include_ruff:
                required.add("run_ruff_review")
            conversation: OpenAIAgentConversation | None = None
            turns = 0
            summary = ""
            last_error: Exception | None = None
            total_runs = max(1, int(os.getenv("NATIVE_AGENT_RUN_RETRIES", "3")))
            for run_number in range(1, total_runs + 1):
                conversation = make_conversation()
                try:
                    turns, summary = run_conversation(
                        conversation,
                        tools,
                        max_turns=int(os.getenv("NATIVE_AGENT_MAX_TURNS", "12")),
                    )
                    missing = required - tools.called_tools
                    if missing:
                        raise RuntimeError(
                            "Native agent omitted required evidence tools: "
                            + ", ".join(sorted(missing))
                        )
                    unread_syntax_files = tools.unread_syntax_error_files()
                    if unread_syntax_files:
                        raise RuntimeError(
                            "Native agent omitted syntax-error file context: "
                            + ", ".join(sorted(unread_syntax_files))
                        )
                    break
                except Exception as exc:
                    last_error = exc
                    events.append(
                        RuntimeEvent(
                            event_type="native_agent.retry",
                            message=f"Review agent run {run_number} failed; retrying",
                            data={
                                "runtime": self.runtime_name,
                                "run": run_number,
                                "error": safe_model_error(exc, "NATIVE_AGENT"),
                            },
                        )
                    )
                    conversation = None
                    if run_number < total_runs:
                        time.sleep(run_number)
            if conversation is None:
                raise last_error or RuntimeError("Native review agent produced no result")
            findings = tools.findings(agent_completed=True)
            self.apply_memory_context(findings)
            events.extend(tools.events)
            events.append(
                RuntimeEvent(
                    event_type="native_agent.completed",
                    message=summary or f"Agent completed in {turns} turns",
                    data={
                        "runtime": self.runtime_name,
                        "turns": turns,
                        "model": conversation.model,
                        "called_tools": sorted(tools.called_tools),
                        "agent_findings": len(tools.agent_findings),
                    },
                )
            )
            return RuntimeAnalysis(files=tools.files, findings=findings, events=events)
        except Exception as exc:
            files, findings, fallback_events = deterministic_review(
                workspace, request, runtime=self.runtime_name
            )
            self.apply_memory_context(findings)
            events.extend(tools.events)
            events.extend(fallback_events)
            events.append(
                RuntimeEvent(
                    event_type="native_agent.degraded",
                    message="Agent loop failed; deterministic evidence was retained",
                    data={
                        "runtime": self.runtime_name,
                        "error_type": type(exc).__name__,
                        "error": safe_model_error(exc, "NATIVE_AGENT"),
                    },
                )
            )
            return RuntimeAnalysis(files=files, findings=findings, events=events)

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
        """在隔离 Worktree 中运行 Native 自研修复 Agent，根据人工批准的 Finding 修改代码，并把真实验证错误反馈给模型进行重试。"""

        tools = AgentRepairTools(
            worktree,
            findings,
            runtime=self.runtime_name,
            verifier=verifier,
            fixer=fixer,
            run_tests=run_tests,
            run_ruff=run_ruff,
        )
        events = [
            RuntimeEvent(
                event_type="native_agent.repair.started",
                message="Self-developed agent repair started",
                data={"runtime": self.runtime_name},
            )
        ]
        if not _enabled() or not model_configured("NATIVE_AGENT"):
            if tools.requires_agent_patch:
                raise RuntimeError(
                    "Native Agent model is unavailable, but this approval requires an Agent patch"
                )
            tools.execute("apply_deterministic_fixes", {})
            verification = tools.ensure_final_verification()
            events.extend(tools.events)
            events.append(
                RuntimeEvent(
                    event_type="native_agent.repair.degraded",
                    message="Agent model unavailable; only approved deterministic fixes ran",
                    data={"runtime": self.runtime_name},
                )
            )
            return RuntimeRepair(
                changed_files=sorted(tools.changed_files),
                verification=verification,
                events=events,
                attempts=0,
            )

        def make_conversation() -> OpenAIAgentConversation:
            """读取获批 Finding 和修复工具定义"""
            return OpenAIAgentConversation(
                prefix="NATIVE_AGENT",
                system_prompt=(
                    "你是 RepoGuard 自研修复 Agent。只能使用提供的审批范围工具。先读取获批文件；"
                    "若 Finding.metadata 中存在 user_repair_instruction，必须按该返工要求实现。"
                    "再从工具参数允许的名称中调用 load_skill，读取与本次 Finding 相关的修复说明。"
                    "先调用 apply_deterministic_fixes；若返回 deferred_to_agent，必须使用 "
                    "submit_patch 对全部获批 Finding 提交一份统一补丁。"
                    "read_approved_files 会说明本轮是否允许创建一份编号回归测试；允许时由你根据"
                    "问题依赖自主决定是否创建，只能使用返回的精确路径，不要为每条 Finding 机械拆分。"
                    "每次修改后调用 run_verification；失败时根据真实错误修正，最多提交两次补丁。"
                    "验证通过后调用 finish_repair。禁止访问或修改未获批文件。"
                ),
                user_prompt="修复这些已人工批准的 Finding："
                + json.dumps(
                    [item.model_dump(mode="json") for item in findings],
                    ensure_ascii=False,
                )[:12000],
                tools=tools.tool_specs,
            )

        try:
            turns = 0
            last_error: Exception | None = None
            completed = False
            total_runs = max(1, int(os.getenv("NATIVE_AGENT_RUN_RETRIES", "3")))
            for run_number in range(1, total_runs + 1):
                conversation = make_conversation()
                try:
                    turns, _summary = run_conversation(
                        conversation,
                        tools,
                        max_turns=int(os.getenv("NATIVE_AGENT_REPAIR_MAX_TURNS", "12")),
                    )
                    completed = True
                    break
                except Exception as exc:
                    last_error = exc
                    events.append(
                        RuntimeEvent(
                            event_type="native_agent.repair.retry",
                            message=f"Repair agent run {run_number} failed; retrying",
                            data={
                                "runtime": self.runtime_name,
                                "run": run_number,
                                "error": safe_model_error(exc, "NATIVE_AGENT"),
                            },
                        )
                    )
                    if run_number < total_runs:
                        time.sleep(run_number)
            if not completed:
                raise last_error or RuntimeError("Native repair agent produced no result")
            verification = tools.ensure_final_verification()
            events.extend(tools.events)
            events.append(
                RuntimeEvent(
                    event_type="native_agent.repair.completed",
                    message="Self-developed agent repair loop completed",
                    data={
                        "runtime": self.runtime_name,
                        "turns": turns,
                        "patch_submissions": tools.patch_submissions,
                        "passed": verification.passed,
                    },
                )
            )
            return RuntimeRepair(
                changed_files=sorted(tools.changed_files),
                verification=verification,
                events=events,
                attempts=tools.patch_submissions,
            )
        except Exception as exc:
            events.extend(tools.events)
            events.append(
                RuntimeEvent(
                    event_type="native_agent.repair.failed",
                    message="Self-developed agent repair failed",
                    data={
                        "runtime": self.runtime_name,
                        "error": safe_model_error(exc, "NATIVE_AGENT"),
                    },
                )
            )
            raise RuntimeError(
                "Native agent repair failed: " + safe_model_error(exc, "NATIVE_AGENT")
            ) from exc
