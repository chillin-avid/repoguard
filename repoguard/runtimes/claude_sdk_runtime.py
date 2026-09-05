"""实现 RepoGuard 的 Claude Agent SDK Runtime   把 RepoGuard 的审查和修复能力注册成进程内 MCP 工具，由 Claude Agent SDK 负责"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from ..agent_core import (
    AgentRepairTools,
    ReviewAgentTools,
    deterministic_review,
    safe_model_error,
)
from ..claude_router import (
    ClaudeConnection,
    claude_configuration_status,
    resolve_claude_connection,
)
from ..models import ReviewFinding, ReviewRequest, RuntimeEvent
from ..workspace import GitWorkspace
from .base import ReviewRuntime, RuntimeAnalysis, RuntimeRepair

__all__ = [
    "ClaudeConnection",
    "ClaudeSdkReviewRuntime",
    "claude_configuration_status",
    "resolve_claude_connection",
]


class ClaudeSdkReviewRuntime(ReviewRuntime):
    """这是 Claude Agent SDK 版本的审查与修复 Runtime。"""

    runtime_name = "claude_sdk"

    def analyze(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
    ) -> RuntimeAnalysis:
        started = RuntimeEvent(
            event_type="claude_sdk.started",
            message="Claude SDK autonomous tool review started",
            data={"runtime": self.runtime_name, "trust_boundary": "controlled MCP tools"},
        )
        try:
            connection = resolve_claude_connection()
            analysis, summary = asyncio.run(
                asyncio.wait_for(
                    self._run_agent(workspace, request, connection),
                    timeout=float(os.getenv("CLAUDE_SDK_TIMEOUT", "180")),
                )
            )
            self.apply_memory_context(analysis.findings)
            analysis.events.insert(0, started)
            analysis.events.insert(1, self.memory_event())
            analysis.events.append(
                RuntimeEvent(
                    event_type="claude_sdk.completed",
                    message=summary,
                    data={
                        "runtime": self.runtime_name,
                        "model": connection.model,
                        "connection_mode": connection.mode,
                        "agent_findings": sum(
                            item.source == "agent_semantic" for item in analysis.findings
                        ),
                    },
                )
            )
            return analysis
        except Exception as exc:
            files, findings, events = deterministic_review(
                workspace, request, runtime=self.runtime_name
            )
            self.apply_memory_context(findings)
            events = [started, self.memory_event(), *events]
            events.append(
                RuntimeEvent(
                    event_type="claude_sdk.degraded",
                    message="Claude SDK failed; deterministic evidence was retained",
                    data={
                        "runtime": self.runtime_name,
                        "error_type": type(exc).__name__,
                        "error": safe_model_error(exc),
                        "deterministic_findings_retained": len(findings),
                    },
                )
            )
            return RuntimeAnalysis(files=files, findings=findings, events=events)

    async def _run_agent(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
        connection: ClaudeConnection,
    ) -> tuple[RuntimeAnalysis, str]:
        """真正组装并执行 Claude SDK 审查 Agent，注册 MCP 工具、发送提示词、检查必需工具并整理结果。"""
        sdk = _load_sdk()
        tools = ReviewAgentTools(workspace, request, runtime=self.runtime_name)
        registered = self._review_mcp_tools(sdk["tool"], tools)
        summary, requested_events = await self._query_sdk(
            sdk,
            connection,
            workspace.root,
            registered,
            prompt=(
                "完成一次真正的 Python 仓库 Agent 审查。你必须自主调用 collect_scope、"
                "run_policy_review"
                + ("、run_ruff_review" if request.include_ruff else "")
                + "，并对高风险和语义不确定问题使用 read_code_context、search_code 调查。"
                "静态工具返回 recommended_skills 时调用 load_skill 读取相关领域说明；"
                "无论静态结果是否为空，都必须至少调用一次 read_code_context；"
                "run_policy_review 若返回 RG000 语法错误，必须对每个对应文件调用 "
                "read_code_context，结合错误位置检查其他明显语法问题；补充结论必须引用"
                "真实代码，且不得声称已经穷尽该文件的全部语法错误。"
                "发现静态工具没有覆盖且证据真实存在的风险时调用 submit_finding；如果只是补充"
                "已有静态 Finding，填写 related_finding_id 合并，同位置但不同问题不要关联，"
                "只有简单修复不足时才设置 requires_agent_repair。完成后调用"
                " finish_review，并用中文总结调查路径、确定性问题和语义候选。"
            ),
            system_prompt=(
                "Use only supplied RepoGuard MCP tools. You are an autonomous review agent: "
                "choose tools, inspect context, and submit evidence-bound findings. Never request "
                "filesystem or shell tools and never claim a repair during review."
            ),
            max_turns=int(os.getenv("CLAUDE_SDK_MAX_TURNS", "14")),
        )
        required = {"collect_scope", "run_policy_review", "read_code_context"}
        if request.include_ruff:
            required.add("run_ruff_review")
        missing = required - tools.called_tools
        if missing:
            raise RuntimeError(
                "Claude SDK omitted required evidence tools: " + ", ".join(sorted(missing))
            )
        unread_syntax_files = tools.unread_syntax_error_files()
        if unread_syntax_files:
            raise RuntimeError(
                "Claude SDK omitted syntax-error file context: "
                + ", ".join(sorted(unread_syntax_files))
            )
        findings = tools.findings(agent_completed=True)
        return (
            RuntimeAnalysis(
                files=tools.files,
                findings=findings,
                events=[*requested_events, *tools.events],
            ),
            summary,
        )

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
        """运行 Claude SDK 的审批范围修复 Agent，在隔离 Worktree 中修改代码并返回真实验证结果。"""

        tools = AgentRepairTools(
            worktree,
            findings,
            runtime=self.runtime_name,
            verifier=verifier,
            fixer=fixer,
            run_tests=run_tests,
            run_ruff=run_ruff,
        )
        try:
            connection = resolve_claude_connection()
            summary, requested_events = asyncio.run(
                asyncio.wait_for(
                    self._run_repair_agent(worktree, findings, connection, tools),
                    timeout=float(os.getenv("CLAUDE_SDK_REPAIR_TIMEOUT", "300")),
                )
            )
            verification = tools.ensure_final_verification()
            return RuntimeRepair(
                changed_files=sorted(tools.changed_files),
                verification=verification,
                events=[
                    *requested_events,
                    *tools.events,
                    RuntimeEvent(
                        event_type="claude_sdk.repair.completed",
                        message=summary or "Claude SDK repair completed",
                        data={
                            "runtime": self.runtime_name,
                            "patch_submissions": tools.patch_submissions,
                            "passed": verification.passed,
                        },
                    ),
                ],
                attempts=tools.patch_submissions,
            )
        except Exception as exc:
            # Offline fallback may still safely complete deterministic approved edits.
            if all(
                item.metadata.get("fix_strategy", "deterministic") == "deterministic"
                for item in findings
            ):
                tools.execute("apply_deterministic_fixes", {})
                verification = tools.ensure_final_verification()
                return RuntimeRepair(
                    changed_files=sorted(tools.changed_files),
                    verification=verification,
                    events=[
                        *tools.events,
                        RuntimeEvent(
                            event_type="claude_sdk.repair.degraded",
                            message="Claude unavailable; deterministic approved fixes ran",
                            data={"runtime": self.runtime_name, "error": safe_model_error(exc)},
                        ),
                    ],
                )
            raise RuntimeError("Claude SDK agent repair failed: " + safe_model_error(exc)) from exc

    async def _run_repair_agent(
        self,
        worktree: Path,
        findings: list[ReviewFinding],
        connection: ClaudeConnection,
        tools: AgentRepairTools,
    ) -> tuple[str, list[RuntimeEvent]]:
        """组装并运行 Claude SDK 修复 Agent，注册修复 MCP 工具并检查关键修复步骤是否执行。"""
        sdk = _load_sdk()
        registered = self._repair_mcp_tools(sdk["tool"], tools)
        summary, events = await self._query_sdk(
            sdk,
            connection,
            worktree,
            registered,
            prompt=(
                "修复以下已经人工批准的 Findings："
                + json.dumps(
                    [item.model_dump(mode="json") for item in findings],
                    ensure_ascii=False,
                )[:12000]
                + "。Finding.metadata 中如有 user_repair_instruction，必须按该返工要求实现"
                + "。先调用 read_approved_files，再调用 load_skill 读取工具参数允许的相关说明。"
                "read_approved_files 若返回编号测试路径，可根据问题依赖自主决定是否创建；"
                "只能使用该精确路径，不要逐条 Finding 拆分测试。"
                "先调用 apply_deterministic_fixes；若返回 deferred_to_agent，必须调用 "
                "submit_patch 对全部获批 Finding 提交一份统一补丁。修改后必须调用 "
                "run_verification；验证失败时根据真实错误继续修正，验证通过后调用 finish_repair。"
            ),
            system_prompt=(
                "Use only supplied RepoGuard repair MCP tools. Mutation is permitted only through "
                "submit_patch/apply_deterministic_fixes inside the approved isolated worktree. "
                "Never request shell or filesystem tools."
            ),
            max_turns=int(os.getenv("CLAUDE_SDK_REPAIR_MAX_TURNS", "16")),
        )
        required = {"read_approved_files", "run_verification"}
        missing = required - tools.called_tools
        if missing:
            raise RuntimeError(
                "Claude repair agent omitted required tools: " + ", ".join(sorted(missing))
            )
        return summary, events

    @staticmethod
    def _review_mcp_tools(tool: Any, tools: ReviewAgentTools) -> list[Any]:
        """把 ReviewAgentTools 中的审查能力包装成 Claude Agent SDK 能识别的异步 MCP 工具。"""
        schemas = _schemas(tools.tool_specs)

        @tool("collect_scope", "收集本次审查范围内的 Python 文件。", schemas["collect_scope"])
        async def collect_scope(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "collect_scope", args)

        @tool("run_policy_review", "运行 RepoGuard 项目策略检查。", schemas["run_policy_review"])
        async def run_policy_review(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "run_policy_review", args)

        @tool("run_ruff_review", "运行 Ruff 安全和质量检查。", schemas["run_ruff_review"])
        async def run_ruff_review(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "run_ruff_review", args)

        @tool("read_code_context", "读取指定行附近的代码。", schemas["read_code_context"])
        async def read_code_context(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "read_code_context", args)

        @tool("search_code", "搜索定义、变量和调用关系。", schemas["search_code"])
        async def search_code(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "search_code", args)

        @tool(
            "submit_finding",
            "提交有真实代码证据的语义风险，或关联并补充已有静态 Finding。",
            schemas["submit_finding"],
        )
        async def submit_finding(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "submit_finding", args)

        @tool("load_skill", "按需读取本地审查 Skill。", schemas["load_skill"])
        async def load_skill(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "load_skill", args)

        @tool("finish_review", "结束本次 Agent 调查。", schemas["finish_review"])
        async def finish_review(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "finish_review", args)

        return [
            collect_scope,
            run_policy_review,
            run_ruff_review,
            read_code_context,
            search_code,
            submit_finding,
            load_skill,
            finish_review,
        ]

    @staticmethod
    def _repair_mcp_tools(tool: Any, tools: AgentRepairTools) -> list[Any]:
        """把 AgentRepairTools 中的受控修复能力包装成 Claude SDK 可调用的异步 MCP 工具。"""
        schemas = _schemas(tools.tool_specs)

        @tool("read_approved_files", "读取获批文件。", schemas["read_approved_files"])
        async def read_approved_files(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "read_approved_files", args)

        @tool("load_skill", "读取获批 Finding 对应的本地 Skill。", schemas["load_skill"])
        async def load_skill(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "load_skill", args)

        @tool(
            "apply_deterministic_fixes",
            "应用获批的确定性修复。",
            schemas["apply_deterministic_fixes"],
        )
        async def apply_deterministic_fixes(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "apply_deterministic_fixes", args)

        @tool("submit_patch", "提交获批文件的新完整内容。", schemas["submit_patch"])
        async def submit_patch(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "submit_patch", args)

        @tool("run_verification", "运行真实修复验证。", schemas["run_verification"])
        async def run_verification(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "run_verification", args)

        @tool("finish_repair", "验证通过后结束修复。", schemas["finish_repair"])
        async def finish_repair(args: dict[str, Any]) -> dict[str, Any]:
            return await _dispatch(tools, "finish_repair", args)

        return [
            read_approved_files,
            load_skill,
            apply_deterministic_fixes,
            submit_patch,
            run_verification,
            finish_repair,
        ]

    async def _query_sdk(
        self,
        sdk: dict[str, Any],
        connection: ClaudeConnection,
        cwd: Path,
        registered_tools: list[Any],
        *,
        prompt: str,
        system_prompt: str,
        max_turns: int,
    ) -> tuple[str, list[RuntimeEvent]]:
        """创建进程内 RepoGuard MCP Server，配置 Claude Agent SDK，并读取完整的 Agent 消息流。"""
        server_name = "repoguard"
        server = sdk["create_sdk_mcp_server"](server_name, tools=registered_tools)
        options = sdk["ClaudeAgentOptions"](
            model=connection.model,
            cwd=str(cwd),
            tools=[],
            allowed_tools=[f"mcp__{server_name}__{item.name}" for item in registered_tools],
            mcp_servers={server_name: server},
            strict_mcp_config=True,
            system_prompt=system_prompt,
            max_turns=max_turns,
            setting_sources=[],
            permission_mode="dontAsk",
            env={
                "ANTHROPIC_BASE_URL": connection.base_url,
                "ANTHROPIC_API_KEY": connection.api_key,
            },
            extra_args={"bare": None, "prompt-suggestions": "false"},
        )
        text_parts: list[str] = []
        final = ""
        events: list[RuntimeEvent] = []
        async for message in sdk["query"](prompt=prompt, options=options):
            if isinstance(message, sdk["AssistantMessage"]):
                for block in message.content:
                    if isinstance(block, sdk["TextBlock"]):
                        text_parts.append(block.text)
                    elif isinstance(block, sdk["ToolUseBlock"]):
                        events.append(
                            RuntimeEvent(
                                event_type="claude_sdk.tool.requested",
                                message=f"Claude SDK requested {block.name}",
                                data={"runtime": self.runtime_name, "tool": block.name},
                            )
                        )
            elif isinstance(message, sdk["ResultMessage"]) and message.result:
                final = message.result
        return final or "".join(text_parts) or "Claude SDK returned no summary.", events


def _schemas(specs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """从统一工具定义中提取每个工具的参数 Schema，方便注册 Claude MCP 工具时按名称读取。"""
    return {str(item["function"]["name"]): dict(item["function"]["parameters"]) for item in specs}


async def _dispatch(
    tools: ReviewAgentTools | AgentRepairTools,
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """把 Claude MCP 工具请求转发给 RepoGuard 工具执行，并转换成 Claude SDK 要求的 MCP 返回格式。"""
    result = await asyncio.to_thread(tools.execute, name, args)
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
        "is_error": not bool(result.get("ok")),
    }


def _load_sdk() -> dict[str, Any]:
    """延迟加载 Claude Agent SDK 需要的类和函数，并统一包装成字典返回。"""
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            ResultMessage,
            TextBlock,
            ToolUseBlock,
            create_sdk_mcp_server,
            query,
            tool,
        )
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "Claude Agent SDK is not installed. Install requirements-frameworks.txt."
        ) from exc
    return {
        "AssistantMessage": AssistantMessage,
        "ClaudeAgentOptions": ClaudeAgentOptions,
        "ResultMessage": ResultMessage,
        "TextBlock": TextBlock,
        "ToolUseBlock": ToolUseBlock,
        "create_sdk_mcp_server": create_sdk_mcp_server,
        "query": query,
        "tool": tool,
    }
