"""是三套 Agent Runtime 共用的核心工具与安全控制层"""

from __future__ import annotations

import ast
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .analyzers import ProjectPolicyAnalyzer, RuffAnalyzer, deduplicate_findings
from .fixer import SafeFixer
from .models import (
    CommandResult,
    ReviewFinding,
    ReviewRequest,
    RuntimeEvent,
    Severity,
    VerificationResult,
)
from .skills import SkillCatalog
from .verification import Verifier, pytest_test_files
from .workspace import GitWorkspace, file_sha256

GENERATED_TEST_DIRECTORY = "tests"
GENERATED_TEST_PREFIX = "test_repoguard_"
GENERATED_TEST_MARKER = "# 由 RepoGuard 修复 Agent 生成，用于保留本轮回归验证。"
MAX_GENERATED_TEST_BYTES = 100_000


def _generated_test_number(worktree: Path, path: Path) -> int | None:
    """识别 RepoGuard 自己生成且带顺序编号的 pytest 文件。"""

    relative = path.relative_to(worktree).as_posix()
    expected_prefix = f"{GENERATED_TEST_DIRECTORY}/{GENERATED_TEST_PREFIX}"
    if not relative.startswith(expected_prefix) or not relative.endswith(".py"):
        return None
    number = relative.removeprefix(expected_prefix).removesuffix(".py")
    if not number.isdigit():
        return None
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            first_line = handle.readline().strip()
    except OSError:
        return None
    return int(number) if first_line == GENERATED_TEST_MARKER else None


def _repair_test_permission(
    worktree: Path,
    *,
    run_tests: bool,
) -> tuple[str | None, list[str]]:
    """决定本轮能否新增一份编号回归测试。"""

    root = worktree.resolve()
    if not run_tests:
        return None, []
    generated_numbers: list[int] = []
    user_tests: list[str] = []
    for path in pytest_test_files(root):
        number = _generated_test_number(root, path)
        if number is None:
            user_tests.append(path.relative_to(root).as_posix())
        else:
            generated_numbers.append(number)
    if user_tests:
        return None, sorted(user_tests)
    next_number = max(generated_numbers, default=0) + 1
    return (
        f"{GENERATED_TEST_DIRECTORY}/{GENERATED_TEST_PREFIX}{next_number:03d}.py",
        [],
    )


def model_setting(prefix: str, name: str) -> str:
    """读取 Runtime 的模型配置，专属配置不存在时使用公共配置。"""

    return os.getenv(f"{prefix}_{name}", "").strip() or os.getenv(f"LLM_{name}", "").strip()


def model_configured(prefix: str) -> bool:
    """检查某套 Runtime 是否具有完整的模型连接配置"""

    return all(
        (
            model_setting(prefix, "BASE_URL"),
            model_setting(prefix, "API_KEY"),
            model_setting(prefix, "MODEL_ID"),
        )
    )


def safe_model_error(exc: Exception, prefix: str = "") -> str:
    """清理模型异常信息，避免 API Key 被写进日志或事件"""

    message = str(exc) or type(exc).__name__
    names = ["LLM_API_KEY"]
    if prefix:
        names.insert(0, f"{prefix}_API_KEY")
    for name in names:
        secret = os.getenv(name, "").strip()
        if secret:
            message = message.replace(secret, "[redacted]")
    return message[-1000:]


@dataclass(slots=True)
class ToolInvocation:
    """统一的工具调用数据对象，用来保存模型请求调用哪个工具、传了什么参数，以及这次调用的唯一标识。"""

    call_id: str
    name: str
    arguments: dict[str, Any]


