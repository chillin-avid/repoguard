"""Python 确定性代码分析器。"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from .models import ReviewFinding, Severity
from .workspace import GitWorkspace, file_sha256, process_environment

SEVERITY_BY_RUFF_PREFIX = {
    "S": Severity.medium,
    "B": Severity.medium,
    "F": Severity.low,
    "E": Severity.low,
    "UP": Severity.low,
}

RUFF_BASELINE_SELECT = "E,F,I,B,UP,S"

# RepoGuard 保留稳定的中文规则编号，但检测证据来自 Ruff。
RUFF_CANONICAL_RULES = {
    "invalid-syntax": "RG000",
    "S307": "RG001",
    "S102": "RG002",
    "S602": "RG003",
    "B006": "RG004",
    "E722": "RG005",
    "S113": "RG006",
    "S506": "RG007",
    "S306": "RG008",
}

CANONICAL_SEVERITY = {
    "RG000": Severity.critical,
    "RG001": Severity.high,
    "RG002": Severity.critical,
    "RG003": Severity.critical,
    "RG004": Severity.medium,
    "RG005": Severity.medium,
    "RG006": Severity.medium,
    "RG007": Severity.high,
    "RG008": Severity.high,
}


class ProjectPolicyVisitor(ast.NodeVisitor):
    """检查 Ruff 未覆盖、但对长时间运行的 Agent 很重要的项目策略。"""

    SUBPROCESS_CALLS = {"run", "call", "check_call", "check_output"}

    def __init__(self, relative_path: str, source: str) -> None:
        """缓存相对路径、源码行和哈希，供所有规则复用。"""

        self.relative_path = relative_path
        self.source = source
        self.lines = source.splitlines()
        self.source_hash = file_sha256(source)
        self.findings: list[ReviewFinding] = []
        self.subprocess_modules: set[str] = {"subprocess"}
        self.subprocess_functions: dict[str, str] = {}

    def _evidence(self, node: ast.AST) -> str:
        """提取短代码证据，避免把整个文件塞进 Finding 或模型上下文。"""

        line = getattr(node, "lineno", 1)
        if 1 <= line <= len(self.lines):
            return self.lines[line - 1].strip()[:300]
        return ast.get_source_segment(self.source, node) or ""

    def _add(
        self,
        node: ast.AST,
        *,
        rule_id: str,
        severity: Severity,
        title: str,
        description: str,
        suggestion: str,
    ) -> None:
        """统一构造项目策略 Finding。"""

        self.findings.append(
            ReviewFinding(
                rule_id=rule_id,
                severity=severity,
                title=title,
                description=description,
                file_path=self.relative_path,
                line_start=getattr(node, "lineno", 1),
                line_end=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                evidence=self._evidence(node),
                suggestion=suggestion,
                source="policy_ast",
                file_sha256=self.source_hash,
                metadata={
                    "col_offset": getattr(node, "col_offset", 0),
                    "end_col_offset": getattr(node, "end_col_offset", 0),
                },
            )
        )

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            if item.name == "subprocess":
                self.subprocess_modules.add(item.asname or item.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "subprocess":
            for item in node.names:
                if item.name in self.SUBPROCESS_CALLS:
                    self.subprocess_functions[item.asname or item.name] = item.name
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        function = self._subprocess_function(node.func)
        if function and self._has_unbounded_timeout(node):
            self._add(
                node,
                rule_id="RG010",
                severity=Severity.medium,
                title="外部子进程未设置超时",
                description=("外部命令如果卡住，会长期占用审查、验证或研究工作线程。"),
                suggestion="为 subprocess 调用设置明确的 timeout，并处理 TimeoutExpired。",
            )
        self.generic_visit(node)

    def _subprocess_function(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.subprocess_functions.get(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in self.subprocess_modules and node.attr in self.SUBPROCESS_CALLS:
                return node.attr
        return None

    @staticmethod
    def _has_unbounded_timeout(node: ast.Call) -> bool:
        # **kwargs 可能携带 timeout；无法确定时不冒充确定性 Finding。
        if any(keyword.arg is None for keyword in node.keywords):
            return False
        timeout = next((item.value for item in node.keywords if item.arg == "timeout"), None)
        return timeout is None or (isinstance(timeout, ast.Constant) and timeout.value is None)


class ProjectPolicyAnalyzer:
    """逐文件运行 RepoGuard 自有策略；通用 Python 检测交给 Ruff。"""

    def analyze(self, workspace: GitWorkspace, files: list[Path]) -> list[ReviewFinding]:
        """分析给定文件列表，不因单个文件语法错误中断整个仓库。"""

        findings: list[ReviewFinding] = []
        for path in files:
            relative = workspace.relative(path)
            source = workspace.read_text(path)
            try:
                tree = ast.parse(source, filename=relative)
            except SyntaxError as exc:
                line = max(exc.lineno or 1, 1)
                evidence = source.splitlines()[line - 1].strip() if source.splitlines() else ""
                findings.append(
                    ReviewFinding(
                        rule_id="RG000",
                        severity=Severity.critical,
                        title="Python 语法错误",
                        description=f"Python 解析器无法读取该文件：{exc.msg}",
                        file_path=relative,
                        line_start=line,
                        line_end=line,
                        evidence=evidence,
                        suggestion="先修复该行语法错误，再进行后续语义审查。",
                        file_sha256=file_sha256(source),
                    )
                )
                continue
            visitor = ProjectPolicyVisitor(relative, source)
            visitor.visit(tree)
            findings.extend(visitor.findings)
        return findings


class RuffAnalyzer:
    """运行 RepoGuard 固定的 Ruff 基线并保存可审批的精确修复 edits。"""

    def analyze(self, workspace: GitWorkspace, files: list[Path]) -> list[ReviewFinding]:
        """一次性调用 Ruff JSON 输出，安全解析每条记录和源码证据。"""

        if not files:
            return []
        try:
            import ruff  # noqa: F401
        except ImportError as exc:
            raise RuntimeError("Ruff is required for repository review") from exc
        relative_files = [workspace.relative(path) for path in files]
        # 使用当前 Python 解释器启动 Ruff，以 JSON 格式一次检查全部文件且禁用缓存。
        result = subprocess.run(  # noqa: S603 - executable and arguments are fixed above
            [
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--output-format",
                "json",
                "--no-cache",
                "--select",
                RUFF_BASELINE_SELECT,
                *relative_files,
            ],
            cwd=workspace.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=process_environment(),
            timeout=60,
            shell=False,
        )
        try:
            records = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(result.stderr.strip() or "Ruff returned invalid JSON") from exc
        if result.returncode not in {0, 1}:
            raise RuntimeError(result.stderr.strip() or "Ruff review failed")
        findings: list[ReviewFinding] = []
        for record in records:
            code = str(record.get("code") or "RUFF")
            filename = Path(str(record.get("filename") or ""))
            if not filename.is_absolute():
                filename = workspace.root / filename
            filename = filename.resolve()

            try:
                relative = filename.relative_to(workspace.root).as_posix()
                source = workspace.read_text(workspace.safe_path(relative))
            except (ValueError, OSError):
                continue

            location = record.get("location") or {}
            end_location = record.get("end_location") or location
            line = max(int(location.get("row") or 1), 1)
            lines = source.splitlines()
            evidence = lines[line - 1].strip()[:300] if line <= len(lines) else ""

            canonical_rule = RUFF_CANONICAL_RULES.get(code)
            rule_id = canonical_rule or f"RUFF-{code}"
            prefix = "UP" if code.startswith("UP") else code[:1]

            fix = record.get("fix") if isinstance(record.get("fix"), dict) else None
            applicability = str((fix or {}).get("applicability") or "").lower()
            edits = _normalize_ruff_edits((fix or {}).get("edits"))
            custom_fixable, custom_col_offset = _custom_fix_location(
                code,
                source,
                line,
                int(location.get("column") or 1),
            )
            safe_ruff_fix = applicability == "safe" and bool(edits)
            metadata = {
                "ruff_code": code,
                "ruff_location": {
                    "row": line,
                    "column": max(int(location.get("column") or 1), 1),
                    "end_row": max(int(end_location.get("row") or line), line),
                    "end_column": max(int(end_location.get("column") or 1), 1),
                },
            }
            if custom_col_offset is not None:
                metadata["col_offset"] = custom_col_offset
            if edits:
                metadata["ruff_fix"] = {
                    "applicability": applicability,
                    "message": str((fix or {}).get("message") or ""),
                    "edits": edits,
                }

            findings.append(
                ReviewFinding(
                    rule_id=rule_id,
                    severity=CANONICAL_SEVERITY.get(
                        rule_id,
                        SEVERITY_BY_RUFF_PREFIX.get(prefix, Severity.low),
                    ),
                    title=f"Ruff 规则 {code} 检查未通过",
                    description=_ruff_description(code),
                    file_path=relative,
                    line_start=line,
                    line_end=max(int(end_location.get("row") or line), line),
                    evidence=evidence,
                    suggestion="根据规则编号检查对应代码；确认不改变业务行为后再应用修改。",
                    confidence=0.99,
                    source="ruff",
                    auto_fixable=custom_fixable or safe_ruff_fix,
                    file_sha256=file_sha256(source),
                    metadata=metadata,
                )
            )
        return findings


def deduplicate_findings(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """按规则、文件和精确位置去重，并按严重级别稳定排序。"""

    unique: dict[tuple[str, str, int, int], ReviewFinding] = {}
    for finding in findings:
        # 列位置不能省略，否则同一行的两个 eval 或两个 Ruff edit 会被错误合并。
        column = 0 if finding.rule_id == "RG000" else _finding_column(finding)
        key = (finding.rule_id, finding.file_path, finding.line_start, column)
        unique.setdefault(key, finding)
    rank = {
        Severity.critical: 0,
        Severity.high: 1,
        Severity.medium: 2,
        Severity.low: 3,
        Severity.info: 4,
    }

    return sorted(
        unique.values(),
        key=lambda item: (
            rank[item.severity],
            item.file_path,
            item.line_start,
            _finding_column(item),
            item.rule_id,
        ),
    )


def _qualified_name(node: ast.AST) -> str:
    """递归还原 Attribute，得到 requests.get、subprocess.run 等名字。"""

    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _qualified_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _normalize_ruff_edits(value: object) -> list[dict[str, object]]:
    """只保留 Ruff edit 协议中应用补丁所需的受控字段。"""

    if not isinstance(value, list):
        return []
    normalized: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        location = item.get("location")
        end_location = item.get("end_location")
        if not isinstance(location, dict) or not isinstance(end_location, dict):
            continue
        try:
            start_row = max(int(location.get("row") or 1), 1)
            start_column = max(int(location.get("column") or 1), 1)
            end_row = max(int(end_location.get("row") or start_row), start_row)
            end_column = max(int(end_location.get("column") or 1), 1)
        except (TypeError, ValueError):
            continue
        normalized.append(
            {
                "content": str(item.get("content") or ""),
                "location": {"row": start_row, "column": start_column},
                "end_location": {"row": end_row, "column": end_column},
            }
        )
    return normalized


def _custom_fix_location(
    code: str,
    source: str,
    line: int,
    ruff_column: int,
) -> tuple[bool, int | None]:
    """判断 S307/S506 是否符合 RepoGuard 自研修复器支持的调用形态。"""

    if code not in {"S307", "S506"}:
        return False, None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False, None
    candidates: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or node.lineno != line:
            continue
        name = _qualified_name(node.func)
        if code == "S307" and name == "eval":
            candidates.append(node)
        elif (
            code == "S506"
            and name == "yaml.load"
            and not any(keyword.arg == "Loader" for keyword in node.keywords)
        ):
            candidates.append(node)
    if not candidates:
        return False, None
    exact = [node for node in candidates if _character_column(source, node) == ruff_column]
    node = exact[0] if len(exact) == 1 else candidates[0] if len(candidates) == 1 else None
    return (node is not None, node.col_offset if node is not None else None)


def _character_column(source: str, node: ast.AST) -> int:
    """把 AST 的 UTF-8 字节列换算为 Ruff 使用的一基字符列。"""

    line = source.splitlines()[node.lineno - 1]
    prefix = line.encode("utf-8")[: node.col_offset].decode("utf-8", errors="ignore")
    return len(prefix) + 1


def _ruff_description(code: str) -> str:
    """把 Ruff 规则前缀翻译成对用户友好的中文类别说明。"""

    if code.startswith("S"):
        return f"Ruff 安全检查发现了潜在风险，规则编号为 {code}。"
    if code.startswith("B"):
        return f"Ruff Bugbear 发现了容易引起程序错误的写法，规则编号为 {code}。"
    if code.startswith("F"):
        return f"Ruff 发现了名称、导入或代码正确性问题，规则编号为 {code}。"
    if code.startswith("I"):
        return f"Ruff 发现导入语句的顺序或组织方式不符合项目规范，规则编号为 {code}。"
    if code.startswith("UP"):
        return f"Ruff 建议使用当前 Python 版本中更清晰的语法，规则编号为 {code}。"
    return f"Ruff 静态检查发现代码不符合规则 {code}。"


def _finding_column(finding: ReviewFinding) -> int:
    """统一读取零基列位置，兼容 AST 与 Ruff 两种元数据。"""

    try:
        if "col_offset" in finding.metadata:
            return max(int(finding.metadata["col_offset"]), 0)
        location = finding.metadata.get("ruff_location")
        if isinstance(location, dict):
            return max(int(location.get("column") or 1) - 1, 0)
    except (TypeError, ValueError):
        pass
    return 0


def stable_finding_fingerprint(finding: ReviewFinding) -> str:
    """生成忽略随机 finding_id 的稳定指纹，用于跨 Runtime 一致性测试。"""

    value = (
        f"{finding.rule_id}:{finding.file_path}:{finding.line_start}:"
        f"{_finding_column(finding)}:{finding.evidence}"
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
