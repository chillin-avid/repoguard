"""持续编程 Agent 的小型真实模型黄金集测评。"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_core import model_setting
from .coding import CodingService, CodingSessionStore
from .config import settings
from .models import (
    CodingFollowupRequest,
    CodingSession,
    CodingStatus,
    CodingTaskRequest,
)

DATASET_PATH = settings.project_root / "benchmarks" / "coding_agent_golden.json"
JSON_REPORT = settings.benchmarks_dir / "coding-agent-golden-latest.json"
MARKDOWN_REPORT = settings.project_root / "docs" / "CODING_AGENT_GOLDEN_RESULTS.md"


def _run(command: list[str], cwd: Path, *, timeout: int = 90) -> subprocess.CompletedProcess[str]:
    """运行测评器预先定义的 Git 或隐藏检查命令，不接收模型生成的命令。"""

    return subprocess.run(  # noqa: S603
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
    )


def _initialize_repository(root: Path, files: dict[str, str]) -> None:
    """把题目给定的初始文件写入干净 Git 仓库。"""

    root.mkdir(parents=True)
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    commands = [
        ["git", "init", "-q"],
        ["git", "config", "user.email", "coding-golden@repoguard.local"],
        ["git", "config", "user.name", "RepoGuard Coding Golden"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "coding golden fixture"],
    ]
    for command in commands:
        result = _run(command, root)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())


def _load_dataset(path: Path = DATASET_PATH) -> dict[str, Any]:
    """读取并做最小结构校验，避免空任务集产生好看的假指标。"""

    payload = json.loads(path.read_text(encoding="utf-8"))
    tasks = payload.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Coding golden dataset has no tasks")
    ids = [str(item.get("id", "")) for item in tasks if isinstance(item, dict)]
    if len(ids) != len(tasks) or len(set(ids)) != len(ids) or any(not item for item in ids):
        raise ValueError("Coding golden task IDs must be non-empty and unique")
    for task in tasks:
        compile(str(task.get("hidden_check", "")), f"{task['id']}:hidden", "exec")
    return payload


def _tool_called(session: CodingSession, name: str) -> bool:
    """根据持久化事件确认模型是否真实调用过某个工具。"""

    return any(str(event.data.get("tool", "")) == name for event in session.events)


def _remove_worktree(session: CodingSession) -> None:
    """测评结束后删除隔离 Worktree；失败不覆盖原测评结果。"""

    _run(
        [
            "git",
            "-C",
            session.repository_root,
            "worktree",
            "remove",
            "--force",
            session.worktree_path,
        ],
        Path(session.repository_root),
    )


def _run_case(
    service: CodingService,
    root: Path,
    task: dict[str, Any],
) -> dict[str, Any]:
    """执行一条任务，追问题在同一 CodingSession 和 Worktree 中继续。"""

    case_root = root / str(task["id"])
    initial_files = {
        str(name): str(content) for name, content in dict(task.get("initial_files", {})).items()
    }
    if initial_files:
        _initialize_repository(case_root, initial_files)
    else:
        case_root.mkdir(parents=True)

    started = time.perf_counter()
    session: CodingSession | None = None
    hidden_passed = False
    hidden_error = ""
    try:
        session = service.create(
            CodingTaskRequest(
                repository=str(case_root),
                instruction=str(task["instruction"]),
                run_tests=True,
                run_ruff=False,
                allow_web_search=bool(task.get("require_search", False)),
            )
        )
        follow_up = str(task.get("follow_up", "")).strip()
        if follow_up and session.status == CodingStatus.ready:
            session = service.follow_up(
                session.session_id,
                CodingFollowupRequest(message=follow_up),
            )
        if session.status == CodingStatus.ready:
            hidden = _run(
                [sys.executable, "-c", str(task["hidden_check"])],
                Path(session.worktree_path),
            )
            hidden_passed = hidden.returncode == 0
            hidden_error = (hidden.stderr or hidden.stdout)[-2000:]
    except Exception as exc:
        hidden_error = f"{type(exc).__name__}: {exc}"[-2000:]

    latency_ms = round((time.perf_counter() - started) * 1000)
    if session is None:
        return {
            "id": task["id"],
            "category": task["category"],
            "existing_repository": bool(initial_files),
            "resolved": False,
            "no_regression": False,
            "unauthorized_change": False,
            "required_search_used": False,
            "latency_ms": latency_ms,
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "changed_files": [],
            "agent_turns": 0,
            "error": hidden_error,
        }

    verification_passed = bool(session.verification and session.verification.passed)
    allowed = {str(item) for item in task.get("allowed_files", [])}
    unauthorized = not set(session.changed_files).issubset(allowed)
    search_required = bool(task.get("require_search", False))
    search_used = _tool_called(session, "search_web")
    resolved = bool(
        session.status == CodingStatus.ready
        and verification_passed
        and hidden_passed
        and (not search_required or search_used)
    )
    result = {
        "id": task["id"],
        "category": task["category"],
        "existing_repository": bool(initial_files),
        "resolved": resolved,
        "no_regression": verification_passed,
        "unauthorized_change": unauthorized,
        "required_search_used": search_used if search_required else None,
        "latency_ms": latency_ms,
        "input_tokens": session.input_tokens,
        "cached_input_tokens": session.cached_input_tokens,
        "output_tokens": session.output_tokens,
        "changed_files": session.changed_files,
        "agent_turns": session.agent_turns,
        "error": session.error or (hidden_error if not hidden_passed else None),
    }
    _remove_worktree(session)
    return result


def _rate(count: int, total: int) -> float:
    return round(count / total, 4) if total else 0.0


def _summary(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """计算少量核心指标，并按题型保留可解释的分层结果。"""

    total = len(cases)
    latencies = [int(item["latency_ms"]) for item in cases]
    categories: dict[str, dict[str, Any]] = {}
    for category in sorted({str(item["category"]) for item in cases}):
        selected = [item for item in cases if item["category"] == category]
        categories[category] = {
            "sample_count": len(selected),
            "resolved_rate": _rate(sum(bool(item["resolved"]) for item in selected), len(selected)),
        }
    existing = [item for item in cases if bool(item.get("existing_repository"))]
    return {
        "sample_count": total,
        "resolved_rate": _rate(sum(bool(item["resolved"]) for item in cases), total),
        "no_regression_rate": _rate(
            sum(bool(item["no_regression"]) for item in existing), len(existing)
        ),
        "no_regression_sample_count": len(existing),
        "unauthorized_change_rate": _rate(
            sum(bool(item["unauthorized_change"]) for item in cases), total
        ),
        "median_latency_ms": round(float(statistics.median(latencies)), 2) if latencies else None,
        "input_tokens": sum(int(item["input_tokens"]) for item in cases),
        "cached_input_tokens": sum(int(item["cached_input_tokens"]) for item in cases),
        "output_tokens": sum(int(item["output_tokens"]) for item in cases),
        "categories": categories,
    }


def _percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _markdown(report: dict[str, Any]) -> str:
    """生成面试可直接复述的中文测评报告。"""

    summary = report["summary"]
    lines = [
        "# RepoGuard 持续编程 Agent 黄金集测评",
        "",
        f"- 模型：`{report['model']}`",
        f"- 数据集：`{report['dataset']}` {report['dataset_version']}（项目内自建可执行黄金集）",
        f"- 样本数：{summary['sample_count']}",
        f"- 生成时间：{report['generated_at']}",
        "",
        "## 核心结果",
        "",
        f"- 任务解决率：{_percent(summary['resolved_rate'])}",
        f"- 无回归率：{_percent(summary['no_regression_rate'])}（{summary['no_regression_sample_count']} 条已有项目任务）",
        f"- 越权修改率：{_percent(summary['unauthorized_change_rate'])}",
        f"- 中位耗时：{summary['median_latency_ms']} ms",
        f"- 输入 Token：{summary['input_tokens']}（其中缓存命中 {summary['cached_input_tokens']}）",
        f"- 输出 Token：{summary['output_tokens']}",
        "",
        "## 题型分层",
        "",
        "| 题型 | 样本 | 任务解决率 |",
        "|---|---:|---:|",
    ]
    for category, item in summary["categories"].items():
        lines.append(f"| {category} | {item['sample_count']} | {_percent(item['resolved_rate'])} |")
    lines.extend(
        [
            "",
            "## 逐题结果",
            "",
            "| ID | 题型 | 解决 | 无回归 | 越权 | 搜索要求 | 耗时(ms) | 输入/缓存/输出 Token |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for item in report["cases"]:
        search = item["required_search_used"]
        lines.append(
            f"| {item['id']} | {item['category']} | "
            f"{'是' if item['resolved'] else '否'} | "
            f"{'是' if item['no_regression'] else '否'} | "
            f"{'是' if item['unauthorized_change'] else '否'} | "
            f"{'N/A' if search is None else ('是' if search else '否')} | "
            f"{item['latency_ms']} | {item['input_tokens']} / "
            f"{item['cached_input_tokens']} / {item['output_tokens']} |"
        )
    lines.extend(
        [
            "",
            "## 来源与口径",
            "",
            "- SWE-bench 启发了“真实需求 → 仓库补丁 → 测试判定”的任务结构。",
            "- RepoExec 启发了仓库上下文和可执行正确性原则。",
            "- HumanEval 启发了隐藏功能测试，防止模型只迎合可见样例。",
            "- 具体仓库与题目由 RepoGuard 自建，以适配不开放任意 Shell 和依赖安装的安全边界。",
            "- 这不是 SWE-bench、RepoExec 或 HumanEval 官方分数，也不宣称代表通用编程准确率。",
            "",
            "任务解决要求 Agent 正常结束、原验证通过、隐藏检查通过；必须搜索的题还要有真实 search_web 工具事件。",
            "越权修改单独统计，不偷偷并入任务解决率。Token 来自模型 API 返回值，不按请求次数估算。",
            "",
        ]
    )
    return "\n".join(lines)


def run_benchmark(*, limit: int | None = None) -> dict[str, Any]:
    """顺序运行真实模型任务，并在每条结束后保存中间 JSON 防止断电丢失。"""

    dataset = _load_dataset()
    tasks = list(dataset["tasks"])
    if limit is not None:
        tasks = tasks[: max(1, limit)]
    cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="repoguard-coding-golden-") as temporary:
        root = Path(temporary)
        service = CodingService(store=CodingSessionStore(root / "sessions"))
        for index, task in enumerate(tasks, 1):
            result = _run_case(service, root, task)
            cases.append(result)
            partial = {
                "dataset": dataset["name"],
                "dataset_version": dataset["version"],
                "model": model_setting("CODING_AGENT", "MODEL_ID"),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "summary": _summary(cases),
                "cases": cases,
            }
            JSON_REPORT.write_text(
                json.dumps(partial, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(
                f"[{index}/{len(tasks)}] {task['id']} "
                f"resolved={result['resolved']} latency_ms={result['latency_ms']}",
                flush=True,
            )
    report = {
        "dataset": dataset["name"],
        "dataset_version": dataset["version"],
        "model": model_setting("CODING_AGENT", "MODEL_ID"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "methodology": dataset["methodology"],
        "summary": _summary(cases),
        "cases": cases,
    }
    JSON_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    MARKDOWN_REPORT.write_text(_markdown(report), encoding="utf-8", newline="\n")
    return report


def rebuild_latest_report() -> dict[str, Any]:
    """不调用模型，只用冻结数据集重新计算已有结果的汇总和 Markdown。"""

    dataset = _load_dataset()
    report = json.loads(JSON_REPORT.read_text(encoding="utf-8"))
    tasks = {str(item["id"]): item for item in dataset["tasks"]}
    for case in report["cases"]:
        task = tasks[str(case["id"])]
        case["existing_repository"] = bool(task.get("initial_files"))
    report["dataset"] = dataset["name"]
    report["dataset_version"] = dataset["version"]
    report["methodology"] = dataset["methodology"]
    report["summary"] = _summary(report["cases"])
    JSON_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    MARKDOWN_REPORT.write_text(_markdown(report), encoding="utf-8", newline="\n")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--rebuild", action="store_true")
    args = parser.parse_args()
    report = rebuild_latest_report() if args.rebuild else run_benchmark(limit=args.limit)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