class OpenAIAgentConversation:
    """Native 和 LangGraph 共用的自研 Function Calling 对话管理器。"""

    def __init__(
        self,
        *,
        prefix: str,
        system_prompt: str,
        user_prompt: str,
        tools: list[dict[str, Any]],
    ) -> None:
        """初始化模型客户端、工具列表和本次 Agent 对话的初始工作记忆"""
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("OpenAI client is not installed") from exc
        base_url = model_setting(prefix, "BASE_URL")
        api_key = model_setting(prefix, "API_KEY")
        self.model = model_setting(prefix, "MODEL_ID")
        if not all((base_url, api_key, self.model)):
            raise RuntimeError(f"{prefix} agent model configuration is incomplete")
        self._client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=float(model_setting(prefix, "TIMEOUT") or "120"),
            max_retries=int(os.getenv("AGENT_MODEL_MAX_RETRIES", "2")),
        )
        self._tools = tools
        # 记录真实 API 用量。input_tokens 包含缓存命中的输入，cached_input_tokens
        # 是其中的子集；费用计算时分别套用普通输入价和缓存命中价。
        self.input_tokens = 0
        self.cached_input_tokens = 0
        self.output_tokens = 0
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        self.last_text = ""

    def decide(self) -> list[ToolInvocation]:
        """把当前对话和工具列表发送给模型，让模型决定下一步调用工具还是直接返回文字"""

        response = self._client.chat.completions.create(
            model=self.model,
            temperature=0,
            max_tokens=int(os.getenv("AGENT_MAX_TOKENS", "1800")),
            messages=self.messages,
            tools=self._tools,
            tool_choice="auto",
        )
        usage = response.usage
        if usage is not None:
            self.input_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
            self.output_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
            cached = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
            details = getattr(usage, "prompt_tokens_details", None)
            if not cached and details is not None:
                cached = int(getattr(details, "cached_tokens", 0) or 0)
            self.cached_input_tokens += cached
        message = response.choices[0].message
        self.last_text = message.content or ""
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": message.content or "",
        }
        invocations: list[ToolInvocation] = []
        if message.tool_calls:
            assistant["tool_calls"] = []
            for call in message.tool_calls:
                try:
                    arguments = json.loads(call.function.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                assistant["tool_calls"].append(
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments or "{}",
                        },
                    }
                )
                invocations.append(ToolInvocation(call.id, call.function.name, arguments))
        self.messages.append(assistant)
        return invocations

    def observe(self, invocation: ToolInvocation, result: dict[str, Any]) -> None:
        """把某次工具调用的执行结果写回对话工作记忆，让模型根据真实结果继续决策"""

        self.messages.append(
            {
                "role": "tool",
                "tool_call_id": invocation.call_id,
                "content": json.dumps(result, ensure_ascii=False)[:16000],
            }
        )


