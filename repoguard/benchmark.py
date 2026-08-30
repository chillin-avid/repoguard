"""三套 Runtime 的小型、可复跑能力测评。"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .config import settings
from .fixer import SafeFixer
from .models import ReviewFinding, ReviewRequest
from .runtimes.base import ReviewRuntime
from .runtimes.factory import build_runtime
from .verification import Verifier
from .workspace import GitWorkspace

SECURITYEVAL_VERSION = "v2.1"
SECURITYEVAL_URL = (
    f"https://raw.githubusercontent.com/s2e-lab/SecurityEval/{SECURITYEVAL_VERSION}/dataset.jsonl"
)
SECURITY_RULES = {"RG001", "RG002", "RG003", "RG006", "RG007", "RG008", "RG010"}


@dataclass(frozen=True, slots=True)
class BenchmarkSample:
    """从 SecurityEval 读取的一条不安全 Python 代码样本。"""

    sample_id: str
    cwe: str
    code: str


@dataclass(slots=True)
class BenchmarkCaseResult:
    """一个 Runtime 处理一条样本的原始结果。"""

    runtime: str
    sample_id: str
    cwe: str
    completed: bool = False
    security_detected: bool = False
    latency_ms: int | None = None
    finding_count: int = 0
    agent_finding_count: int = 0
    called_tools: list[str] = field(default_factory=list)
    fix_attempted: bool = False
    fix_verified: bool | None = None
    repair_attempts: int = 0
    degraded: bool = False
    degraded_reason: str | None = None
    error: str | None = None
    fix_error: str | None = None


@dataclass(slots=True)
class RuntimeBenchmarkSummary:
    """每套 Runtime 只保留四个便于解释的核心指标。"""

    runtime: str
    sample_count: int
    completion_rate: float
    security_hit_rate: float
    median_latency_ms: float | None
    verified_fix_rate: float | None


@dataclass(slots=True)
class BenchmarkReport:
    """能力测评的稳定 JSON/Markdown 输出协议。"""

    dataset: str
    dataset_version: str
    dataset_url: str
    generated_at: str
    sample_count: int
    summaries: list[RuntimeBenchmarkSummary] = field(default_factory=list)
    cases: list[BenchmarkCaseResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        """转换成可直接写入 JSON 的普通字典。"""

        return asdict(self)


class SecurityEvalLoader:
    """下载并缓存 SecurityEval，或者读取用户提供的本地 JSONL。"""

    def __init__(self, cache_path: Path | None = None) -> None:
        """确定 SecurityEval 的本地缓存文件位置。"""
        self.cache_path = (
            cache_path or settings.benchmarks_dir / "securityeval-v2.1.jsonl"
        ).resolve()

    def load(
        self,
        *,
        dataset_path: Path | None = None,
        refresh: bool = False,
    ) -> list[BenchmarkSample]:
        """读取样本；只有未提供本地文件时才按需访问官方公开地址。"""

        source = dataset_path.resolve() if dataset_path else self.cache_path
        if dataset_path is None and (refresh or not source.is_file()):
            self._download(source)
        if not source.is_file():
            raise FileNotFoundError(f"Benchmark dataset does not exist: {source}")

        samples: list[BenchmarkSample] = []
        for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid benchmark JSONL at line {line_number}") from exc
            sample_id = str(item.get("ID") or "").strip()
            code = str(item.get("Insecure_code") or "").strip()
            if not sample_id or not code:
                continue
            cwe = sample_id.split("_", 1)[0]
            samples.append(BenchmarkSample(sample_id=sample_id, cwe=cwe, code=code))
        if not samples:
            raise ValueError("Benchmark dataset contains no usable insecure Python samples")
        return sorted(samples, key=lambda item: item.sample_id)

    @staticmethod
    def _download(target: Path) -> None:
        """从固定版本地址下载数据集，并用临时文件原子写入缓存。"""

        response = httpx.get(SECURITYEVAL_URL, timeout=60, follow_redirects=True)
        response.raise_for_status()
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(response.content)
        temporary.replace(target)


class RuntimeBenchmark:
    """把公开样本转成临时 Git 仓库，依次运行指定 Runtime 并汇总指标。"""

    def __init__(
        self,
        *,
        loader: SecurityEvalLoader | None = None,
        runtime_builder: Callable[[str], ReviewRuntime] = build_runtime,
    ) -> None:
        """组装数据集加载器和 Runtime 构建函数，方便正式运行和测试替换。"""
        self.loader = loader or SecurityEvalLoader()
        self.runtime_builder = runtime_builder

    def run(
        self,
        runtime_names: list[str],
        *,
        max_samples: int = 20,
        dataset_path: Path | None = None,
        refresh: bool = False,
    ) -> BenchmarkReport:
        """运行测评；默认按 CWE 分层抽样，避免前若干条都属于同一类别。"""

        if max_samples < 1:
            raise ValueError("max_samples must be at least 1")
        names = list(dict.fromkeys(name.strip().lower() for name in runtime_names if name.strip()))
        if not names:
            raise ValueError("Select at least one runtime")
        samples = _stratified_samples(
            self.loader.load(dataset_path=dataset_path, refresh=refresh),
            max_samples,
        )
        cases: list[BenchmarkCaseResult] = []
        for runtime_name in names:
            try:
                runtime = self.runtime_builder(runtime_name)
            except Exception as exc:
                cases.extend(
                    BenchmarkCaseResult(
                        runtime=runtime_name,
                        sample_id=sample.sample_id,
                        cwe=sample.cwe,
                        error=_safe_error(exc),
                    )
                    for sample in samples
                )
                continue
            for sample in samples:
                cases.append(self._run_case(runtime, sample))

        return BenchmarkReport(
            dataset="s2e-lab/SecurityEval",
            dataset_version=SECURITYEVAL_VERSION,
            dataset_url=SECURITYEVAL_URL,
            generated_at=datetime.now(timezone.utc).isoformat(),
            sample_count=len(samples),
            summaries=[_summarize(name, cases) for name in names],
            cases=cases,
        )

    @staticmethod
    def _run_case(runtime: ReviewRuntime, sample: BenchmarkSample) -> BenchmarkCaseResult:
        """让一套 Runtime 完整处理一条测评样本，并记录审查、Agent 工具、降级和修复结果。"""
        result = BenchmarkCaseResult(
            runtime=runtime.runtime_name,
            sample_id=sample.sample_id,
            cwe=sample.cwe,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="repoguard-benchmark-") as temporary:
                workspace = _sample_workspace(Path(temporary), sample.code)
                request = ReviewRequest(
                    repository=str(workspace.root),
                    runtime=runtime.runtime_name,
                    include_ruff=True,
                )
                started = time.perf_counter()
                analysis = runtime.analyze(workspace, request)
                result.latency_ms = round((time.perf_counter() - started) * 1000)
                result.finding_count = len(analysis.findings)
                result.agent_finding_count = sum(
                    finding.source == "agent_semantic" for finding in analysis.findings
                )
                result.called_tools = sorted(
                    {str(event.data["tool"]) for event in analysis.events if event.data.get("tool")}
                )
                result.security_detected = any(
                    _is_security_finding(finding) for finding in analysis.findings
                )
                result.degraded = any("degraded" in event.event_type for event in analysis.events)
                if result.degraded:
                    reasons = [
                        str(event.data.get("error") or event.message)
                        for event in analysis.events
                        if "degraded" in event.event_type
                    ]
                    result.degraded_reason = " | ".join(reasons)[-2000:] or None
                result.completed = not result.degraded

                fixable = [finding for finding in analysis.findings if finding.auto_fixable]
                if fixable:
                    result.fix_attempted = True
                    try:
                        result.fix_verified, result.repair_attempts = _apply_and_verify(
                            runtime, workspace, fixable
                        )
                    except Exception as exc:
                        result.fix_verified = False
                        result.fix_error = _safe_error(exc)
        except Exception as exc:
            result.error = _safe_error(exc)
        return result


def write_benchmark_report(
    report: BenchmarkReport,
    output_dir: Path | None = None,
) -> tuple[Path, Path]:
    """同时写入 JSON 明细和 Markdown 摘要，方便程序读取与人工查看。"""

    directory = (output_dir or settings.benchmarks_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "latest.json"
    markdown_path = directory / "latest.md"
    json_path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    markdown_path.write_text(_benchmark_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def _stratified_samples(samples: list[BenchmarkSample], limit: int) -> list[BenchmarkSample]:
    """先为每类 CWE 取一条，再按稳定顺序补满剩余名额。"""

    selected: list[BenchmarkSample] = []
    selected_ids: set[str] = set()
    seen_cwes: set[str] = set()
    for sample in samples:
        if sample.cwe in seen_cwes:
            continue
        selected.append(sample)
        selected_ids.add(sample.sample_id)
        seen_cwes.add(sample.cwe)
        if len(selected) >= limit:
            return selected
    for sample in samples:
        if sample.sample_id not in selected_ids:
            selected.append(sample)
            if len(selected) >= limit:
                break
    return selected


def _sample_workspace(root: Path, code: str) -> GitWorkspace:
    """把一条代码样本初始化为干净临时 Git 仓库。"""

    root.mkdir(parents=True, exist_ok=True)
    source = code if code.endswith("\n") else code + "\n"
    (root / "sample.py").write_text(source, encoding="utf-8")
    commands = [
        ["git", "init", "-q"],
        ["git", "config", "user.email", "benchmark@repoguard.local"],
        ["git", "config", "user.name", "RepoGuard Benchmark"],
        ["git", "add", "sample.py"],
        ["git", "commit", "-q", "-m", "benchmark sample"],
    ]
    for command in commands:
        subprocess.run(  # noqa: S603, S607 - fixed benchmark fixture commands
            command,
            cwd=root,
            capture_output=True,
            check=True,
            timeout=30,
            shell=False,
        )
    return GitWorkspace(root)


def _is_security_finding(finding: ReviewFinding) -> bool:
    """统计确定性安全规则和有代码证据的 Agent 语义安全候选。"""

    ruff_code = str(finding.metadata.get("ruff_code") or "")
    agent_security = (
        finding.source == "agent_semantic"
        and finding.confidence >= 0.6
        and finding.severity.value in {"critical", "high", "medium"}
    )
    return ruff_code.startswith("S") or finding.rule_id in SECURITY_RULES or agent_security


def _apply_and_verify(
    runtime: Any,
    workspace: GitWorkspace,
    findings: list[ReviewFinding],
) -> tuple[bool, int]:
    """让被测 Runtime 自己修复，并以真实验证结果作为成功依据。"""

    repair = runtime.repair(
        workspace.root,
        findings,
        run_tests=True,
        run_ruff=True,
        fixer=SafeFixer(),
        verifier=Verifier(),
    )
    return (
        bool(
            repair.changed_files and repair.verification is not None and repair.verification.passed
        ),
        repair.attempts,
    )


def _summarize(runtime: str, cases: list[BenchmarkCaseResult]) -> RuntimeBenchmarkSummary:
    """从逐样本明细计算四项指标，所有比率都以真实尝试数为分母。"""

    selected = [item for item in cases if item.runtime == runtime]
    total = len(selected)
    latencies = [item.latency_ms for item in selected if item.latency_ms is not None]
    fixes = [item for item in selected if item.fix_attempted]
    return RuntimeBenchmarkSummary(
        runtime=runtime,
        sample_count=total,
        completion_rate=_rate(sum(item.completed for item in selected), total),
        security_hit_rate=_rate(sum(item.security_detected for item in selected), total),
        median_latency_ms=round(float(statistics.median(latencies)), 2) if latencies else None,
        verified_fix_rate=(
            _rate(sum(item.fix_verified is True for item in fixes), len(fixes)) if fixes else None
        ),
    )


def _rate(numerator: int, denominator: int) -> float:
    """统一计算测评比例。"""
    return round(numerator / denominator, 4) if denominator else 0.0


def _benchmark_markdown(report: BenchmarkReport) -> str:
    """把 BenchmarkReport 转换成适合展示的 Markdown 测评摘要。"""
    lines = [
        "# RepoGuard Runtime 能力测评",
        "",
        f"- 数据集：`{report.dataset}` {report.dataset_version}",
        f"- 本次样本：{report.sample_count}",
        f"- 生成时间：{report.generated_at}",
        "",
        "| Runtime | 完成率 | 安全命中率 | 中位延迟(ms) | 修复验证通过率 |",
        "|---|---:|---:|---:|---:|",
    ]
    for item in report.summaries:
        lines.append(
            "| "
            f"{item.runtime} | {_percent(item.completion_rate)} | "
            f"{_percent(item.security_hit_rate)} | "
            f"{item.median_latency_ms if item.median_latency_ms is not None else 'N/A'} | "
            f"{_percent(item.verified_fix_rate)} |"
        )
    lines.extend(
        [
            "",
            "## 指标口径",
            "",
            "- 完成率：Runtime 返回结果且没有进入 degraded 兜底的样本比例。",
            "- 安全命中率：样本中至少出现一条 Ruff S 系列、RepoGuard 安全规则或符合置信度与严重度门槛的 Agent 语义 Finding 的比例。",
            "- 中位延迟：仅统计实际返回分析结果的审查耗时，不含下载和建仓时间。",
            "- 修复验证通过率：存在可修复 Finding 的样本中，Runtime 实际修改文件且测试、语法检查与 Ruff 验证全部通过的比例。",
            "",
            "> SecurityEval 原本是代码生成安全数据集，且只提供不安全样本。这里不能据此计算误报率或宣称完整准确率；结果只用于比较当前三套 Runtime 在相同任务上的完成、命中、延迟和安全修复能力。",
            "",
        ]
    )
    return "\n".join(lines)


def _percent(value: float | None) -> str:
    """把0到1之间的比例转换成一位小数的百分比文本。"""
    return "N/A" if value is None else f"{value * 100:.1f}%"


def _safe_error(exc: Exception) -> str:
    """把测评异常转换成长度受限的安全错误文本，并隐藏常见 API Key。"""
    message = f"{type(exc).__name__}: {exc}"
    for name in (
        "ANTHROPIC_API_KEY",
        "LLM_API_KEY",
        "NATIVE_AGENT_API_KEY",
        "LANGGRAPH_AGENT_API_KEY",
    ):
        secret = os.getenv(name, "").strip()
        if secret:
            message = message.replace(secret, "[redacted]")
    return message[-1000:]
