"""持续编程会话、网页搜索工具、写回和撤销测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import initialize_git_repository

from repoguard.agent_core import ToolInvocation
from repoguard.coding import CodingAgentTools, CodingService, CodingSessionStore
from repoguard.models import (
    CodingFollowupRequest,
    CodingStatus,
    CodingTaskRequest,
    ExternalEvidence,
)
from repoguard.verification import Verifier
from repoguard.workspace import WorkspaceError


class ScriptedConversation:
    """按预先给定顺序返回工具调用，用来代替真实模型。"""

    def __init__(self, script: list[list[ToolInvocation]]) -> None:
        """保存本轮工具调用脚本和观察结果。"""

        self.script = list(script)
        self.observations: list[dict[str, Any]] = []
        self.last_text = ""

    def decide(self) -> list[ToolInvocation]:
        """每次返回下一组工具调用，没有剩余步骤时结束。"""

        return self.script.pop(0) if self.script else []

    def observe(self, _invocation: ToolInvocation, result: dict[str, Any]) -> None:
        """记录真实工具结果，模拟写回模型工作记忆。"""

        self.observations.append(result)


class ConversationFactory:
    """依次为首次需求和后续返工提供两段假模型脚本。"""

    def __init__(self, scripts: list[list[list[ToolInvocation]]]) -> None:
        self.scripts = list(scripts)

    def __call__(self, _session: Any, _tools: CodingAgentTools) -> ScriptedConversation:
        """为当前 Agent 回合创建一份独立假对话。"""

        return ScriptedConversation(self.scripts.pop(0))


class EarlyStopConversation(ScriptedConversation):
    """模拟模型搜索后只返回文字，供自动提醒恢复测试使用。"""

    def __init__(self, script: list[list[ToolInvocation]]) -> None:
        super().__init__(script)
        self.messages: list[dict[str, str]] = []

    def decide(self) -> list[ToolInvocation]:
        """遇到空步骤时模拟普通文字回答，后续仍保留未执行工具。"""

        if not self.script:
            return []
        invocations = self.script.pop(0)
        if not invocations:
            self.last_text = "搜索已经完成。"
        return invocations


class FakeWebSearch:
    """返回固定且重复的网址，用来验证编程工具去重。"""

    def search(self, query: str, *, max_results: int = 5) -> list[ExternalEvidence]:
        """返回两条相同网址的结构化网页摘要。"""

        return [
            ExternalEvidence(
                claim=f"Python 官方建议：{query}",
                source_url="https://docs.python.org/3/library/ast.html",
                source_type="official",
                confidence=0.9,
            ),
            ExternalEvidence(
                claim="重复来源",
                source_url="https://docs.python.org/3/library/ast.html/",
                source_type="official",
                confidence=0.8,
            ),
        ][:max_results]


def _repository(root: Path) -> Path:
    """创建带真实 pytest 的最小 Python Git 仓库。"""

    root.mkdir()
    (root / "app.py").write_text(
        "def increment(value):\n    return value\n",
        encoding="utf-8",
    )
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_app.py").write_text(
        "from app import increment\n\n\ndef test_increment():\n    assert increment(1) == 2\n",
        encoding="utf-8",
    )
    return initialize_git_repository(root)


def _first_turn() -> list[list[ToolInvocation]]:
    """首次任务把 increment 从原样返回改成加一。"""

    return [
        [ToolInvocation("1", "list_files", {})],
        [ToolInvocation("2", "read_file", {"file_path": "app.py"})],
        [
            ToolInvocation(
                "3",
                "submit_patch",
                {
                    "changes": [
                        {
                            "file_path": "app.py",
                            "content": "def increment(value):\n    return value + 1\n",
                        }
                    ],
                    "rationale": "实现用户要求并让已有测试通过",
                },
            )
        ],
        [ToolInvocation("4", "run_verification", {})],
        [ToolInvocation("5", "finish_task", {"summary": "已实现加一并通过测试。"})],
    ]


def _followup_turn() -> list[list[ToolInvocation]]:
    """后续返工把行为改成加二，同时修改测试并创建说明文件。"""

    return [
        [ToolInvocation("6", "read_file", {"file_path": "app.py"})],
        [
            ToolInvocation(
                "7",
                "submit_patch",
                {
                    "changes": [
                        {
                            "file_path": "app.py",
                            "content": "def increment(value):\n    return value + 2\n",
                        },
                        {
                            "file_path": "tests/test_app.py",
                            "content": (
                                "from app import increment\n\n\n"
                                "def test_increment():\n    assert increment(1) == 3\n"
                            ),
                        },
                        {
                            "file_path": "CHANGE_NOTE.md",
                            "content": "# 修改说明\n\nincrement 现在增加 2。\n",
                        },
                    ],
                    "rationale": "根据用户追问调整行为和回归测试",
                },
            )
        ],
        [ToolInvocation("8", "inspect_diff", {})],
        [ToolInvocation("9", "run_verification", {})],
        [ToolInvocation("10", "finish_task", {"summary": "已按反馈改成加二并通过测试。"})],
    ]


def _answer_turn() -> list[list[ToolInvocation]]:
    """用户只问代码原理时读取文件并通过 finish_answer 直接回答。"""

    return [
        [ToolInvocation("answer-1", "read_file", {"file_path": "app.py"})],
        [
            ToolInvocation(
                "answer-2",
                "finish_answer",
                {"answer": "increment 接收一个数字并返回它加一后的结果。"},
            )
        ],
    ]


def _greenfield_turn() -> list[list[ToolInvocation]]:
    """在空项目中一次创建两个互相导入的 Python 脚本并验证。"""

    return [
        [
            ToolInvocation(
                "green-1",
                "submit_patch",
                {
                    "changes": [
                        {
                            "file_path": "calculator.py",
                            "content": "def add(left, right):\n    return left + right\n",
                        },
                        {
                            "file_path": "main.py",
                            "content": (
                                "from calculator import add\n\n\n"
                                "def main():\n    print(add(1, 2))\n\n\n"
                                "if __name__ == '__main__':\n    main()\n"
                            ),
                        },
                    ],
                    "rationale": "创建用户要求的两个脚本",
                },
            )
        ],
        [ToolInvocation("green-2", "run_verification", {})],
        [
            ToolInvocation(
                "green-3",
                "finish_task",
                {"summary": "已创建两个 Python 脚本并通过编译验证。"},
            )
        ],
    ]


def test_coding_session_supports_followup_apply_and_undo(tmp_path: Path) -> None:
    """同一会话必须能持续返工、创建文件、验证、写回和撤销。"""

    repository = _repository(tmp_path / "repository")
    factory = ConversationFactory([_first_turn(), _answer_turn(), _followup_turn()])
    service = CodingService(
        store=CodingSessionStore(tmp_path / "sessions"),
        verifier=Verifier(),
        conversation_factory=factory,
    )
    session = service.create(
        CodingTaskRequest(
            repository=str(repository),
            instruction="让 increment 返回输入值加一",
            run_ruff=False,
            allow_web_search=False,
        )
    )
    try:
        assert session.status == CodingStatus.ready
        assert session.verification and session.verification.passed
        assert "return value + 1" in Path(session.worktree_path, "app.py").read_text(
            encoding="utf-8"
        )
        assert "return value\n" in (repository / "app.py").read_text(encoding="utf-8")

        answered = service.follow_up(
            session.session_id,
            CodingFollowupRequest(message="这个函数是做什么的？只解释，不修改代码"),
        )
        assert answered.status == CodingStatus.ready
        assert answered.verification and answered.verification.passed
        assert answered.diff == session.diff
        assert answered.messages[-1].content.startswith("increment 接收")

        session = service.follow_up(
            session.session_id,
            CodingFollowupRequest(message="我不满意，改成加二并写一份说明"),
        )
        assert session.status == CodingStatus.ready
        assert session.verification and session.verification.passed
        assert {"app.py", "tests/test_app.py", "CHANGE_NOTE.md"} <= set(session.changed_files)
        assert session.messages[-2].content.startswith("我不满意")
        assert session.messages[-1].role == "assistant"

        applied = service.apply(session.session_id)
        assert applied.status == CodingStatus.applied
        assert "return value + 2" in (repository / "app.py").read_text(encoding="utf-8")
        assert (repository / "CHANGE_NOTE.md").is_file()

        reverted = service.undo(session.session_id)
        assert reverted.status == CodingStatus.reverted
        assert "return value\n" in (repository / "app.py").read_text(encoding="utf-8")
        assert not (repository / "CHANGE_NOTE.md").exists()
    finally:
        subprocess.run(  # noqa: S603 - 测试只运行下面固定的 Git 清理命令
            ["git", "-C", str(repository), "worktree", "remove", "--force", session.worktree_path],  # noqa: S607
            check=False,
            capture_output=True,
        )


def test_coding_web_search_is_optional_deduplicated_and_path_scoped(tmp_path: Path) -> None:
    """网页搜索必须可关闭、来源去重，文件读取不能逃出仓库。"""

    repository = _repository(tmp_path / "repository")
    tools = CodingAgentTools(
        repository,
        verifier=Verifier(),
        run_tests=False,
        run_ruff=False,
        allow_web_search=True,
        web_search=FakeWebSearch(),
    )
    result = tools.execute("search_web", {"query": "ast.literal_eval"})
    assert result["ok"]
    assert len(result["results"]) == 1
    assert len(tools.sources) == 1
    rejected = tools.execute("read_file", {"file_path": "../outside.py"})
    assert not rejected["ok"]

    disabled = CodingAgentTools(
        repository,
        verifier=Verifier(),
        run_tests=False,
        run_ruff=False,
        allow_web_search=False,
        web_search=FakeWebSearch(),
    )
    assert not disabled.execute("search_web", {"query": "Python docs"})["ok"]


def test_empty_folder_becomes_multi_file_coding_project(tmp_path: Path) -> None:
    """普通空文件夹应自动建立 Git 基线，并支持多文件写回和撤销。"""

    repository = tmp_path / "empty-project"
    repository.mkdir()
    service = CodingService(
        store=CodingSessionStore(tmp_path / "sessions"),
        verifier=Verifier(),
        conversation_factory=ConversationFactory([_greenfield_turn()]),
    )
    session = service.create(
        CodingTaskRequest(
            repository=str(repository),
            instruction="创建一个包含两个脚本的计算器",
            run_tests=True,
            run_ruff=False,
            allow_web_search=False,
        )
    )
    try:
        assert (repository / ".git").is_dir()
        assert session.status == CodingStatus.ready
        assert session.verification and session.verification.passed
        assert set(session.changed_files) == {"calculator.py", "main.py"}
        assert any(event.event_type == "coding.repository.initialized" for event in session.events)
        assert not (repository / "calculator.py").exists()

        applied = service.apply(session.session_id)
        assert applied.status == CodingStatus.applied
        assert (repository / "calculator.py").is_file()
        assert (repository / "main.py").is_file()

        reverted = service.undo(session.session_id)
        assert reverted.status == CodingStatus.reverted
        assert not (repository / "calculator.py").exists()
        assert not (repository / "main.py").exists()
    finally:
        subprocess.run(  # noqa: S603 - 测试只运行固定 Git 清理命令
            [  # noqa: S607
                "git",
                "-C",
                str(repository),
                "worktree",
                "remove",
                "--force",
                session.worktree_path,
            ],
            check=False,
            capture_output=True,
        )


def test_non_git_folder_with_files_is_not_initialized_automatically(tmp_path: Path) -> None:
    """非空普通目录必须拒绝自动建仓，避免意外记录用户已有文件。"""

    repository = tmp_path / "existing-files"
    repository.mkdir()
    (repository / ".env").write_text("SECRET=do-not-record\n", encoding="utf-8")
    service = CodingService(
        store=CodingSessionStore(tmp_path / "sessions"),
        conversation_factory=ConversationFactory([]),
    )
    with pytest.raises(WorkspaceError, match="not empty"):
        service.create(CodingTaskRequest(repository=str(repository), instruction="创建项目"))
    assert not (repository / ".git").exists()


def test_agent_is_reminded_once_after_stopping_before_finish(tmp_path: Path) -> None:
    """模型搜索后提前只回复文字时，应在总轮数内提醒并继续完成修改。"""

    repository = tmp_path / "early-stop"
    repository.mkdir()
    conversation = EarlyStopConversation(
        [
            [ToolInvocation("stop-1", "search_web", {"query": "Python decimal docs"})],
            [],
            [
                ToolInvocation(
                    "stop-2",
                    "submit_patch",
                    {
                        "changes": [
                            {
                                "file_path": "main.py",
                                "content": "print('completed after reminder')\n",
                            }
                        ],
                        "rationale": "根据资料完成用户要求",
                    },
                )
            ],
            [ToolInvocation("stop-3", "run_verification", {})],
            [
                ToolInvocation(
                    "stop-4",
                    "finish_task",
                    {"summary": "自动提醒后继续修改并通过验证。"},
                )
            ],
        ]
    )
    service = CodingService(
        store=CodingSessionStore(tmp_path / "sessions"),
        verifier=Verifier(),
        web_search=FakeWebSearch(),
        conversation_factory=lambda _session, _tools: conversation,
    )
    session = service.create(
        CodingTaskRequest(
            repository=str(repository),
            instruction="搜索资料后创建 main.py",
            run_tests=True,
            run_ruff=False,
            allow_web_search=True,
        )
    )
    try:
        assert session.status == CodingStatus.ready
        assert session.verification and session.verification.passed
        assert any(event.event_type == "coding.agent.reminded" for event in session.events)
        assert any("finish_answer" in item.get("content", "") for item in conversation.messages)
    finally:
        subprocess.run(  # noqa: S603 - 测试只运行固定 Git 清理命令
            [  # noqa: S607
                "git",
                "-C",
                str(repository),
                "worktree",
                "remove",
                "--force",
                session.worktree_path,
            ],
            check=False,
            capture_output=True,
        )