class ReviewAgentTools:
    """这个类负责向审查 Agent 提供一组受限制的仓库工具。"""

    def __init__(
        self,
        workspace: GitWorkspace,
        request: ReviewRequest,
        *,
        runtime: str,
        skill_catalog: SkillCatalog | None = None,
    ) -> None:
        """初始化本次 Agent 审查需要的仓库、请求、Runtime 信息以及审查过程状态。"""
        self.workspace = workspace
        self.request = request
        self.runtime = runtime
        self.skill_catalog = skill_catalog or SkillCatalog()
        self.loaded_skills: set[str] = set()
        self.files: list[Path] = []
        self.policy_findings: list[ReviewFinding] = []
        self.ruff_findings: list[ReviewFinding] = []
        self.agent_findings: list[ReviewFinding] = []
        self.called_tools: set[str] = set()
        self.read_files: set[str] = set()
        self.events: list[RuntimeEvent] = []
        self.finished = False

    @property
    def tool_specs(self) -> list[dict[str, Any]]:
        """生成提供给模型的工具定义，让模型知道有哪些工具、每个工具需要哪些参数以及参数限制。"""

        functions = [
            ("collect_scope", "收集本次审查范围内的 Python 文件。", {}),
            ("run_policy_review", "运行 RepoGuard 项目策略检查。", {}),
            ("run_ruff_review", "运行 Ruff 安全和质量检查。", {}),
            (
                "read_code_context",
                "读取审查范围内某个文件指定行附近的带行号代码。",
                {
                    "file_path": {"type": "string"},
                    "line_start": {"type": "integer", "minimum": 1},
                    "context_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 30,
                    },
                },
                ["file_path", "line_start"],
            ),
            (
                "search_code",
                "在审查范围内搜索定义、变量和调用位置。",
                {
                    "query": {"type": "string", "minLength": 1},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 30},
                },
                ["query"],
            ),
            (
                "submit_finding",
                (
                    "提交一条由代码上下文支持的语义风险候选。若它只是补充已有静态问题，"
                    "填写 related_finding_id 合并展示；同位置但不同问题不要关联。"
                ),
                {
                    "rule_id": {"type": "string"},
                    "severity": {
                        "type": "string",
                        "enum": ["critical", "high", "medium", "low", "info"],
                    },
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "file_path": {"type": "string"},
                    "evidence": {"type": "string"},
                    "suggestion": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "related_finding_id": {"type": "string"},
                    "requires_agent_repair": {"type": "boolean"},
                },
                [
                    "rule_id",
                    "severity",
                    "title",
                    "description",
                    "file_path",
                    "evidence",
                    "suggestion",
                    "confidence",
                ],
            ),
            (
                "load_skill",
                "按需读取一个本地审查 Skill 的操作说明；先根据静态结果选择相关领域，不要加载无关 Skill。",
                {
                    "name": {
                        "type": "string",
                        "enum": self.skill_catalog.available(),
                    }
                },
                ["name"],
            ),
            ("finish_review", "结束调查并返回最终中文总结。", {}),
        ]
        specs: list[dict[str, Any]] = []
        for item in functions:
            name, description, properties, *required = item
            specs.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": {
                            "type": "object",
                            "properties": properties,
                            "required": required[0] if required else [],
                            "additionalProperties": False,
                        },
                    },
                }
            )
        return specs

    def ensure_files(self) -> list[Path]:
        if not self.files:
            self.files = self.workspace.python_files(self.request.scope, self.request.base_ref)
        return self.files

    def syntax_error_files(self) -> set[str]:
        """返回项目规则已经确认存在 Python 语法错误的文件。"""
        return {
            finding.file_path.replace("\\", "/")
            for finding in self.policy_findings
            if finding.rule_id == "RG000"
        }

    def unread_syntax_error_files(self) -> set[str]:
        """返回尚未由 Agent 读取上下文的语法错误文件。"""
        return self.syntax_error_files() - self.read_files

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """统一接收模型的工具调用请求，根据工具名称找到对应处理函数，并记录工具执行成功或失败事件。"""

        handlers = {
            "collect_scope": self._collect_scope,
            "run_policy_review": self._run_policy,
            "run_ruff_review": self._run_ruff,
            "read_code_context": self._read_context,
            "search_code": self._search_code,
            "submit_finding": self._submit_finding,
            "load_skill": self._load_skill,
            "finish_review": self._finish_review,
        }
        if name not in handlers:
            return {"ok": False, "error": f"Tool is not allowed: {name}"}
        try:
            result = handlers[name](args)
            self.called_tools.add(name)
            self.events.append(
                RuntimeEvent(
                    event_type="agent.tool.completed",
                    message=f"{name} completed",
                    data={"runtime": self.runtime, "tool": name},
                )
            )
            return {"ok": True, **result}
        except Exception as exc:
            self.events.append(
                RuntimeEvent(
                    event_type="agent.tool.failed",
                    message=f"{name} failed",
                    data={
                        "runtime": self.runtime,
                        "tool": name,
                        "error": safe_model_error(exc),
                    },
                )
            )
            return {"ok": False, "error": str(exc)[:1000]}

    def findings(self, *, agent_completed: bool) -> list[ReviewFinding]:
        """合并项目规则、Ruff 和 Agent 提交的 Finding，并根据 Agent 是否完整执行决定后续修复策略。"""

        findings = deduplicate_findings(
            [*self.policy_findings, *self.ruff_findings, *self.agent_findings]
        )
        if agent_completed:
            for finding in findings:
                if not finding.auto_fixable:
                    finding.auto_fixable = True
                    finding.metadata["fix_strategy"] = "agent"
                else:
                    finding.metadata.setdefault("fix_strategy", "deterministic")
        return findings

    def _collect_scope(self, _args: dict[str, Any]) -> dict[str, Any]:
        """收集本次审查范围内的 Python 文件，并把文件数量和相对路径返回给模型。"""
        files = self.ensure_files()
        return {
            "count": len(files),
            "files": [self.workspace.relative(path) for path in files],
        }

    def _run_policy(self, _args: dict[str, Any]) -> dict[str, Any]:
        """运行 RepoGuard 自己维护的项目策略检查，并把结构化 Finding 返回给模型。"""
        if not self.policy_findings:
            self.policy_findings = ProjectPolicyAnalyzer().analyze(
                self.workspace, self.ensure_files()
            )
        return self._finding_payload(self.policy_findings)

    def _run_ruff(self, _args: dict[str, Any]) -> dict[str, Any]:
        """对本次审查文件运行 Ruff，并返回 Ruff 发现的安全和质量问题。"""
        if not self.request.include_ruff:
            raise ValueError("Ruff is disabled for this review")
        if not self.ruff_findings:
            self.ruff_findings = RuffAnalyzer().analyze(self.workspace, self.ensure_files())
        return self._finding_payload(self.ruff_findings)

    def _read_context(self, args: dict[str, Any]) -> dict[str, Any]:
        """读取审查范围内某个文件指定行附近的代码，并添加行号后返回给模型。"""
        relative, path = self._allowed_path(str(args.get("file_path", "")))
        lines = self.workspace.read_text(path).splitlines()
        self.read_files.add(relative)
        requested = max(int(args.get("line_start", 1)), 1)
        context = max(0, min(int(args.get("context_lines", 8)), 30))
        start = max(1, requested - context)
        end = min(len(lines), requested + context)
        return {
            "file_path": relative,
            "start": start,
            "end": end,
            "code": "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, end + 1))[
                :12000
            ],
        }

    def _search_code(self, args: dict[str, Any]) -> dict[str, Any]:
        """在本次审查范围内搜索包含指定文字的代码行。"""
        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("Search query cannot be blank")
        limit = max(1, min(int(args.get("max_results", 15)), 30))
        matches: list[dict[str, Any]] = []
        for path in self.ensure_files():
            relative = self.workspace.relative(path)
            for number, line in enumerate(self.workspace.read_text(path).splitlines(), 1):
                if query.lower() in line.lower():
                    matches.append(
                        {"file_path": relative, "line": number, "text": line.strip()[:300]}
                    )
                    if len(matches) >= limit:
                        return {"query": query, "matches": matches}
        return {"query": query, "matches": matches}

    def _submit_finding(self, args: dict[str, Any]) -> dict[str, Any]:
        """接收模型提交的语义风险，验证文件和代码证据后，将其转换成正式的 ReviewFinding 对象。"""
        relative, path = self._allowed_path(str(args.get("file_path", "")))
        source = self.workspace.read_text(path)
        evidence = str(args.get("evidence", "")).strip()[:1200]
        if not evidence or evidence not in source:
            raise ValueError("Finding evidence does not occur verbatim in the reviewed file")
        offset = source.index(evidence)
        line_start = source.count("\n", 0, offset) + 1
        line_end = line_start + evidence.count("\n")
        severity = Severity(str(args.get("severity", "medium")).lower())
        related_finding_id = str(args.get("related_finding_id") or "").strip()
        requires_agent_repair = bool(args.get("requires_agent_repair", False))
        if related_finding_id:
            # 同一问题由 Agent 显式关联，而不是只凭“同一行”强行合并。
            # 程序仍会校验静态 Finding、文件和代码范围，避免模型随意吞并其他问题。
            static_findings = [*self.policy_findings, *self.ruff_findings]
            related = next(
                (item for item in static_findings if item.finding_id == related_finding_id),
                None,
            )
            if related is None:
                raise ValueError("Related static finding does not exist")
            if related.file_path != relative:
                raise ValueError("Related finding belongs to a different file")
            if line_end < related.line_start or line_start > related.line_end:
                raise ValueError("Agent evidence does not overlap the related finding")

            context = {
                "title": str(args.get("title") or "Agent semantic context")[:300],
                "description": str(args.get("description") or "")[:3000],
                "evidence": evidence,
                "suggestion": str(args.get("suggestion") or "")[:3000],
                "confidence": float(args.get("confidence", 0.6)),
                "runtime": self.runtime,
            }
            contexts = related.metadata.setdefault("agent_contexts", [])
            if isinstance(contexts, list):
                contexts.append(context)
            else:
                related.metadata["agent_contexts"] = [context]
            related.metadata["agent_status"] = "supplemented"

            # Ruff 已有安全编辑时默认继续走稳定的确定性修复；只有 Agent 明确判断
            # 简单编辑不足，或静态 Finding 原本不可修，才切换为 Agent 补丁。
            if requires_agent_repair or not related.auto_fixable:
                related.auto_fixable = True
                related.metadata["fix_strategy"] = "agent"
            else:
                related.metadata.setdefault("fix_strategy", "deterministic")
            return {
                "finding": related.model_dump(mode="json"),
                "merged": True,
                "merged_into": related.finding_id,
            }

        finding = ReviewFinding(
            rule_id=str(args.get("rule_id") or "AI-SEMANTIC")[:80],
            severity=severity,
            title=str(args.get("title") or "Agent semantic risk")[:300],
            description=str(args.get("description") or "")[:3000],
            file_path=relative,
            line_start=line_start,
            line_end=line_end,
            evidence=evidence,
            suggestion=str(args.get("suggestion") or "")[:3000],
            confidence=float(args.get("confidence", 0.6)),
            source="agent_semantic",
            auto_fixable=True,
            file_sha256=file_sha256(source),
            metadata={
                "fix_strategy": "agent",
                "agent_status": "candidate",
                "runtime": self.runtime,
            },
        )
        self.agent_findings.append(finding)
        return {"finding": finding.model_dump(mode="json")}

    def _load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        """安全读取一个白名单 Skill，并把正文作为工具结果交回模型。"""

        name = str(args.get("name", "")).strip()
        if name not in self.skill_catalog.available():
            raise ValueError("Skill is not available: " + (name or "<blank>"))
        content = self.skill_catalog.load(name)
        self.loaded_skills.add(name)
        self.events.append(
            RuntimeEvent(
                event_type="skill.loaded",
                message=f"Loaded review skill {name}",
                data={"runtime": self.runtime, "phase": "review", "skill": name},
            )
        )
        return {"name": name, "content": content[:6000]}

    def _finish_review(self, _args: dict[str, Any]) -> dict[str, Any]:
        """记录模型已经主动结束本次审查。"""
        unread = self.unread_syntax_error_files()
        if unread:
            raise ValueError(
                "Read code context for every syntax-error file before finishing: "
                + ", ".join(sorted(unread))
            )
        self.finished = True
        return {"accepted": True}

    def _allowed_path(self, value: str) -> tuple[str, Path]:
        """检查模型提供的文件路径是否属于本次审查范围，并返回对应的真实文件路径。"""
        allowed = {
            self.workspace.relative(path).replace("\\", "/"): path for path in self.ensure_files()
        }
        relative = value.replace("\\", "/")
        if relative not in allowed:
            raise ValueError("File is outside this review scope")
        return relative, allowed[relative]

    def _finding_payload(self, findings: list[ReviewFinding]) -> dict[str, Any]:
        """把一组 ReviewFinding 转换成适合返回给模型的结构化字典，并限制一次返回的问题数量。"""
        visible = findings[:30]
        return {
            "count": len(findings),
            "truncated": len(findings) - len(visible),
            "findings": [item.model_dump(mode="json") for item in visible],
            # 静态工具直接告诉模型哪些 Skill 与当前结果相关，模型再按需调用 load_skill。
            "recommended_skills": self.skill_catalog.activate(findings),
        }


