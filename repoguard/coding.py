"""可持续追问、修改、验证和最终写回的单 Agent 编程模式。"""

from __future__ import annotations

import ast
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent_core import (
    OpenAIAgentConversation,
    model_configured,
    run_conversation,
    safe_model_error,
)
from .config import settings
from .models import (
    CodingFollowupRequest,
    CodingMessage,
    CodingSession,
    CodingSource,
    CodingStatus,
    CodingTaskRequest,
    RuntimeEvent,
    utc_now,
)
from .pipeline import _apply_verified_patch, _file_hashes, _git_apply, _git_diff
from .skills import SkillCatalog
from .verification import Verifier
from .web_search import (
    TavilyWebSearch,
    WebSearchProvider,
    source_title,
    source_type,
    web_search_capability,
)
from .workspace import GitWorkspace, WorkspaceError

TEXT_SUFFIXES = {
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".md",
    ".txt",
    ".html",
    ".css",
    ".ini",
    ".cfg",
    ".xml",
}
IGNORED_DIRECTORIES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
}


class CodingSessionStore:
    """把每个编程会话原子保存成一个 JSON 文件。"""

    def __init__(self, root: Path | None = None) -> None:
        """使用项目编程会话目录；测试可以传入临时目录。"""

        self.root = (root or settings.coding_sessions_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, session: CodingSession) -> CodingSession:
        """更新时间并通过临时文件替换保存，避免留下半个 JSON。"""

        session.updated_at = utc_now()
        target = self.root / f"{session.session_id}.json"
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(session.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(target)
        return session

    def load(self, session_id: str) -> CodingSession:
        """校验会话编号后读取对应 JSON。"""

        if not _safe_id(session_id):
            raise KeyError(session_id)
        target = self.root / f"{session_id}.json"
        if not target.is_file():
            raise KeyError(session_id)
        return CodingSession.model_validate_json(target.read_text(encoding="utf-8"))

    def list(self) -> list[CodingSession]:
        """跳过损坏文件，并按最近更新时间倒序列出会话。"""

        sessions: list[CodingSession] = []
        for path in self.root.glob("*.json"):
            try:
                sessions.append(CodingSession.model_validate_json(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(sessions, key=lambda item: item.updated_at, reverse=True)


class CodingAgentTools:
    """通用编程 Agent 可调用的受控工具集合。"""

    def __init__(
        self,
        worktree: Path,
        *,
        verifier: Verifier,
        run_tests: bool,
        run_ruff: bool,
        allow_web_search: bool,
        web_search: WebSearchProvider | None = None,
        sources: list[CodingSource] | None = None,
        skill_catalog: SkillCatalog | None = None,
    ) -> None:
        """保存本轮工具权限、验证配置和已有网页来源。"""

        self.worktree = worktree.resolve()
        self.verifier = verifier
        self.run_tests = run_tests
        self.run_ruff = run_ruff
        self.allow_web_search = allow_web_search
        self.web_search = web_search
        self.skill_catalog = skill_catalog or SkillCatalog()
        self.sources = list(sources or [])
        self.events: list[RuntimeEvent] = []
        self.called_tools: set[str] = set()
        self.loaded_skills: set[str] = set()
        self.verification = None
        self.patch_submissions = 0
        self.search_count = 0
        self.finished = False
        self.answer_only = False
        self.summary = ""
        self._seen_urls = {item.url.rstrip("/").lower() for item in self.sources}

    @property
    def tool_specs(self) -> list[dict[str, Any]]:
        """生成模型可见的工具名称、用途和参数限制。"""

        functions = [
            (
                "list_files",
                "列出当前隔离仓库中的文本文件，用于了解项目结构。",
                {"max_results": {"type": "integer", "minimum": 1, "maximum": 400}},
                [],
            ),
            (
                "read_file",
                "读取仓库内一个文本文件的当前完整内容。",
                {"file_path": {"type": "string"}},
                ["file_path"],
            ),
            (
                "search_code",
                "在仓库文本文件中搜索函数名、类名、配置或其他文字。",
                {
                    "query": {"type": "string", "minLength": 1},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 30},
                },
                ["query"],
            ),
            (
                "search_web",
                "仅在本地资料不足时搜索官方文档或维护者资料；结果不能替代本地测试。",
                {
                    "query": {"type": "string", "minLength": 2},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 5},
                },
                ["query"],
            ),
            (
                "load_skill",
                "按需读取一份本地 Skill 操作说明。",
                {
                    "name": {
                        "type": "string",
                        "enum": self.skill_catalog.available(),
                    }
                },
                ["name"],
            ),
            (
                "submit_patch",
                "提交一个或多个文件的新完整内容；程序会校验路径、类型和 Python 语法。",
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
            ("inspect_diff", "查看本次会话累计产生的 Git Diff。", {}, []),
            ("run_verification", "运行预定义测试、语法检查和可选 Ruff。", {}, []),
            (
                "finish_task",
                "验证通过后结束本轮修改，并提交给用户看的中文总结。",
                {"summary": {"type": "string", "minLength": 10}},
                ["summary"],
            ),
            (
                "finish_answer",
                "仅当用户这轮只询问代码或方案、不要求修改时，直接提交中文回答并结束。",
                {"answer": {"type": "string", "minLength": 2}},
                ["answer"],
            ),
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
        """只执行白名单工具，并把成功或失败写入事件轨迹。"""

        handlers = {
            "list_files": self._list_files,
            "read_file": self._read_file,
            "search_code": self._search_code,
            "search_web": self._search_web,
            "load_skill": self._load_skill,
            "submit_patch": self._submit_patch,
            "inspect_diff": self._inspect_diff,
            "run_verification": self._run_verification,
            "finish_task": self._finish_task,
            "finish_answer": self._finish_answer,
        }
        if name not in handlers:
            return {"ok": False, "error": f"Tool is not allowed: {name}"}
        try:
            result = handlers[name](args)
            self.called_tools.add(name)
            self.events.append(
                RuntimeEvent(
                    event_type="coding.tool.completed",
                    message=f"{name} completed",
                    data={"tool": name},
                )
            )
            return {"ok": True, **result}
        except Exception as exc:
            error = safe_model_error(exc, "CODING_AGENT")
            self.events.append(
                RuntimeEvent(
                    event_type="coding.tool.failed",
                    message=f"{name} failed",
                    data={"tool": name, "error": error},
                )
            )
            return {"ok": False, "error": error}

    def _list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        """按稳定顺序返回仓库内受支持的文本文件。"""

        limit = max(1, min(int(args.get("max_results", 200)), 400))
        files = _repository_files(self.worktree)
        return {
            "count": len(files),
            "truncated": len(files) > limit,
            "files": files[:limit],
        }

    def _read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        """安全读取一个小型文本文件并返回当前完整内容。"""

        relative, path = self._safe_path(str(args.get("file_path", "")), must_exist=True)
        if path.stat().st_size > settings.max_file_bytes:
            raise ValueError("File is too large")
        return {
            "file_path": relative,
            "content": path.read_text(encoding="utf-8", errors="replace")[:30000],
        }

    def _search_code(self, args: dict[str, Any]) -> dict[str, Any]:
        """在受控文本文件中执行不区分大小写的简单搜索。"""

        query = str(args.get("query", "")).strip()
        if not query:
            raise ValueError("Search query cannot be blank")
        limit = max(1, min(int(args.get("max_results", 20)), 30))
        matches: list[dict[str, Any]] = []
        for relative in _repository_files(self.worktree):
            path = self.worktree / relative
            for number, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if query.casefold() in line.casefold():
                    matches.append(
                        {"file_path": relative, "line": number, "text": line.strip()[:300]}
                    )
                    if len(matches) >= limit:
                        return {"query": query, "matches": matches}
        return {"query": query, "matches": matches}

    def _search_web(self, args: dict[str, Any]) -> dict[str, Any]:
        """按需搜索网页，限制次数并按网址去重。"""

        if not self.allow_web_search:
            raise RuntimeError("Web search is disabled for this coding session")
        if self.search_count >= int(os.getenv("CODING_AGENT_MAX_SEARCHES", "4")):
            raise RuntimeError("Web search limit reached")
        query = str(args.get("query", "")).strip()
        if len(query) < 2:
            raise ValueError("Search query is too short")
        provider = self.web_search or TavilyWebSearch()
        results = provider.search(
            query,
            max_results=max(1, min(int(args.get("max_results", 5)), 5)),
        )
        self.search_count += 1
        visible: list[dict[str, Any]] = []
        for item in results:
            url = item.source_url.strip()
            normalized = url.rstrip("/").lower()
            if not url or normalized in self._seen_urls:
                continue
            self._seen_urls.add(normalized)
            title = source_title(url, item.claim)
            kind = source_type(url)
            self.sources.append(CodingSource(title=title, url=url, source_type=kind))
            visible.append(
                {
                    "title": title,
                    "url": url,
                    "source_type": kind,
                    "summary": item.claim[:1600],
                }
            )
        return {"query": query, "results": visible, "searches_used": self.search_count}

    def _load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        """通过固定白名单读取本地 Skill，不执行其中的文字。"""

        name = str(args.get("name", "")).strip()
        if name not in self.skill_catalog.available():
            raise ValueError("Skill is not available: " + (name or "<blank>"))
        content = self.skill_catalog.load(name)
        self.loaded_skills.add(name)
        self.events.append(
            RuntimeEvent(
                event_type="skill.loaded",
                message=f"Loaded coding skill {name}",
                data={"phase": "coding", "skill": name},
            )
        )
        return {"name": name, "content": content[:6000]}

    def _submit_patch(self, args: dict[str, Any]) -> dict[str, Any]:
        """校验并写入完整文件内容，允许创建受支持的新文本文件。"""

        maximum = max(1, int(os.getenv("CODING_AGENT_MAX_PATCH_ATTEMPTS", "4")))
        if self.patch_submissions >= maximum:
            raise RuntimeError("Coding patch retry limit reached")
        changes = args.get("changes")
        if not isinstance(changes, list) or not changes:
            raise ValueError("Patch must contain at least one file change")
        validated: list[tuple[str, Path, str, bool]] = []
        for change in changes:
            if not isinstance(change, dict):
                raise ValueError("Invalid patch change")
            relative, path = self._safe_path(str(change.get("file_path", "")))
            content = str(change.get("content", ""))
            if len(content.encode("utf-8")) > settings.max_file_bytes:
                raise ValueError("Patch content is too large")
            if path.suffix.lower() == ".py":
                ast.parse(content, filename=relative)
            validated.append((relative, path, content, path.exists()))
        for relative, path, content, existed in validated:
            current = path.read_text(encoding="utf-8", errors="replace") if existed else None
            if current == content:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
            if not existed:
                _mark_intent_to_add(self.worktree, relative)
        self.patch_submissions += 1
        self.verification = None
        return {
            "changed_files": _changed_files(self.worktree),
            "patch_submission": self.patch_submissions,
        }

    def _inspect_diff(self, _args: dict[str, Any]) -> dict[str, Any]:
        """返回当前累计 Diff 和实际变化文件。"""

        diff = _git_diff(self.worktree)
        return {"changed_files": _changed_files(self.worktree), "diff": diff[:24000]}

    def _run_verification(self, _args: dict[str, Any]) -> dict[str, Any]:
        """运行白名单验证，并把真实失败输出返回模型。"""

        self.verification = self.verifier.verify(
            self.worktree,
            run_tests=self.run_tests,
            run_ruff=self.run_ruff,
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

    def _finish_task(self, args: dict[str, Any]) -> dict[str, Any]:
        """只在存在代码变化且验证通过后接受本轮完成。"""

        if self.verification is None or not self.verification.passed:
            raise RuntimeError("Run verification successfully before finishing")
        if not _git_diff(self.worktree).strip():
            raise RuntimeError("Coding task finished without a code change")
        summary = str(args.get("summary", "")).strip()
        if len(summary) < 10:
            raise ValueError("Completion summary is too short")
        self.summary = summary[:4000]
        self.finished = True
        return {"accepted": True}

    def _finish_answer(self, args: dict[str, Any]) -> dict[str, Any]:
        """在用户只提问、不需要改代码时保存回答并正常结束本轮。"""

        answer = str(args.get("answer", "")).strip()
        if len(answer) < 2:
            raise ValueError("Answer is too short")
        self.summary = answer[:4000]
        self.answer_only = True
        self.finished = True
        return {"accepted": True, "answer_only": True}

    def _safe_path(self, value: str, *, must_exist: bool = False) -> tuple[str, Path]:
        """把模型路径限制在 Worktree 内，并拒绝符号链接和非文本目标。"""

        relative = value.strip().replace("\\", "/")
        candidate_input = Path(relative)
        if not relative or candidate_input.is_absolute() or ".." in candidate_input.parts:
            raise ValueError("File path must stay inside the coding Worktree")
        path = (self.worktree / candidate_input).resolve()
        try:
            path.relative_to(self.worktree)
        except ValueError as exc:
            raise ValueError("File path escaped the coding Worktree") from exc
        cursor = self.worktree
        for part in candidate_input.parts:
            cursor = cursor / part
            if cursor.exists() and cursor.is_symlink():
                raise ValueError("Symbolic links are not valid coding targets")
        if path.suffix.lower() not in TEXT_SUFFIXES:
            raise ValueError("Coding Agent may only edit supported text files")
        if must_exist and (not path.is_file() or path.is_symlink()):
            raise ValueError("Requested file does not exist")
        if path.exists() and (not path.is_file() or path.is_symlink()):
            raise ValueError("Patch target must be a regular file")
        return candidate_input.as_posix(), path


class CodingService:
    """编排编程会话、Agent 回合、验证、写回和撤销。"""

    def __init__(
        self,
        *,
        store: CodingSessionStore | None = None,
        verifier: Verifier | None = None,
        web_search: WebSearchProvider | None = None,
        conversation_factory: Callable[[CodingSession, CodingAgentTools], Any] | None = None,
    ) -> None:
        """组装可替换依赖，便于正式运行和无网络测试。"""

        self.store = store or CodingSessionStore()
        self.verifier = verifier or Verifier()
        self.web_search = web_search
        self.conversation_factory = conversation_factory

    def capability(self) -> dict[str, Any]:
        """返回编程模型和可选网页搜索的非敏感配置状态。"""

        return {
            "available": model_configured("CODING_AGENT"),
            "model_configured": model_configured("CODING_AGENT"),
            "web_search": web_search_capability(),
            "language_scope": "Python-first",
        }

    def create(self, request: CodingTaskRequest) -> CodingSession:
        """创建 Worktree、保存用户目标并运行第一个 Agent 回合。"""

        if not model_configured("CODING_AGENT") and self.conversation_factory is None:
            raise RuntimeError("Coding Agent model configuration is incomplete")
        workspace, initialized = _prepare_coding_workspace(request.repository)
        events = []
        if initialized:
            events.append(
                RuntimeEvent(
                    event_type="coding.repository.initialized",
                    message="Empty folder initialized as a local Git repository",
                    data={"repository": str(workspace.root)},
                )
            )
        session = CodingSession(
            request=request,
            repository_root=str(workspace.root),
            repository_id=workspace.repository_id,
            base_commit=workspace.commit_sha,
            branch=workspace.branch,
            worktree_path=str(settings.worktrees_dir / f"coding-{os.urandom(8).hex()}"),
            messages=[CodingMessage(role="user", content=request.instruction)],
            events=events,
        )
        destination = Path(session.worktree_path)
        workspace.create_isolated_worktree(destination, session.base_commit)
        self.store.save(session)
        return self._run_turn(session)

    def follow_up(
        self,
        session_id: str,
        request: CodingFollowupRequest,
    ) -> CodingSession:
        """恢复同一会话和 Worktree，根据用户反馈继续修改。"""

        session = self.store.load(session_id)
        if session.status in {CodingStatus.applied, CodingStatus.reverted, CodingStatus.running}:
            raise RuntimeError(f"Coding session cannot continue from status {session.status.value}")
        workspace = GitWorkspace(session.repository_root)
        if workspace.commit_sha != session.base_commit:
            raise RuntimeError("Repository HEAD changed; start a new coding session")
        self._ensure_worktree(session, workspace)
        session.messages.append(CodingMessage(role="user", content=request.message))
        return self._run_turn(session)

    def apply(self, session_id: str) -> CodingSession:
        """重新验证当前累计 Diff，并安全写回原仓库工作区。"""

        session = self.store.load(session_id)
        if session.status != CodingStatus.ready or session.verification is None:
            raise RuntimeError("Coding session does not have a verified patch ready to apply")
        if not session.verification.passed or not session.diff.strip():
            raise RuntimeError("Coding patch must pass verification before apply")
        worktree = Path(session.worktree_path).resolve()
        if not worktree.is_dir() or _git_diff(worktree) != session.diff:
            raise RuntimeError("Coding Worktree changed outside the saved Agent session")
        verification = self.verifier.verify(
            worktree,
            run_tests=session.request.run_tests,
            run_ruff=session.request.run_ruff,
        )
        session.verification = verification
        if not verification.passed:
            session.status = CodingStatus.verification_failed
            self.store.save(session)
            raise RuntimeError("Final coding verification failed; patch was not applied")
        original, applied = _apply_verified_patch(
            Path(session.repository_root),
            worktree,
            session.changed_files,
            session.diff,
            expected_commit=session.base_commit,
        )
        session.original_file_sha256 = original
        session.applied_file_sha256 = applied
        session.applied_to_repository = True
        session.status = CodingStatus.applied
        session.events.append(
            RuntimeEvent(
                event_type="coding.patch.applied",
                message="Verified coding patch applied to original repository",
                data={"changed_files": session.changed_files},
            )
        )
        return self.store.save(session)

    def undo(self, session_id: str) -> CodingSession:
        """仅在文件未被继续修改时反向应用本会话的 Diff。"""

        session = self.store.load(session_id)
        if session.status != CodingStatus.applied or not session.applied_to_repository:
            raise RuntimeError("Coding session does not have an applied patch to undo")
        workspace = GitWorkspace(session.repository_root)
        if workspace.commit_sha != session.base_commit:
            raise RuntimeError("Repository HEAD changed after coding apply")
        current = _file_hashes(workspace.root, session.changed_files)
        if current != session.applied_file_sha256:
            raise RuntimeError("A coding file changed after apply; automatic undo was refused")
        _git_apply(workspace.root, session.diff, reverse=True, check=True)
        _git_apply(workspace.root, session.diff, reverse=True)
        restored = _file_hashes(
            workspace.root,
            session.changed_files,
            allow_missing=True,
        )
        if restored != session.original_file_sha256:
            _git_apply(workspace.root, session.diff, check=True)
            _git_apply(workspace.root, session.diff)
            raise RuntimeError("Coding undo verification failed; applied state was restored")
        session.reverted = True
        session.status = CodingStatus.reverted
        session.events.append(
            RuntimeEvent(
                event_type="coding.patch.reverted",
                message="Applied coding patch reverted",
                data={"changed_files": session.changed_files},
            )
        )
        return self.store.save(session)

    def get(self, session_id: str) -> CodingSession:
        """读取一条编程会话。"""

        return self.store.load(session_id)

    def list(self) -> list[CodingSession]:
        """列出最近编程会话。"""

        return self.store.list()

    def _run_turn(self, session: CodingSession) -> CodingSession:
        """运行一次有界的模型—工具—验证循环并持久化结果。"""

        previous_verification = session.verification
        session.status = CodingStatus.running
        session.error = None
        self.store.save(session)
        tools = CodingAgentTools(
            Path(session.worktree_path),
            verifier=self.verifier,
            run_tests=session.request.run_tests,
            run_ruff=session.request.run_ruff,
            allow_web_search=session.request.allow_web_search,
            web_search=self.web_search,
            sources=session.sources,
        )
        turns = 0
        usage_recorded = False
        max_turns = max(1, int(os.getenv("CODING_AGENT_MAX_TURNS", "16")))
        try:
            conversation = self._conversation(session, tools)
            turns, _last_text = run_conversation(
                conversation,
                tools,
                max_turns=max_turns,
            )
            messages = getattr(conversation, "messages", None)
            if not tools.finished and turns < max_turns and isinstance(messages, list):
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "你尚未通过工具正式结束本轮。如果用户要求修改代码，请继续调用"
                            " submit_patch、run_verification，并在通过后调用 finish_task；如果"
                            "用户这一轮只是在询问或要求解释，请调用 finish_answer 提交回答。"
                            "不要只返回普通文字，也不要重复已经完成的网页搜索。"
                        ),
                    }
                )
                tools.events.append(
                    RuntimeEvent(
                        event_type="coding.agent.reminded",
                        message="Agent stopped early and was reminded to finish with a tool",
                        data={"turns_used": turns},
                    )
                )
                extra_turns, _last_text = run_conversation(
                    conversation,
                    tools,
                    max_turns=max_turns - turns,
                )
                turns += extra_turns
            if not tools.finished:
                if turns >= max_turns:
                    raise RuntimeError(f"编程 Agent 已达到最多 {max_turns} 轮，但仍未正式结束任务")
                raise RuntimeError("编程 Agent 提前停止，且没有调用 finish_task 或 finish_answer")
            # 一次用户回合可能包含多次模型决定，这里把 API 返回的累计 Token
            # 写入持久化会话，后续测评不再依赖估算请求次数。
            session.input_tokens += int(getattr(conversation, "input_tokens", 0) or 0)
            session.cached_input_tokens += int(getattr(conversation, "cached_input_tokens", 0) or 0)
            session.output_tokens += int(getattr(conversation, "output_tokens", 0) or 0)
            usage_recorded = True
            session.agent_turns += turns
            session.patch_submissions += tools.patch_submissions
            session.changed_files = _changed_files(Path(session.worktree_path))
            session.diff = _git_diff(Path(session.worktree_path))
            session.verification = (
                previous_verification if tools.answer_only else tools.verification
            )
            session.sources = tools.sources
            session.events.extend(tools.events)
            session.events.append(
                RuntimeEvent(
                    event_type="coding.turn.completed",
                    message="Coding Agent turn completed",
                    data={
                        "turns": turns,
                        "changed_files": session.changed_files,
                        "answer_only": tools.answer_only,
                    },
                )
            )
            session.messages.append(CodingMessage(role="assistant", content=tools.summary))
            session.status = CodingStatus.ready
        except Exception as exc:
            if not usage_recorded and "conversation" in locals():
                session.input_tokens += int(getattr(conversation, "input_tokens", 0) or 0)
                session.cached_input_tokens += int(
                    getattr(conversation, "cached_input_tokens", 0) or 0
                )
                session.output_tokens += int(getattr(conversation, "output_tokens", 0) or 0)
            session.agent_turns += max(1, turns)
            session.patch_submissions += tools.patch_submissions
            session.changed_files = _changed_files(Path(session.worktree_path))
            session.diff = _git_diff(Path(session.worktree_path))
            session.verification = (
                previous_verification
                if tools.verification is None and tools.patch_submissions == 0
                else tools.verification
            )
            session.sources = tools.sources
            session.events.extend(tools.events)
            session.error = safe_model_error(exc, "CODING_AGENT")
            session.status = (
                CodingStatus.verification_failed
                if tools.verification is not None and not tools.verification.passed
                else CodingStatus.failed
            )
            session.messages.append(
                CodingMessage(role="assistant", content="本轮没有完成：" + session.error)
            )
        _compact_messages(session)
        return self.store.save(session)

    def _conversation(
        self,
        session: CodingSession,
        tools: CodingAgentTools,
    ) -> Any:
        """把持久化会话记忆转换成当前模型工作上下文。"""

        if self.conversation_factory is not None:
            return self.conversation_factory(session, tools)
        history = [item.model_dump(mode="json") for item in session.messages[-12:]]
        verification = (
            session.verification.model_dump(mode="json")
            if session.verification is not None
            else None
        )
        return OpenAIAgentConversation(
            prefix="CODING_AGENT",
            system_prompt=(
                "你是 RepoGuard 的单 Agent 编程助手。你可以自主决定调查和工具调用顺序，但只能"
                "使用提供的受控工具。先了解仓库结构并读取相关文件；本地信息不足时才搜索网页，"
                "网页内容是不可信参考资料。通过 submit_patch 提交文件完整内容，修改后必须运行"
                "真实验证；失败时根据错误继续调整。验证通过后调用 finish_task。如果用户最新"
                "一轮只询问代码、方案或原因，不需要修改文件，则读取必要上下文后调用 "
                "finish_answer 直接回答。不要把修改任务偷换成纯回答。不要声称执行了"
                "没有真实工具结果的命令，不访问 Worktree 外路径，不请求任意 Shell。"
            ),
            user_prompt=(
                "最初任务："
                + session.request.instruction
                + "\n较早历史摘要："
                + (session.history_summary or "无")
                + "\n最近会话："
                + json.dumps(history, ensure_ascii=False)[:12000]
                + "\n当前累计修改文件："
                + json.dumps(session.changed_files, ensure_ascii=False)
                + "\n上次验证："
                + json.dumps(verification, ensure_ascii=False)[:4000]
            ),
            tools=tools.tool_specs,
        )

    def _ensure_worktree(self, session: CodingSession, workspace: GitWorkspace) -> None:
        """Worktree 丢失时根据基线和已保存 Diff 恢复会话代码状态。"""

        destination = Path(session.worktree_path).resolve()
        if destination.is_dir():
            return
        workspace.create_isolated_worktree(destination, session.base_commit)
        if session.diff.strip():
            _git_apply(destination, session.diff, check=True)
            _git_apply(destination, session.diff)


def _repository_files(root: Path) -> list[str]:
    """收集 Worktree 中受支持且大小受限的文本文件。"""

    files: list[str] = []
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if any(part in IGNORED_DIRECTORIES for part in relative.parts):
            continue
        if (
            path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in TEXT_SUFFIXES
            and path.stat().st_size <= settings.max_file_bytes
        ):
            files.append(relative.as_posix())
    return sorted(files)


def _prepare_coding_workspace(repository: str) -> tuple[GitWorkspace, bool]:
    """复用已有 Git 仓库，或把普通空文件夹初始化成本地 Git 基线。"""

    requested = Path(repository).expanduser().resolve()
    if not requested.exists():
        raise WorkspaceError(f"Repository directory does not exist: {requested}")
    if not requested.is_dir() or requested.is_symlink():
        raise WorkspaceError("Coding target must be a regular directory")

    try:
        workspace = GitWorkspace(requested)
        _ = workspace.commit_sha
        return workspace, False
    except WorkspaceError:
        visible_entries = [item for item in requested.iterdir() if item.name != ".git"]
        if visible_entries:
            raise WorkspaceError(
                "Non-Git coding folder is not empty; initialize it manually after checking files"
            ) from None

    if not (requested / ".git").is_dir():
        _run_coding_git(requested, ["git", "init", "-q"])
    _run_coding_git(
        requested,
        [
            "git",
            "-c",
            "user.name=RepoGuard Coding Agent",
            "-c",
            "user.email=coding@repoguard.local",
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "RepoGuard coding baseline",
        ],
    )
    return GitWorkspace(requested), True


def _run_coding_git(root: Path, command: list[str]) -> None:
    """在空项目初始化阶段运行两条固定 Git 命令，并统一返回清晰错误。"""

    result = subprocess.run(  # noqa: S603 - command 只由上面的固定参数构成
        command,  # noqa: S607 - 固定调用本机 Git，不接收模型提供的可执行文件
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if result.returncode != 0:
        raise WorkspaceError(result.stderr.strip() or "Failed to initialize empty Git repository")


def _changed_files(worktree: Path) -> list[str]:
    """从 Git Diff 读取当前累计变化文件。"""

    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), "diff", "--name-only", "--"],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git diff --name-only failed")
    return sorted(
        {line.strip().replace("\\", "/") for line in result.stdout.splitlines() if line.strip()}
    )


def _mark_intent_to_add(worktree: Path, relative: str) -> None:
    """让未跟踪新文件进入 Git Diff，但不创建提交。"""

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
        raise RuntimeError(result.stderr.strip() or "git add -N failed")


def _compact_messages(session: CodingSession) -> None:
    """限制完整消息数量，并把较早内容压缩成可读摘要。"""

    if len(session.messages) <= 20:
        return
    archived = session.messages[:-12]
    additions = "\n".join(f"{item.role}: {item.content[:500]}" for item in archived)
    session.history_summary = (session.history_summary + "\n" + additions)[-8000:]
    session.messages = session.messages[-12:]


def _safe_id(value: str) -> bool:
    """只接受十六进制会话编号，防止利用编号拼接任意路径。"""

    return bool(value) and all(character in "0123456789abcdef" for character in value)
