"""审查、修复和用户追问之间的中心协调层。"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from .agent_core import OpenAIAgentConversation, model_configured, safe_model_error
from .models import (
    ApprovalRequest,
    CoordinatorMessage,
    ReviewFollowupRequest,
    ReviewRequest,
    ReviewRun,
    ReviewWorkflowMode,
    RuntimeEvent,
)
from .pipeline import ReviewService
from .report import localized_finding_copy, write_report


class CoordinatorAgentTools:
    """中心 Agent 的结构化读取、修复委派、返工和撤销工具。"""

    def __init__(self, service: ReviewService, run: ReviewRun) -> None:
        self.service = service
        self.run = run
        self.finished = False
        self.answer = ""

    @property
    def tool_specs(self) -> list[dict[str, Any]]:
        """返回中心 Agent 可用的 Finding、补丁和结束回答工具。"""

        def spec(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "additionalProperties": False,
                    },
                },
            }

        return [
            spec("list_findings", "读取本轮全部结构化 Finding 的编号和摘要。", {}),
            spec(
                "get_finding",
                "按稳定 finding_id 读取一条完整原始 Finding。",
                {"finding_id": {"type": "string"}},
            ),
            spec("get_patch_status", "读取真实 Diff、审批编号、验证状态和可撤销历史。", {}),
            spec(
                "delegate_repair",
                "按 finding_id 调用修复 Agent；验证通过后直接写回，不需要二次确认。",
                {
                    "finding_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "instruction": {"type": "string"},
                    "custom_repair": {"type": "boolean"},
                },
            ),
            spec(
                "undo_repair",
                "回退一个修复版本；可重复调用直到审查前代码。",
                {},
            ),
            spec(
                "finish_answer",
                "使用已经读取的结构化证据结束本轮中文回答。",
                {"answer": {"type": "string"}},
            ),
        ]

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """执行只读工具；任何未知工具或 Finding 编号都会被程序拒绝。"""

        if name == "list_findings":
            return {
                "count": len(self.run.findings),
                "findings": [
                    {
                        "index": index,
                        "finding_id": finding.finding_id,
                        "rule_id": finding.rule_id,
                        "title": finding.title,
                        "file_path": finding.file_path,
                        "line_start": finding.line_start,
                        "auto_fixable": finding.auto_fixable,
                    }
                    for index, finding in enumerate(self.run.findings, 1)
                ],
            }
        if name == "get_finding":
            finding_id = str(args.get("finding_id") or "").strip()
            finding = next(
                (item for item in self.run.findings if item.finding_id == finding_id),
                None,
            )
            if finding is None:
                raise KeyError(f"Unknown finding ID: {finding_id}")
            return finding.model_dump(mode="json")
        if name == "get_patch_status":
            patch = self.run.patch
            return {
                "status": self.run.status.value,
                "patch": patch.model_dump(mode="json") if patch else None,
                "history_count": len(self.run.patch_history),
            }
        if name == "delegate_repair":
            finding_ids = [
                str(item).strip()
                for item in (args.get("finding_ids") or [])
                if str(item).strip()
            ]
            instruction = str(args.get("instruction") or "").strip()
            if not finding_ids:
                raise ValueError("delegate_repair requires at least one finding_id")
            known = {item.finding_id for item in self.run.findings}
            unknown = sorted(set(finding_ids) - known)
            if unknown:
                raise KeyError(f"Unknown finding IDs: {', '.join(unknown)}")
            approval = ApprovalRequest(
                finding_ids=list(dict.fromkeys(finding_ids)),
                run_tests=True,
                run_ruff=self.run.request.include_ruff,
            )
            try:
                if self.run.status.value == "fixed":
                    self.run = self.service.revise_fix(
                        self.run.run_id,
                        approval,
                        repair_instruction=instruction,
                    )
                    action = "revised"
                else:
                    self.run = self.service.approve_and_fix(
                        self.run.run_id,
                        approval,
                        repair_instruction=instruction,
                        force_agent_patch=bool(args.get("custom_repair", False)),
                    )
                    action = "repaired"
            except Exception as exc:
                self.run = self.service.get(self.run.run_id)
                return {
                    "action": "repair_failed",
                    "status": self.run.status.value,
                    "error": str(exc)[:2000],
                }
            patch = self.run.patch
            return {
                "action": action,
                "status": self.run.status.value,
                "finding_ids": finding_ids,
                "verification_passed": bool(
                    patch and patch.verification and patch.verification.passed
                ),
                "applied_to_repository": bool(patch and patch.applied_to_repository),
                "changed_files": patch.changed_files if patch else [],
            }
        if name == "undo_repair":
            try:
                self.run = self.service.undo_fix(self.run.run_id)
            except Exception as exc:
                self.run = self.service.get(self.run.run_id)
                return {
                    "status": self.run.status.value,
                    "reverted": False,
                    "error": str(exc)[:2000],
                }
            return {
                "status": self.run.status.value,
                "reverted": True,
                "restored_to": (
                    "previous_revision"
                    if self.run.status.value == "fixed"
                    else "review_baseline"
                ),
                "remaining_undo_steps": (
                    len(self.run.patch_history) + 1
                    if self.run.status.value == "fixed"
                    else 0
                ),
                "changed_files": self.run.patch.changed_files if self.run.patch else [],
            }
        if name == "finish_answer":
            answer = str(args.get("answer") or "").strip()
            if not answer:
                raise ValueError("Coordinator answer cannot be blank")
            self.answer = answer[:8000]
            self.finished = True
            return {"finished": True}
        raise KeyError(f"Unknown coordinator tool: {name}")


class ReviewCoordinator:
    """统一接收用户请求，并把控制流交给审查 Agent 或修复 Agent。"""

    def __init__(self, service: ReviewService | None = None) -> None:
        self.service = service or ReviewService()

    def start(self, request: ReviewRequest) -> ReviewRun:
        """启动只审查或一键审查修复，并保存中心 Agent 的流程消息。"""

        run = self.service.review(request)
        mode = request.workflow_mode
        run.coordinator_messages.append(
            CoordinatorMessage(
                role="user",
                action=mode.value,
                content=(
                    "审查仓库并修复本轮全部可修复问题"
                    if mode == ReviewWorkflowMode.review_and_fix_all
                    else "只审查仓库，保留逐条审批"
                ),
            )
        )
        run.events.append(
            RuntimeEvent(
                event_type="coordinator.review.received",
                message=f"Coordinator received workflow mode {mode.value}",
                data={"workflow_mode": mode.value},
            )
        )
        self._persist(run)

        if mode == ReviewWorkflowMode.review_and_fix_all:
            finding_ids = [finding.finding_id for finding in run.findings if finding.auto_fixable]
            if finding_ids:
                run.events.append(
                    RuntimeEvent(
                        event_type="coordinator.handoff.review_to_repair",
                        message=f"Handed {len(finding_ids)} stored findings to repair",
                        data={"finding_ids": finding_ids},
                    )
                )
                self._persist(run)
                run = self.service.approve_and_fix(
                    run.run_id,
                    ApprovalRequest(
                        finding_ids=finding_ids,
                        run_tests=True,
                        run_ruff=request.include_ruff,
                    ),
                )
                run.coordinator_messages.append(
                    CoordinatorMessage(
                        role="assistant",
                        action="review_and_fix_completed",
                        finding_ids=finding_ids,
                        content=self._completion_message(run),
                    )
                )
            else:
                run.coordinator_messages.append(
                    CoordinatorMessage(
                        role="assistant",
                        action="review_completed",
                        content=(
                            f"审查已完成，共发现 {len(run.findings)} 个问题；"
                            "当前没有具备受控修复路径的 Finding。"
                        ),
                    )
                )
        else:
            run.coordinator_messages.append(
                CoordinatorMessage(
                    role="assistant",
                    action="review_completed",
                    finding_ids=[item.finding_id for item in run.findings],
                    content=(
                        f"审查已完成，共发现 {len(run.findings)} 个问题。"
                        "完整 Finding 已按原始结构展示，可逐条选择修复。"
                    ),
                )
            )
        return self._persist(run)

    def repair_selected(self, run_id: str, approval: ApprovalRequest) -> ReviewRun:
        """把用户明确勾选的 Finding ID交给修复 Agent，不经过自然语言转述。"""

        run = self.service.get(run_id)
        run.coordinator_messages.append(
            CoordinatorMessage(
                role="user",
                action="repair_selected",
                finding_ids=approval.finding_ids,
                content=f"修复选中的 {len(approval.finding_ids)} 个 Finding",
            )
        )
        run.events.append(
            RuntimeEvent(
                event_type="coordinator.handoff.selected_to_repair",
                message=f"Handed {len(approval.finding_ids)} selected findings to repair",
                data={"finding_ids": approval.finding_ids},
            )
        )
        self._persist(run)
        run = self.service.approve_and_fix(run_id, approval)
        run.coordinator_messages.append(
            CoordinatorMessage(
                role="assistant",
                action="repair_completed",
                finding_ids=approval.finding_ids,
                content=self._completion_message(run),
            )
        )
        return self._persist(run)

    def answer(self, run_id: str, request: ReviewFollowupRequest) -> ReviewRun:
        """在同一对话中解释、委派修复、返工或撤销。"""

        run = self.service.get(run_id)
        selected = self._validate_finding_ids(run, request.finding_ids)
        run.coordinator_messages.append(
            CoordinatorMessage(
                role="user",
                action="question",
                finding_ids=selected,
                content=request.message,
            )
        )
        try:
            if _coordinator_model_enabled() and model_configured("NATIVE_AGENT"):
                answer, run = self._model_answer(run, request, selected)
            else:
                answer, run = self._fallback_action(run, request, selected)
        except Exception as exc:
            run = self.service.get(run_id)
            run.events.append(
                RuntimeEvent(
                    event_type="coordinator.agent.degraded",
                    message="Coordinator model failed; structured fallback was used",
                    data={"error": safe_model_error(exc, "NATIVE_AGENT")},
                )
            )
            answer = self._fallback_answer(run, request.message, selected)
        run.coordinator_messages.append(
            CoordinatorMessage(
                role="assistant",
                action="answer",
                finding_ids=selected,
                content=answer,
            )
        )
        return self._persist(run)

    def _model_answer(
        self,
        run: ReviewRun,
        request: ReviewFollowupRequest,
        selected: list[str],
    ) -> tuple[str, ReviewRun]:
        """运行中心 Agent Function Calling 循环。"""

        tools = CoordinatorAgentTools(self.service, run)
        recent = [item.model_dump(mode="json") for item in run.coordinator_messages[-8:]]
        conversation = OpenAIAgentConversation(
            prefix="NATIVE_AGENT",
            system_prompt=(
                "你是 RepoGuard 中心协调 Agent，负责理解用户意图并调用审查修复工具。"
                "先调用工具读取真实数据；涉及具体问题时必须按 finding_id 调用 get_finding。"
                "用户明确要求修复或返工时直接调用 delegate_repair，不得再次要求确认；"
                "用户明确要求撤销时调用 undo_repair。指定新改法时 custom_repair=true。"
                "如果要求修复的问题不属于当前任何 Finding，不得猜测或强行关联，"
                "应提示用户切换到编程模式处理新的代码修改需求。"
                "undo_repair 每次只回退一个修复版本，用户要求继续撤销时可再次调用。"
                "仅提问时读取证据后回答，不得声称执行了工具结果之外的操作。"
                "回答完成后必须调用 finish_answer。"
            ),
            user_prompt=(
                f"当前 run_id={run.run_id}，状态={run.status.value}，用户选中的 Finding="
                f"{json.dumps(selected, ensure_ascii=False)}。用户问题：{request.message}\n"
                "最近对话：" + json.dumps(recent, ensure_ascii=False)[:6000]
            ),
            tools=tools.tool_specs,
        )
        for _turn in range(6):
            invocations = conversation.decide()
            if not invocations:
                break
            for invocation in invocations:
                result = tools.execute(invocation.name, invocation.arguments)
                conversation.observe(invocation, result)
            if tools.finished:
                break
        if tools.answer:
            return tools.answer, tools.run
        if conversation.last_text.strip():
            return conversation.last_text.strip()[:8000], tools.run
        raise RuntimeError("Coordinator Agent returned no answer")

    def _fallback_action(
        self,
        run: ReviewRun,
        request: ReviewFollowupRequest,
        selected: list[str],
    ) -> tuple[str, ReviewRun]:
        question = request.message
        if any(word in question for word in ("撤销", "回退", "恢复修改前")):
            reverted = self.service.undo_fix(run.run_id)
            if reverted.status.value == "fixed":
                return "已撤销最近一次返工，恢复到上一个已验证修复版本。", reverted
            return "已撤销首版修复，仓库已恢复到审查前代码。", reverted
        repair_words = ("修复", "重新改", "重做", "改一下", "换一种")
        question_words = ("为什么", "怎么", "如何", "是否", "能否", "解释", "原理")
        ids = selected or self._ids_mentioned_in_question(run, question)
        if (
            ids
            and any(word in question for word in repair_words)
            and not any(word in question for word in question_words)
        ):
            approval = ApprovalRequest(
                finding_ids=ids,
                run_tests=True,
                run_ruff=run.request.include_ruff,
            )
            if run.status.value == "fixed":
                raise RuntimeError("中心模型不可用，无法理解并执行自定义返工要求")
            repaired = self.service.approve_and_fix(run.run_id, approval)
            return self._completion_message(repaired), repaired
        if (
            not ids
            and any(word in question for word in repair_words)
            and not any(word in question for word in question_words)
        ):
            return (
                "这条修改请求没有对应到明确的 Finding。"
                "如果指的是已有问题，请勾选或写明编号；"
                "如果是审查未发现的新问题，请切换到编程模式修改已有仓库。",
                run,
            )
        return self._fallback_answer(run, question, selected), run

    def _fallback_answer(self, run: ReviewRun, question: str, selected: list[str]) -> str:
        """模型不可用时按原始 Finding 生成可审计回答，不猜测代码事实。"""

        ids = selected or self._ids_mentioned_in_question(run, question)
        if ids:
            by_id = {item.finding_id: item for item in run.findings}
            parts: list[str] = []
            for finding_id in ids:
                finding = by_id[finding_id]
                title, description, suggestion = localized_finding_copy(finding)
                parts.append(
                    f"{finding.finding_id}（{finding.rule_id}，{finding.file_path}:"
                    f"{finding.line_start}）是“{title}”。{description} 建议：{suggestion}"
                )
            return "\n\n".join(parts)
        patch = run.patch
        if patch and ("验证" in question or "测试" in question or "通过" in question):
            passed = bool(patch.verification and patch.verification.passed)
            return (
                f"当前任务状态为 {run.status.value}，修复后验证"
                f"{'已通过' if passed else '未通过或尚未完成'}。"
                f"本轮实际审批了 {len(patch.approved_finding_ids)} 个 Finding。"
            )
        return (
            f"当前任务状态为 {run.status.value}，共有 {len(run.findings)} 个结构化 Finding。"
            "请勾选具体 Finding 或在问题中写明 Finding ID，我会基于原始证据解释。"
        )

    @staticmethod
    def _validate_finding_ids(run: ReviewRun, finding_ids: list[str]) -> list[str]:
        """校验追问引用的 Finding 必须属于当前 ReviewRun。"""

        known = {item.finding_id for item in run.findings}
        unknown = sorted(set(finding_ids) - known)
        if unknown:
            raise KeyError(f"Unknown finding IDs: {', '.join(unknown)}")
        return list(dict.fromkeys(finding_ids))

    @staticmethod
    def _ids_mentioned_in_question(run: ReviewRun, question: str) -> list[str]:
        """降级回答只识别明确 ID 或“第 N 条”，不据关键词猜测 Finding。"""

        ids = [item.finding_id for item in run.findings if item.finding_id in question]
        for match in re.finditer(r"第\s*(\d+)\s*条", question):
            index = int(match.group(1)) - 1
            if 0 <= index < len(run.findings):
                ids.append(run.findings[index].finding_id)
        return list(dict.fromkeys(ids))

    @staticmethod
    def _completion_message(run: ReviewRun) -> str:
        """根据真实状态、Diff 和验证对象生成固定完成摘要。"""

        patch = run.patch
        approved = len(patch.approved_finding_ids) if patch else 0
        passed = bool(patch and patch.verification and patch.verification.passed)
        applied = bool(patch and patch.applied_to_repository)
        return (
            f"审查发现 {len(run.findings)} 个问题，本轮修复 {approved} 个；"
            f"验证{'通过' if passed else '未通过'}，补丁"
            f"{'已写回原仓库' if applied else '未写回原仓库'}。"
        )

    def _persist(self, run: ReviewRun) -> ReviewRun:
        """统一保存中心消息并重新生成与当前状态一致的 Markdown 报告。"""

        run.report_path = str(write_report(run, self.service.store.root))
        return self.service.store.save(run)


def _coordinator_model_enabled() -> bool:
    """中心 Agent 与 Native Agent 共用联网开关，自动测试可安全离线运行。"""

    return os.getenv("NATIVE_AGENT_ENABLED", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