class AgentRepairTools:
    """这个类负责向修复 Agent 提供经过人工审批限制的代码修改和验证工具。"""

    def __init__(
        self,
        worktree: Path,
        findings: list[ReviewFinding],
        *,
        runtime: str,
        verifier: Verifier,
        fixer: SafeFixer,
        run_tests: bool,
        run_ruff: bool,
        skill_catalog: SkillCatalog | None = None,
    ) -> None:
        """初始化本次 Agent 修复需要的 Worktree、获批 Finding、修复器、验证器和过程状态。"""
        self.worktree = worktree.resolve()
        self.findings = findings
        self.runtime = runtime
        self.verifier = verifier
        self.fixer = fixer
        self.run_tests = run_tests
        self.run_ruff = run_ruff
        # 在任何修复发生前保存 Ruff 基线。后续验证只阻止新增问题，
        # 同时要求用户本次批准的 Ruff 问题真正消失。
        self.ruff_baseline = verifier.capture_ruff_baseline(self.worktree) if run_ruff else None
        self.approved_ruff_issues = verifier.ruff_issue_counts(findings)
        # 混合任务统一交给 Agent 生成一份完整补丁，避免确定性编辑先改文件，
        # 随后又被模型提交的完整文件内容覆盖。
        self.requires_agent_patch = any(
            item.metadata.get("fix_strategy", "deterministic") == "agent" for item in findings
        )
        self.skill_catalog = skill_catalog or SkillCatalog()
        self.relevant_skills = self.skill_catalog.activate(findings)
        self.loaded_skills: set[str] = set()
        self.allowed_files = sorted({item.file_path for item in findings})
        # 用户已有 pytest 时只复用原测试；没有用户测试时，给本轮 Agent 分配一份
        # 唯一的编号回归测试路径。旧 RepoGuard 测试保持只读，后续 pytest 会全部执行。
        self.generated_test_path, self.user_test_files = _repair_test_permission(
            self.worktree,
            run_tests=run_tests,
        )
        self.changed_files: set[str] = set()
        self.events: list[RuntimeEvent] = []
        self.verification: VerificationResult | None = None
        self.patch_submissions = 0
        self.deterministic_applied = False
        self.finished = False
        self.called_tools: set[str] = set()

    @property
    def tool_specs(self) -> list[dict[str, Any]]:
        """生成提供给修复模型的工具定义，包括每个工具的名称、用途、参数和参数限制。"""
        test_permission = (
            f"仓库没有用户测试；如获批问题适合功能验证，可额外创建本轮唯一测试文件 "
            f"{self.generated_test_path}，不得为了通过验证而改写旧测试。"
            if self.generated_test_path
            else "仓库已有用户测试或本轮关闭测试；不得额外新增测试，也不得为了通过验证而改写旧测试。"
        )
        functions = [
            ("read_approved_files", "读取获批 Finding 对应文件的当前完整内容。", {}, []),
            (
                "load_skill",
                "读取与获批 Finding 相关的本地修复说明；正文只提供指导，不会自行修改文件。",
                {
                    "name": {
                        "type": "string",
                        "enum": self.relevant_skills,
                    }
                },
                ["name"],
            ),
            (
                "apply_deterministic_fixes",
                (
                    "对支持 Ruff safe edit 或 RepoGuard 白名单模板的获批问题执行确定性修复；"
                    "若返回 deferred_to_agent，必须改为对全部获批问题提交一份统一补丁。"
                ),
                {},
                [],
            ),
            (
                "submit_patch",
                (
                    "提交文件的新完整内容；主程序会检查路径、Python 语法和补丁次数。"
                    + test_permission
                ),
                {
                    "changes": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "file_path": {"type": "string"},
                                "content": {"type": "string"},
                            },
                            "required": ["file_path", "content"],
                            "additionalProperties": False,
                        },
                    },
                    "rationale": {"type": "string"},
                },
                ["changes", "rationale"],
            ),
            ("run_verification", "运行语法检查、测试和可选 Ruff，返回真实错误。", {}, []),
            ("finish_repair", "结束修复；只有验证通过后才会被交付。", {}, []),
        ]
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": required,
                        "additionalProperties": False,
                    },
                },
            }
            for name, description, properties, required in functions
        ]

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """统一分发修复 Agent 的工具调用，并记录每次调用的成功或失败事件。"""
        handlers = {
            "read_approved_files": self._read_files,
            "load_skill": self._load_skill,
            "apply_deterministic_fixes": self._apply_deterministic,
            "submit_patch": self._submit_patch,
            "run_verification": self._verify,
            "finish_repair": self._finish,
        }
        if name not in handlers:
            return {"ok": False, "error": f"Tool is not allowed: {name}"}
        try:
            result = handlers[name](args)
            self.called_tools.add(name)
            self.events.append(
                RuntimeEvent(
                    event_type="agent.repair.tool.completed",
                    message=f"{name} completed",
                    data={"runtime": self.runtime, "tool": name},
                )
            )
            return {"ok": True, **result}
        except Exception as exc:
            self.events.append(
                RuntimeEvent(
                    event_type="agent.repair.tool.failed",
                    message=f"{name} failed",
                    data={"runtime": self.runtime, "tool": name, "error": str(exc)[:1000]},
                )
            )
            return {"ok": False, "error": str(exc)[:1000]}

    def ensure_final_verification(self) -> VerificationResult:
        """确保修复流程结束前存在最终验证结果，并检查 Agent 是否真的修改了获批文件。"""
        if self.verification is None:
            self.verification = self.verifier.verify(
                self.worktree,
                run_tests=self.run_tests,
                run_ruff=self.run_ruff,
                ruff_baseline=self.ruff_baseline,
                approved_ruff_issues=self.approved_ruff_issues,
            )
        if not self.changed_files:
            self.verification.checks.append(
                CommandResult(
                    name="agent_patch",
                    command=[],
                    exit_code=1,
                    passed=False,
                    duration_ms=0,
                    stderr="Agent finished without changing an approved file.",
                )
            )
            self.verification.passed = False
        return self.verification

    def _read_files(self, _args: dict[str, Any]) -> dict[str, Any]:
        """读取所有获批 Finding 对应文件的完整内容并返回给修复模型。"""
        files = []
        for relative in self.allowed_files:
            path = self._safe_path(relative)
            files.append({"file_path": relative, "content": path.read_text(encoding="utf-8")})
        return {
            "files": files,
            "test_generation": {
                "allowed": self.generated_test_path is not None,
                "file_path": self.generated_test_path,
                "existing_user_tests": self.user_test_files,
                "instruction": (
                    "可按问题依赖自主决定是否创建这一份编号回归测试；不要机械地为每条 Finding 分拆测试。"
                    if self.generated_test_path
                    else "复用用户已有测试，不得额外新增测试，也不得为了通过验证而削弱旧测试。"
                ),
            },
        }

    def _load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        """读取本次获批 Finding 对应的 Skill，并把说明返回给修复模型。"""

        name = str(args.get("name", "")).strip()
        if name not in self.relevant_skills:
            raise ValueError("Skill is not relevant to the approved Findings: " + name)
        content = self.skill_catalog.load(name)
        self.loaded_skills.add(name)
        self.events.append(
            RuntimeEvent(
                event_type="skill.loaded",
                message=f"Loaded repair skill {name}",
                data={"runtime": self.runtime, "phase": "repair", "skill": name},
            )
        )
        return {"name": name, "content": content[:6000]}

    def _apply_deterministic(self, _args: dict[str, Any]) -> dict[str, Any]:
        """对支持 Ruff safe fix 或 RepoGuard 白名单模板的获批 Finding 执行一次确定性修复。"""
        if self.deterministic_applied:
            return {"changed_files": sorted(self.changed_files), "already_applied": True}
        if self.requires_agent_patch:
            self.deterministic_applied = True
            self.verification = None
            return {
                "changed_files": sorted(self.changed_files),
                "deferred_to_agent": True,
                "reason": (
                    "This approval contains an Agent repair. Submit one coherent patch "
                    "for all approved findings instead of mixing full-file and deterministic edits."
                ),
                "finding_ids": [item.finding_id for item in self.findings],
            }
        deterministic = [
            item
            for item in self.findings
            if item.metadata.get("fix_strategy", "deterministic") == "deterministic"
        ]
        if deterministic:
            self.changed_files.update(self.fixer.apply(self.worktree, deterministic))
        self.deterministic_applied = True
        self.verification = None
        return {"changed_files": sorted(self.changed_files)}

    def _submit_patch(self, args: dict[str, Any]) -> dict[str, Any]:
        """接收模型生成的完整文件内容，在通过路径、次数和 Python 语法检查后写入隔离 Worktree。"""
        maximum = int(os.getenv("AGENT_MAX_PATCH_ATTEMPTS", "2"))
        if self.patch_submissions >= maximum:
            raise RuntimeError("Agent patch retry limit reached")
        changes = args.get("changes")
        if not isinstance(changes, list) or not changes:
            raise ValueError("Patch must contain at least one file change")
        validated: list[tuple[str, Path, str, bool]] = []
        for change in changes:
            if not isinstance(change, dict):
                raise ValueError("Invalid patch change")
            relative = str(change.get("file_path", "")).replace("\\", "/")
            path, existed = self._patch_path(relative)
            content = str(change.get("content", ""))
            if relative == self.generated_test_path:
                if len(content.encode("utf-8")) > MAX_GENERATED_TEST_BYTES:
                    raise ValueError("Generated regression test is too large")
                if not content.startswith(GENERATED_TEST_MARKER):
                    content = GENERATED_TEST_MARKER + "\n" + content.lstrip("\n")
            if path.suffix == ".py":
                ast.parse(content, filename=relative)
            validated.append((relative, path, content, existed))
        for relative, path, content, existed in validated:
            current = path.read_text(encoding="utf-8") if existed else None
            if current != content:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8", newline="\n")
                if not existed:
                    _mark_intent_to_add(self.worktree, relative)
                self.changed_files.add(relative)
        self.patch_submissions += 1
        self.verification = None
        return {
            "changed_files": sorted(self.changed_files),
            "patch_submission": self.patch_submissions,
        }

    def _verify(self, _args: dict[str, Any]) -> dict[str, Any]:
        """对当前 Worktree 中的修复结果运行真实验证，并把精简后的验证信息返回给模型。"""
        self.verification = self.verifier.verify(
            self.worktree,
            run_tests=self.run_tests,
            run_ruff=self.run_ruff,
            ruff_baseline=self.ruff_baseline,
            approved_ruff_issues=self.approved_ruff_issues,
        )
        return {
            "passed": self.verification.passed,
            "checks": [
                {
                    "name": check.name,
                    "passed": check.passed,
                    "exit_code": check.exit_code,
                    "stdout": check.stdout[-2000:],
                    "stderr": check.stderr[-2000:],
                }
                for check in self.verification.checks
            ],
        }

    def _finish(self, _args: dict[str, Any]) -> dict[str, Any]:
        """记录修复 Agent 已经主动结束修复，并告诉模型当前验证结果是否可以接受。"""
        self.finished = True
        return {"accepted": bool(self.verification and self.verification.passed)}

    def _safe_path(self, relative: str) -> Path:
        """检查修复目标是否属于获批文件，并确认它是隔离 Worktree 中的普通文件。"""
        if relative not in self.allowed_files:
            raise ValueError("Patch file was not part of an approved Finding")
        path = (self.worktree / relative).resolve()
        path.relative_to(self.worktree)
        if not path.is_file() or path.is_symlink():
            raise ValueError("Patch target must be a regular file inside the worktree")
        return path

    def _patch_path(self, relative: str) -> tuple[Path, bool]:
        """允许获批业务文件，或本轮唯一的 RepoGuard 编号测试文件。"""

        if relative in self.allowed_files:
            return self._safe_path(relative), True
        if not self.generated_test_path or relative != self.generated_test_path:
            raise ValueError("Patch file was not part of an approved Finding or test allowance")
        candidate = self.worktree / relative
        parent = candidate.parent.resolve()
        parent.relative_to(self.worktree)
        current = self.worktree
        for part in Path(relative).parts[:-1]:
            current = current / part
            if current.exists() and current.is_symlink():
                raise ValueError("Generated test path cannot traverse a symbolic link")
        if candidate.exists() and (not candidate.is_file() or candidate.is_symlink()):
            raise ValueError("Generated test target must be a regular file")
        return candidate, candidate.is_file()


