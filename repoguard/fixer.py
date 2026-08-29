"""确定性白名单修复器。"""

from __future__ import annotations

import ast
from collections import (
    defaultdict,
)
from pathlib import Path

from .models import (
    ReviewFinding,
)
from .workspace import (
    WorkspaceError,
    file_sha256,
)


class FixError(RuntimeError):
    """Finding 过期、节点无法重定位或修复规则不受支持。"""

    pass


class SafeFixer:
    """小型、可审计的修复目录；未列入 SUPPORTED_RULES 的规则永不自动修改。"""

    CUSTOM_RULES = {"RG001", "RG007"}

    @classmethod
    def supports(cls, finding: ReviewFinding) -> bool:
        """只接受自研白名单修复或 Ruff 明确标记为 safe 的精确 edits。"""

        return finding.rule_id in cls.CUSTOM_RULES or _ruff_safe_edits(finding) is not None

    def apply(self, worktree: Path, findings: list[ReviewFinding]) -> list[str]:
        """按文件分组应用已批准 Finding，并返回真正发生变化的文件。"""

        # 同一文件只读取和写入一次，避免多个 Finding 互相覆盖。   第一步：按文件给问题分组
        by_file: dict[str, list[ReviewFinding]] = defaultdict(list)
        for finding in findings:
            if not self.supports(finding):
                raise FixError(f"No deterministic fixer for {finding.rule_id}")
            by_file[finding.file_path].append(finding)

        changed: list[str] = []
        for relative, file_findings in by_file.items():
            path = self._safe_path(worktree, relative)
            original = path.read_text(encoding="utf-8")

            # 第一次防陈旧校验在 commit 层；这里再用文件内容哈希做第二次校验。
            expected_hashes = {finding.file_sha256 for finding in file_findings}
            if len(expected_hashes) != 1 or file_sha256(original) not in expected_hashes:
                raise FixError(f"{relative} changed after review; refusing to apply a stale patch.")
            updated = self._apply_to_source(original, file_findings)

            # 写盘前重新 parse，至少保证确定性替换没有制造 Python 语法错误。
            ast.parse(updated, filename=relative)
            if updated != original:
                path.write_text(updated, encoding="utf-8", newline="\n")
                changed.append(relative)
        return sorted(changed)

    def _apply_to_source(
        self,
        source: str,
        findings: list[ReviewFinding],
    ) -> str:
        """根据 AST 位置重定位调用节点，再从后向前替换源码片段。"""

        tree = ast.parse(source)
        candidates = self._candidate_nodes(tree)

        replacements: list[tuple[int, int, str]] = []
        needs_ast_import = False

        for finding in findings:
            ruff_edits = _ruff_safe_edits(finding)
            if ruff_edits is not None:
                for edit in ruff_edits:
                    start, end = _ruff_edit_offsets(source, edit)
                    replacements.append((start, end, str(edit["content"])))
                continue

            # 行号加列偏移比只靠文本搜索可靠，能区分同一行的多个调用。
            key = (
                finding.rule_id,
                finding.line_start,
                int(finding.metadata.get("col_offset", 0)),
            )
            node = candidates.get(key)

            if node is None:
                raise FixError(f"Could not relocate {finding.rule_id} at line {finding.line_start}")
            start, end = _absolute_offsets(source, node)
            segment = source[start:end]

            if finding.rule_id == "RG001":
                if not segment.lstrip().startswith("eval("):
                    raise FixError("eval call shape is no longer the reviewed shape")
                leading = segment[: len(segment) - len(segment.lstrip())]
                replacement = leading + segment.lstrip().replace("eval(", "ast.literal_eval(", 1)
                replacements.append((start, end, replacement))
                needs_ast_import = True

            elif finding.rule_id == "RG007":
                replacement = segment.replace("yaml.load(", "yaml.safe_load(", 1)
                if replacement == segment:
                    raise FixError("yaml.load call shape is no longer the reviewed shape")
                replacements.append((start, end, replacement))

        replacements = _validate_replacements(replacements)
        for start, end, replacement in sorted(replacements, reverse=True):
            # 倒序替换避免前面的改动让后续字符偏移失效。 如果先修改前面的代码，而且新代码变长：之前保存的位置就失效了。但先替换后面的不会影响前面的
            source = source[:start] + replacement + source[end:]

        if needs_ast_import and not _has_import(source, "ast"):
            source = _insert_import(source, "import ast")
        return source

    @staticmethod
    def _candidate_nodes(tree: ast.AST) -> dict[tuple[str, int, int], ast.Call]:
        """建立“规则 + 行 + 列 → AST 调用节点”的可重定位索引。"""

        result: dict[tuple[str, int, int], ast.Call] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _qualified_name(node.func)
            if name == "eval":
                result[("RG001", node.lineno, node.col_offset)] = node
            elif name == "yaml.load" and not any(
                keyword.arg == "Loader" for keyword in node.keywords
            ):
                result[("RG007", node.lineno, node.col_offset)] = node
        return result

    @staticmethod
    def _safe_path(worktree: Path, relative: str) -> Path:
        """确保修复目标是隔离 Worktree 内的普通文件。"""

        root = worktree.resolve()
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise WorkspaceError(f"Patch path escapes worktree: {relative}") from exc
        if not path.is_file() or path.is_symlink():
            raise WorkspaceError(f"Patch target is not a regular file: {relative}")
        return path


