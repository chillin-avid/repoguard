"""实现 RepoGuard 的 LangGraph Agent Runtime"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, TypedDict

from ..agent_core import (
    AgentRepairTools,
    OpenAIAgentConversation,
    ReviewAgentTools,
    ToolInvocation,
    deterministic_review,
    model_configured,
    safe_model_error,
)
from ..models import ReviewFinding, ReviewRequest, RuntimeEvent
from ..workspace import GitWorkspace
from .base import ReviewRuntime, RuntimeAnalysis, RuntimeRepair


def _enabled() -> bool:
    """判断 LangGraph Agent 是否启用。"""
    return os.getenv("LANGGRAPH_AGENT_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class AgentGraphState(TypedDict, total=False):
    """这是 LangGraph 状态图在节点之间传递的状态结构。"""

    pending: list[ToolInvocation]
    turns: int
    done: bool
    events: list[RuntimeEvent]


class LangGraphReviewRuntime(ReviewRuntime):
    """这是使用 LangGraph 状态图实现的代码审查与修复 Agent Runtime。"""

    runtime_name = "langgraph"

    @staticmethod
    def _graph_components() -> tuple[Any, Any, Any]:
        """延迟导入 LangGraph 需要的状态图类和起止节点标识，并返回给后续建图逻辑。"""
        try:
            from langgraph.graph import END, START, StateGraph
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "LangGraph runtime is not installed. Install requirements-frameworks.txt."
            ) from exc
        return StateGraph, START, END

    def _run_graph(
        self,
        conversation: OpenAIAgentConversation,
        tools: ReviewAgentTools | AgentRepairTools,
        *,
        max_turns: int,
        phase: str,
    ) -> AgentGraphState:
        """构建并执行通用的 LangGraph Agent 状态图。"""

        StateGraph, START, END = self._graph_components()

        def decide_node(state: AgentGraphState) -> dict[str, Any]:
            """让模型根据当前工作记忆决定下一步是否调用工具。"""
            invocations = conversation.decide()
            events = [
                RuntimeEvent(
                    event_type="langgraph.agent.decision",
                    message=(
                        "Model requested "
                        + (", ".join(item.name for item in invocations) or "completion")
                    ),
                    data={
                        "runtime": self.runtime_name,
                        "node": "agent_decide",
                        "phase": phase,
                    },
                )
            ]
            return {
                "pending": invocations,
                "done": not invocations,
                "events": [*state.get("events", []), *events],
            }

        def execute_node(state: AgentGraphState) -> dict[str, Any]:
            """执行模型请求的所有工具，并把结果写回模型工作记忆。"""
            for invocation in state.get("pending", []):
                result = tools.execute(invocation.name, invocation.arguments)
                conversation.observe(invocation, result)
            turns = state.get("turns", 0) + 1
            done = bool(getattr(tools, "finished", False)) or turns >= max_turns
            return {
                "pending": [],
                "turns": turns,
                "done": done,
                "events": [
                    *state.get("events", []),
                    RuntimeEvent(
                        event_type="langgraph.agent.observed",
                        message=f"Tool results added to working memory at turn {turns}",
                        data={
                            "runtime": self.runtime_name,
                            "node": "execute_tools",
                            "phase": phase,
                        },
                    ),
                ],
            }

        def route_after_decide(state: AgentGraphState) -> str:
            """决定模型完成决策后进入工具节点还是结束节点。"""
            return "finalize" if state.get("done") else "execute_tools"

        def route_after_tools(state: AgentGraphState) -> str:
            """决定工具执行完成后继续让模型决策还是结束状态图。"""
            return "finalize" if state.get("done") else "agent_decide"

        def finalize_node(state: AgentGraphState) -> dict[str, Any]:
            """在状态图结束前添加统一的完成事件。"""
            return {
                "events": [
                    *state.get("events", []),
                    RuntimeEvent(
                        event_type="runtime.completed",
                        message=f"LangGraph {phase} graph completed",
                        data={
                            "runtime": self.runtime_name,
                            "node": "finalize",
                            "phase": phase,
                            "turns": state.get("turns", 0),
                        },
                    ),
                ]
            }

        graph = StateGraph(AgentGraphState)
        graph.add_node("agent_decide", decide_node)
        graph.add_node("execute_tools", execute_node)
        graph.add_node("finalize", finalize_node)
        graph.add_edge(START, "agent_decide")
        graph.add_conditional_edges(
            "agent_decide",
            route_after_decide,
            {"execute_tools": "execute_tools", "finalize": "finalize"},
        )
        graph.add_conditional_edges(
            "execute_tools",
            route_after_tools,
            {"agent_decide": "agent_decide", "finalize": "finalize"},
        )
        graph.add_edge("finalize", END)
        return graph.compile().invoke({"turns": 0, "done": False, "events": []})

    def analyze(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
    ) -> RuntimeAnalysis:
        """使用 LangGraph 状态图运行代码审查 Agent，让模型在决策节点和工具节点之间循环，并返回结构化 Finding 和运行事件。"""

        started = RuntimeEvent(
            event_type="langgraph.started",
            message="LangGraph agent review started",
            data={
                "runtime": self.runtime_name,
                "graph": "agent_decide <-> execute_tools -> finalize",
            },
        )
        if not _enabled() or not model_configured("LANGGRAPH_AGENT"):
            files, findings, events = deterministic_review(
                workspace, request, runtime=self.runtime_name
            )
            self.apply_memory_context(findings)
            events = [started, self.memory_event(), *events]
            events.append(
                RuntimeEvent(
                    event_type="langgraph.agent.degraded",
                    message="Agent model unavailable; deterministic evidence was retained",
                    data={"runtime": self.runtime_name},
                )
            )
            return RuntimeAnalysis(files=files, findings=findings, events=events)

        tools = ReviewAgentTools(workspace, request, runtime=self.runtime_name)

        def make_conversation() -> OpenAIAgentConversation:
            return OpenAIAgentConversation(
                prefix="LANGGRAPH_AGENT",
                system_prompt=(
                    "你是 LangGraph 驱动的 Python 代码审查 Agent。状态图会在模型决策和工具执行"
                    "之间循环。自主运行静态工具、读取高风险上下文、搜索跨文件调用，并通过"
                    "submit_finding 提交证据真实存在的语义风险。若只是补充已有静态 Finding，"
                    "填写 related_finding_id；同位置但不同问题不要关联，只有简单修复不足时才"
                    "设置 requires_agent_repair。无论静态结果是否为空，都必须"
                    "在静态结果给出 recommended_skills 时调用 load_skill 读取相关领域说明；"
                    "至少调用一次 read_code_context，可从第一个文件第 1 行开始；不得只运行"
                    "静态工具就结束。run_policy_review 若返回 RG000 语法错误，必须对每个对应"
                    "文件调用 read_code_context，结合错误位置检查其他明显语法问题；补充结论"
                    "必须引用真实代码，且不得声称已经穷尽该文件的全部语法错误。完成后调用 "
                    "finish_review。"
                ),
                user_prompt=(
                    f"审查范围={request.scope.value}，Ruff={request.include_ruff}。历史记忆："
                    + json.dumps(getattr(self, "_memory_context", {}), ensure_ascii=False)[:5000]
                ),
                tools=tools.tool_specs,
            )

        events = [started, self.memory_event()]
        try:
            required = {"collect_scope", "run_policy_review", "read_code_context"}
            if request.include_ruff:
                required.add("run_ruff_review")
            result: AgentGraphState | None = None
            conversation: OpenAIAgentConversation | None = None
            last_error: Exception | None = None
            total_runs = max(1, int(os.getenv("LANGGRAPH_AGENT_RUN_RETRIES", "3")))
            for run_number in range(1, total_runs + 1):
                conversation = make_conversation()
                try:
                    candidate = self._run_graph(
                        conversation,
                        tools,
                        max_turns=int(os.getenv("LANGGRAPH_AGENT_MAX_TURNS", "12")),
                        phase="review",
                    )
                    missing = required - tools.called_tools
                    if missing:
                        raise RuntimeError(
                            "LangGraph agent omitted required evidence tools: "
                            + ", ".join(sorted(missing))
                        )
                    unread_syntax_files = tools.unread_syntax_error_files()
                    if unread_syntax_files:
                        raise RuntimeError(
                            "LangGraph agent omitted syntax-error file context: "
                            + ", ".join(sorted(unread_syntax_files))
                        )
                    result = candidate
                    break
                except Exception as exc:
                    last_error = exc
                    events.append(
                        RuntimeEvent(
                            event_type="langgraph.agent.retry",
                            message=f"Review graph run {run_number} failed; retrying",
                            data={
                                "runtime": self.runtime_name,
                                "run": run_number,
                                "error": safe_model_error(exc, "LANGGRAPH_AGENT"),
                            },
                        )
                    )
                    conversation = None
                    if run_number < total_runs:
                        time.sleep(run_number)
            if result is None or conversation is None:
                raise last_error or RuntimeError("LangGraph review produced no result")
            findings = tools.findings(agent_completed=True)
            self.apply_memory_context(findings)
            events.extend(result.get("events", []))
            events.extend(tools.events)
            events.append(
                RuntimeEvent(
                    event_type="langgraph.agent.completed",
                    message=conversation.last_text or "LangGraph agent review completed",
                    data={
                        "runtime": self.runtime_name,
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
                    event_type="langgraph.agent.degraded",
                    message="LangGraph agent failed; deterministic evidence was retained",
                    data={
                        "runtime": self.runtime_name,
                        "error_type": type(exc).__name__,
                        "error": safe_model_error(exc, "LANGGRAPH_AGENT"),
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
        """使用 LangGraph 状态图执行审批后的代码修复，让模型在修复、验证和再次决策之间循环。"""

        tools = AgentRepairTools(
            worktree,
            findings,
            runtime=self.runtime_name,
            verifier=verifier,
            fixer=fixer,
            run_tests=run_tests,
            run_ruff=run_ruff,
        )
        if not _enabled() or not model_configured("LANGGRAPH_AGENT"):
            if tools.requires_agent_patch:
                raise RuntimeError(
                    "LangGraph Agent model is unavailable, but this approval requires an Agent patch"
                )
            tools.execute("apply_deterministic_fixes", {})
            verification = tools.ensure_final_verification()
            return RuntimeRepair(
                changed_files=sorted(tools.changed_files),
                verification=verification,
                events=[
                    *tools.events,
                    RuntimeEvent(
                        event_type="langgraph.agent.repair.degraded",
                        message="Agent model unavailable; only deterministic fixes ran",
                        data={"runtime": self.runtime_name},
                    ),
                ],
            )

        def make_conversation() -> OpenAIAgentConversation:
            return OpenAIAgentConversation(
                prefix="LANGGRAPH_AGENT",
                system_prompt=(
                    "你是 LangGraph 修复 Agent。读取获批文件并调用确定性修复工具；如果返回 "
                    "Finding.metadata 中的 user_repair_instruction 是当前返工要求，必须优先满足。"
                    "deferred_to_agent，必须用 submit_patch 对全部获批 Finding 提交一份统一补丁。"
                    "修改前先调用 load_skill 读取本次 Finding 对应的修复和验证说明，"
                    "read_approved_files 若返回编号测试路径，可根据问题依赖自主决定是否创建，"
                    "只能使用该精确路径，不要逐条 Finding 拆分测试。"
                    "再调用 run_verification。验证失败时状态图会回到决策节点，你必须根据真实错误"
                    "调整补丁；验证通过后调用 finish_repair。"
                ),
                user_prompt="已批准 Findings："
                + json.dumps(
                    [item.model_dump(mode="json") for item in findings],
                    ensure_ascii=False,
                )[:12000],
                tools=tools.tool_specs,
            )

        try:
            retry_events: list[RuntimeEvent] = []
            result: AgentGraphState | None = None
            last_error: Exception | None = None
            total_runs = max(1, int(os.getenv("LANGGRAPH_AGENT_RUN_RETRIES", "3")))
            for run_number in range(1, total_runs + 1):
                conversation = make_conversation()
                try:
                    result = self._run_graph(
                        conversation,
                        tools,
                        max_turns=int(os.getenv("LANGGRAPH_AGENT_REPAIR_MAX_TURNS", "12")),
                        phase="repair",
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    retry_events.append(
                        RuntimeEvent(
                            event_type="langgraph.agent.repair.retry",
                            message=f"Repair graph run {run_number} failed; retrying",
                            data={
                                "runtime": self.runtime_name,
                                "run": run_number,
                                "error": safe_model_error(exc, "LANGGRAPH_AGENT"),
                            },
                        )
                    )
                    if run_number < total_runs:
                        time.sleep(run_number)
            if result is None:
                raise last_error or RuntimeError("LangGraph repair produced no result")
            verification = tools.ensure_final_verification()
            return RuntimeRepair(
                changed_files=sorted(tools.changed_files),
                verification=verification,
                events=[*retry_events, *result.get("events", []), *tools.events],
                attempts=tools.patch_submissions,
            )
        except Exception as exc:
            raise RuntimeError(
                "LangGraph agent repair failed: " + safe_model_error(exc, "LANGGRAPH_AGENT")
            ) from exc