def _mark_intent_to_add(worktree: Path, relative: str) -> None:
    """让新生成的测试进入 Git Diff，但不创建提交。"""

    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), "add", "-N", "--", relative],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git add -N failed for generated test")


def run_conversation(
    conversation: OpenAIAgentConversation,
    tools: ReviewAgentTools | AgentRepairTools,
    *,
    max_turns: int,
    stop_when_finished: bool = True,
) -> tuple[int, str]:
    """执行一个有最大轮数限制的“模型决策—工具执行—结果反馈”循环。"""

    turns = 0
    for turn in range(1, max_turns + 1):
        turns = turn
        invocations = conversation.decide()
        if not invocations:
            break
        for invocation in invocations:
            result = tools.execute(invocation.name, invocation.arguments)
            conversation.observe(invocation, result)
        if stop_when_finished and getattr(tools, "finished", False):
            break
    return turns, conversation.last_text


def deterministic_review(
    workspace: GitWorkspace,
    request: ReviewRequest,
    *,
    runtime: str,
) -> tuple[list[Path], list[ReviewFinding], list[RuntimeEvent]]:
    """当 Agent 模型没有配置或调用失败时，使用本地确定性工具完成最低保障的代码审查。"""

    tools = ReviewAgentTools(workspace, request, runtime=runtime)
    tools.execute("collect_scope", {})
    tools.execute("run_policy_review", {})
    if request.include_ruff:
        tools.execute("run_ruff_review", {})
    return tools.files, tools.findings(agent_completed=False), tools.events
