"""RepoGuard 命令行入口。"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from pathlib import Path

from .benchmark import RuntimeBenchmark, write_benchmark_report
from .coding import CodingService
from .coordinator import ReviewCoordinator
from .demo import create_demo_repository
from .models import (
    ApprovalRequest,
    CodingFollowupRequest,
    CodingSession,
    CodingTaskRequest,
    ReviewRequest,
    ReviewScope,
    ReviewWorkflowMode,
)
from .pipeline import ReviewService
from .runtimes import runtime_capabilities


def main(argv: list[str] | None = None) -> int:
    """解析命令并统一把未处理异常转换为非零退出码。"""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args) or 0)
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _build_parser() -> argparse.ArgumentParser:
    """声明所有子命令和参数，不在解析阶段执行业务逻辑。"""

    parser = argparse.ArgumentParser(
        prog="repoguard",
        description="Repository review, approval-gated repair, and persistent coding agent",
    )
    subparsers = parser.add_subparsers(required=True)

    review = subparsers.add_parser("review", help="Run a read-only repository review")
    review.add_argument("repository")
    review.add_argument("--scope", choices=["all", "changed"], default="all")
    review.add_argument("--base-ref")
    review.add_argument("--runtime", default="native")
    review.add_argument("--no-ruff", action="store_true")

    review.add_argument("--fix-all", action="store_true")
    review.add_argument("--json", action="store_true")
    review.set_defaults(handler=_review)

    approve = subparsers.add_parser("approve", help="Apply selected supported fixes")
    approve.add_argument("run_id")
    approve.add_argument("finding_ids", nargs="+")
    approve.add_argument("--no-tests", action="store_true")
    approve.add_argument("--no-ruff", action="store_true")
    approve.set_defaults(handler=_approve)

    undo = subparsers.add_parser("undo", help="Undo one applied RepoGuard fix")
    undo.add_argument("run_id")
    undo.set_defaults(handler=_undo)

    show = subparsers.add_parser("show", help="Show a saved review")
    show.add_argument("run_id")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=_show)

    demo = subparsers.add_parser("demo", help="Build and run the included vulnerable repository")
    demo.add_argument("--runtime", default="native")
    demo.set_defaults(handler=_demo)

    doctor = subparsers.add_parser("doctor", help="Check local runtime capabilities")
    doctor.set_defaults(handler=_doctor)

    benchmark = subparsers.add_parser(
        "benchmark",
        help="Evaluate Runtime completion, security hits, latency, and safe fixes",
    )
    benchmark.add_argument(
        "--runtimes",
        nargs="+",
        default=["native", "langgraph", "claude_sdk"],
    )
    benchmark.add_argument("--max-samples", type=int, default=20)
    benchmark.add_argument("--dataset", type=Path)
    benchmark.add_argument("--output-dir", type=Path)
    benchmark.add_argument("--refresh-dataset", action="store_true")
    benchmark.add_argument("--json", action="store_true")
    benchmark.set_defaults(handler=_benchmark)

    code = subparsers.add_parser("code", help="Start a persistent coding Agent session")
    code.add_argument("repository")
    code.add_argument("instruction")
    code.add_argument("--no-tests", action="store_true")
    code.add_argument("--ruff", action="store_true")
    code.add_argument("--no-web", action="store_true")
    code.add_argument("--json", action="store_true")
    code.set_defaults(handler=_code)

    code_continue = subparsers.add_parser("code-continue", help="Continue one coding Agent session")
    code_continue.add_argument("session_id")
    code_continue.add_argument("message")
    code_continue.add_argument("--json", action="store_true")
    code_continue.set_defaults(handler=_code_continue)

    code_show = subparsers.add_parser("code-show", help="Show one coding Agent session")
    code_show.add_argument("session_id")
    code_show.add_argument("--json", action="store_true")
    code_show.set_defaults(handler=_code_show)

    code_apply = subparsers.add_parser(
        "code-apply", help="Apply a verified coding patch to the repository"
    )
    code_apply.add_argument("session_id")
    code_apply.add_argument("--json", action="store_true")
    code_apply.set_defaults(handler=_code_apply)

    code_undo = subparsers.add_parser("code-undo", help="Undo one applied coding Agent patch")
    code_undo.add_argument("session_id")
    code_undo.add_argument("--json", action="store_true")
    code_undo.set_defaults(handler=_code_undo)
    return parser


def _review(args: argparse.Namespace) -> int:
    """运行只读审查或显式一键修复，可输出人类摘要或完整 JSON。"""

    run = ReviewCoordinator().start(
        ReviewRequest(
            repository=args.repository,
            scope=ReviewScope(args.scope),
            base_ref=args.base_ref,
            runtime=args.runtime,
            include_ruff=not args.no_ruff,
            workflow_mode=(
                ReviewWorkflowMode.review_and_fix_all
                if args.fix_all
                else ReviewWorkflowMode.review_only
            ),
        )
    )
    if args.json:
        print(json.dumps(run.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        _print_summary(run)
    return 0


def _approve(args: argparse.Namespace) -> int:
    """显式批准指定 Finding，并用退出码反映是否成功写回。"""

    run = ReviewCoordinator().repair_selected(
        args.run_id,
        ApprovalRequest(
            finding_ids=args.finding_ids,
            run_tests=not args.no_tests,
            run_ruff=not args.no_ruff,
        ),
    )
    _print_summary(run)
    if run.patch:
        print(f"Worktree: {run.patch.worktree_path}")
        print(
            "Verification:",
            "PASS" if run.patch.verification and run.patch.verification.passed else "FAIL",
        )
        print("Applied to repository:", "YES" if run.patch.applied_to_repository else "NO")
    return 0 if run.patch and run.patch.applied_to_repository else 2


def _undo(args: argparse.Namespace) -> int:
    """撤销一条已经写回原仓库、且目标文件没有被继续修改的 RepoGuard 补丁。"""

    run = ReviewService().undo_fix(args.run_id)
    _print_summary(run)
    print("Applied patch reverted from the original repository.")
    return 0


def _show(args: argparse.Namespace) -> int:
    """读取已经持久化的历史 Run。"""

    run = ReviewService().get(args.run_id)
    if args.json:
        print(json.dumps(run.model_dump(mode="json"), ensure_ascii=False, indent=2))
    else:
        _print_summary(run)
    return 0


def _demo(args: argparse.Namespace) -> int:
    """端到端演示专用：重建缺陷仓库并只自动批准白名单修复。"""

    repository = create_demo_repository()
    print(f"Demo repository: {repository}")
    service = ReviewService()
    run = service.review(
        ReviewRequest(repository=str(repository), runtime=args.runtime, include_ruff=True)
    )
    _print_summary(run)
    fixable = [finding.finding_id for finding in run.findings if finding.auto_fixable]
    if not fixable:
        print("No deterministic fix is available in this run.")
        return 2
    print(f"Auto-approving demo-only fix IDs: {', '.join(fixable)}")
    fixed = service.approve_and_fix(
        run.run_id,
        ApprovalRequest(finding_ids=fixable, run_tests=True, run_ruff=True),
    )
    _print_summary(fixed)
    if fixed.patch:
        print("\nGenerated diff:\n")
        print(fixed.patch.diff)
        print(
            "Verification:",
            "PASS" if fixed.patch.verification and fixed.patch.verification.passed else "FAIL",
        )
    return 0 if fixed.patch and fixed.patch.applied_to_repository else 2


def _code(args: argparse.Namespace) -> int:
    """创建持续编程会话，并输出本轮修改、验证和 Agent 回复。"""

    session = CodingService().create(
        CodingTaskRequest(
            repository=args.repository,
            instruction=args.instruction,
            run_tests=not args.no_tests,
            run_ruff=args.ruff,
            allow_web_search=not args.no_web,
        )
    )
    _print_coding_session(session, as_json=args.json)
    return 0 if session.status.value == "ready" else 2


def _code_continue(args: argparse.Namespace) -> int:
    """把补充要求写入原会话，让 Agent 在同一 Worktree 上继续返工。"""

    session = CodingService().follow_up(
        args.session_id,
        CodingFollowupRequest(message=args.message),
    )
    _print_coding_session(session, as_json=args.json)
    return 0 if session.status.value == "ready" else 2


def _code_show(args: argparse.Namespace) -> int:
    """读取一个已保存的编程会话，不调用模型也不修改代码。"""

    session = CodingService().get(args.session_id)
    _print_coding_session(session, as_json=args.json)
    return 0


def _code_apply(args: argparse.Namespace) -> int:
    """对就绪补丁做最终验证，再把累计 Diff 写回原仓库。"""

    session = CodingService().apply(args.session_id)
    _print_coding_session(session, as_json=args.json)
    return 0 if session.applied_to_repository else 2


def _code_undo(args: argparse.Namespace) -> int:
    """在原文件未被继续修改时撤销该编程会话写回的补丁。"""

    session = CodingService().undo(args.session_id)
    _print_coding_session(session, as_json=args.json)
    return 0 if session.reverted else 2


def _doctor(_: argparse.Namespace) -> int:
    """检查本机依赖和 Runtime 配置，不发起真实模型调用。"""

    print(f"Python: {sys.version.split()[0]} ({sys.executable})")
    print(f"Git: {'available' if shutil.which('git') else 'missing'}")
    for package in ("fastapi", "pydantic", "pytest", "ruff", "openai"):
        print(
            f"{package}: "
            f"{'available' if importlib.util.find_spec(package) is not None else 'missing'}"
        )
    for runtime in runtime_capabilities():
        print(
            f"runtime/{runtime['name']}: {'available' if runtime['available'] else 'not installed'}"
        )
    claude = next(runtime for runtime in runtime_capabilities() if runtime["name"] == "claude_sdk")
    print(
        "Claude SDK connection: "
        f"{claude['connection_mode']} "
        f"({'configured' if claude['configured'] else 'not configured'})"
    )

    coding = CodingService().capability()
    print(f"Coding Agent: {'configured' if coding['model_configured'] else 'not configured'}")
    web = coding["web_search"]
    print(
        f"Coding web search: {'available' if web['available'] else 'disabled'} ({web['provider']})"
    )
    return 0


def _benchmark(args: argparse.Namespace) -> int:
    """运行公开样本能力测评，并同时保存 JSON 明细和 Markdown 摘要。"""

    report = RuntimeBenchmark().run(
        args.runtimes,
        max_samples=args.max_samples,
        dataset_path=args.dataset,
        refresh=args.refresh_dataset,
    )
    json_path, markdown_path = write_benchmark_report(report, args.output_dir)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for item in report.summaries:
            fix_rate = (
                "N/A" if item.verified_fix_rate is None else f"{item.verified_fix_rate * 100:.1f}%"
            )
            print(
                f"{item.runtime}: completion={item.completion_rate * 100:.1f}% "
                f"security_hit={item.security_hit_rate * 100:.1f}% "
                f"median_ms={item.median_latency_ms} verified_fix={fix_rate}"
            )
        print(f"JSON: {json_path}")
        print(f"Markdown: {markdown_path}")
    return 0


def _print_summary(run) -> None:
    """打印适合终端阅读的精简 Run 摘要。"""

    print(f"Run: {run.run_id}")
    print(f"Status: {run.status.value}")
    print(f"Runtime: {run.runtime_used}")
    print(f"Commit: {run.commit_sha}")
    print(f"Findings: {len(run.findings)}")
    for finding in run.findings:
        fix = " [approval-gated fix]" if finding.auto_fixable else ""
        print(
            f"  - {finding.finding_id} {finding.severity.value.upper()} "
            f"{finding.rule_id} {finding.file_path}:{finding.line_start}{fix}"
        )
        print(f"    {finding.title}")
    print(f"Report: {run.report_path}")


def _print_coding_session(session: CodingSession, *, as_json: bool) -> None:
    """把完整编程会话输出为 JSON，或压缩成适合终端查看的摘要。"""

    if as_json:
        print(json.dumps(session.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    print(f"Session: {session.session_id}")
    print(f"Status: {session.status.value}")
    print(f"Worktree: {session.worktree_path}")
    print(f"Changed files: {', '.join(session.changed_files) or 'none'}")
    verification = session.verification
    print("Verification: " + ("PASS" if verification and verification.passed else "FAIL/NOT RUN"))
    if session.messages:
        print(f"Agent: {session.messages[-1].content}")
    if session.error:
        print(f"Error: {session.error}")
    if session.diff:
        print("\nGit Diff:\n")
        print(session.diff)


if __name__ == "__main__":
    """检查当前文件是否作为主程序直接运行
        如果是直接运行：
            调用 main()   main() 解析命令并返回退出码
            使用 SystemExit 把返回值设置为进程退出码
        如果当前文件只是被其他模块 import   不自动执行 main()"""
    raise SystemExit(main())
