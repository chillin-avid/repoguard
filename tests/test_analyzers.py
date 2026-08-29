"""AST、Git changed scope 和确定性修复器的单元测试。"""

from __future__ import annotations

from pathlib import Path

from conftest import initialize_git_repository

from repoguard.analyzers import ProjectPolicyAnalyzer, RuffAnalyzer, deduplicate_findings
from repoguard.fixer import SafeFixer
from repoguard.models import ReviewScope
from repoguard.workspace import GitWorkspace


def test_project_policy_finds_unbounded_subprocess_calls(tmp_path: Path) -> None:
    """项目策略只检查 Ruff 未覆盖的子进程超时边界。"""

    source = tmp_path / "service.py"
    source.write_text(
        "import subprocess as sp\n"
        "from subprocess import check_output as output\n\n"
        "sp.run(['git', 'status'])\n"
        "output(['git', 'status'])\n"
        "sp.call(['git', 'status'], timeout=10)\n",
        encoding="utf-8",
    )
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)

    findings = ProjectPolicyAnalyzer().analyze(
        workspace,
        workspace.python_files(ReviewScope.all),
    )

    assert [finding.rule_id for finding in findings] == ["RG010", "RG010"]
    assert all(finding.source == "policy_ast" for finding in findings)


def test_ruff_maps_core_rules_and_preserves_fix_permissions(tmp_path: Path) -> None:
    """通用安全规则来自 Ruff，S307 仍可进入 RepoGuard 自研修复。"""

    source = tmp_path / "service.py"
    source.write_text(
        "import subprocess\n\n"
        "def parse(raw, values=[]):\n"
        "    subprocess.run(raw, shell=True, timeout=10)\n"
        "    return eval(raw)\n",
        encoding="utf-8",
    )
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)

    findings = RuffAnalyzer().analyze(workspace, [source])
    rules = {finding.rule_id for finding in findings}

    assert {"RG001", "RG003", "RG004"} <= rules
    eval_finding = next(item for item in findings if item.rule_id == "RG001")
    assert eval_finding.source == "ruff"
    assert eval_finding.metadata["ruff_code"] == "S307"
    assert eval_finding.auto_fixable


def test_changed_scope_uses_git_diff(tmp_path: Path) -> None:
    """changed 范围只能返回提交后真正发生变化的 Python 文件。"""

    (tmp_path / "first.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "second.py").write_text("value = 2\n", encoding="utf-8")
    initialize_git_repository(tmp_path)
    (tmp_path / "second.py").write_text("value = eval('2')\n", encoding="utf-8")
    workspace = GitWorkspace(tmp_path)

    files = workspace.python_files(ReviewScope.changed)

    assert [workspace.relative(path) for path in files] == ["second.py"]


def test_fixer_handles_utf8_columns_and_two_calls_on_one_line(tmp_path: Path) -> None:
    """AST 字节列偏移在中文源码和同一行多个调用下仍能正确定位。"""

    source = tmp_path / "unicode_service.py"
    source.write_text(
        "def parse(raw):\n    前缀 = '值'\n    return (前缀, eval(raw), eval(\"{'ok': True}\"))\n",
        encoding="utf-8",
    )
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)
    findings = deduplicate_findings(
        [item for item in RuffAnalyzer().analyze(workspace, [source]) if item.rule_id == "RG001"]
    )

    assert len(findings) == 2

    changed = SafeFixer().apply(tmp_path, findings)

    updated = source.read_text(encoding="utf-8")
    assert changed == ["unicode_service.py"]
    assert updated.count("ast.literal_eval(") == 2


def test_ruff_safe_edit_is_applied_exactly(tmp_path: Path) -> None:
    """批准一条 Ruff safe fix 时，只应用该 Finding 携带的精确 edits。"""

    source = tmp_path / "unused.py"
    source.write_text("import os\n\nvalue = 1\n", encoding="utf-8")
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)
    finding = next(
        item
        for item in RuffAnalyzer().analyze(workspace, [source])
        if item.metadata.get("ruff_code") == "F401"
    )

    assert finding.auto_fixable
    assert finding.metadata["ruff_fix"]["applicability"] == "safe"
    changed = SafeFixer().apply(tmp_path, [finding])

    assert changed == ["unused.py"]
    assert source.read_text(encoding="utf-8") == "\nvalue = 1\n"


def test_ruff_unsafe_edit_is_not_approvable(tmp_path: Path) -> None:
    """Ruff 提供但标记为 unsafe 的修改不能进入自动修复。"""

    source = tmp_path / "comparison.py"
    source.write_text("def present(value):\n    return value == None\n", encoding="utf-8")
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)
    finding = next(
        item
        for item in RuffAnalyzer().analyze(workspace, [source])
        if item.metadata.get("ruff_code") == "E711"
    )

    assert not finding.auto_fixable
    assert finding.metadata["ruff_fix"]["applicability"] == "unsafe"


def test_unsafe_yaml_loader_remains_report_only(tmp_path: Path) -> None:
    """S506 只有无 Loader 的简单调用可精确替换，显式危险 Loader 不能自动修。"""

    source = tmp_path / "yaml_service.py"
    source.write_text(
        "import yaml\n\ndef parse(raw):\n    return yaml.load(raw, Loader=yaml.Loader)\n",
        encoding="utf-8",
    )
    initialize_git_repository(tmp_path)
    workspace = GitWorkspace(tmp_path)
    finding = next(
        item
        for item in RuffAnalyzer().analyze(workspace, [source])
        if item.metadata.get("ruff_code") == "S506"
    )

    assert finding.rule_id == "RG007"
    assert not finding.auto_fixable