def _ruff_safe_edits(finding: ReviewFinding) -> list[dict[str, object]] | None:
    """读取单条 Finding 中由本地 Ruff 生成的 safe edit 协议。"""

    fix = finding.metadata.get("ruff_fix")
    if finding.source != "ruff" or not isinstance(fix, dict):
        return None
    if str(fix.get("applicability") or "").lower() != "safe":
        return None
    edits = fix.get("edits")
    if not isinstance(edits, list) or not edits:
        return None
    validated: list[dict[str, object]] = []
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        location = edit.get("location")
        end_location = edit.get("end_location")
        if not isinstance(location, dict) or not isinstance(end_location, dict):
            return None
        try:
            normalized = {
                "content": str(edit.get("content") or ""),
                "location": {
                    "row": int(location["row"]),
                    "column": int(location["column"]),
                },
                "end_location": {
                    "row": int(end_location["row"]),
                    "column": int(end_location["column"]),
                },
            }
        except (KeyError, TypeError, ValueError):
            return None
        validated.append(normalized)
    return validated


def _ruff_edit_offsets(source: str, edit: dict[str, object]) -> tuple[int, int]:
    """把 Ruff 的一基行列位置转换为当前源码的绝对字符偏移。"""

    location = edit["location"]
    end_location = edit["end_location"]
    if not isinstance(location, dict) or not isinstance(end_location, dict):
        raise FixError("Invalid Ruff edit location")
    start = _source_position(source, int(location["row"]), int(location["column"]))
    end = _source_position(
        source,
        int(end_location["row"]),
        int(end_location["column"]),
    )
    if end < start:
        raise FixError("Ruff edit end precedes its start")
    return start, end


def _source_position(source: str, row: int, column: int) -> int:
    """把一基字符行列转换为绝对位置，并拒绝越界 edit。"""

    lines = source.splitlines(keepends=True)
    if not lines:
        lines = [""]
    if row < 1 or row > len(lines):
        raise FixError("Ruff edit row is outside the reviewed file")
    content = lines[row - 1].rstrip("\r\n")
    if column < 1 or column > len(content) + 1:
        raise FixError("Ruff edit column is outside the reviewed line")
    return sum(len(line) for line in lines[: row - 1]) + column - 1


def _validate_replacements(
    replacements: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    """去除完全相同的 edit，并拒绝不同 Finding 产生的重叠修改。"""

    unique = sorted(set(replacements), key=lambda item: (item[0], item[1], item[2]))
    previous: tuple[int, int, str] | None = None
    for current in unique:
        start, end, _replacement = current
        if start < 0 or end < start:
            raise FixError("Invalid replacement range")
        if previous is not None:
            previous_start, previous_end, _ = previous
            overlaps = start < previous_end or (
                start == previous_start and start == end == previous_end
            )
            if overlaps:
                raise FixError("Approved fixes contain overlapping edits")
        previous = current
    return unique


def _absolute_offsets(source: str, node: ast.AST) -> tuple[int, int]:
    """把 AST 的 UTF-8 字节列偏移换算成 Python 字符串绝对偏移。"""

    lines = source.splitlines(keepends=True)
    start_line = lines[node.lineno - 1]
    end_line = lines[node.end_lineno - 1]
    start_column = len(
        start_line.encode("utf-8")[: node.col_offset].decode("utf-8", errors="ignore")
    )
    end_column = len(
        end_line.encode("utf-8")[: node.end_col_offset].decode("utf-8", errors="ignore")
    )
    start = sum(len(line) for line in lines[: node.lineno - 1]) + start_column
    end = sum(len(line) for line in lines[: node.end_lineno - 1]) + end_column
    return start, end


def _has_import(source: str, module: str) -> bool:
    """判断模块是否已经导入，避免重复插入 import ast。"""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Import) and any(alias.name == module for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == module:
            return True
    return False


def _insert_import(source: str, statement: str) -> str:
    """在模块文档字符串和 __future__ 导入之后插入普通 import。"""

    tree = ast.parse(source)
    insert_after = 0
    for index, node in enumerate(tree.body):
        is_docstring = (
            index == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        is_future = isinstance(node, ast.ImportFrom) and node.module == "__future__"
        if is_docstring or is_future:
            insert_after = node.end_lineno or node.lineno
            continue
        break
    lines = source.splitlines(keepends=True)
    lines.insert(insert_after, f"{statement}\n\n\n")
    return "".join(lines)


def _qualified_name(node: ast.AST) -> str:
    """把 Name/Attribute AST 递归还原为 eval、yaml.load 等限定名。"""

    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _qualified_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""
