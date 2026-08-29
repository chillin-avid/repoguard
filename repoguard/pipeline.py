"""RepoGuard 的应用服务层：把各组件串成完整业务闭环。"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from .config import settings
from .fixer import SafeFixer
from .memory import ProjectMemory
from .models import (
    ApprovalRequest,
    PatchResult,
    ReviewRequest,
    ReviewRun,
    RunStatus,
    RuntimeEvent,
)
from .report import write_report
from .runtimes import build_runtime
from .skills import SkillCatalog
from .storage import RunStore
from .verification import Verifier
from .workspace import GitWorkspace


class ReviewService:
    """对 API、CLI 和 Demo 提供统一的审查与修复用例。"""

    def __init__(
        self,
        *,
        store: RunStore | None = None,
        memory: ProjectMemory | None = None,
    ) -> None:
        """组装服务依赖；测试可以传入临时 Store 和 Memory，避免污染真实数据。"""

        self.store = store or RunStore()
        self.memory = memory or ProjectMemory()
        self.skills = SkillCatalog()
        self.fixer = SafeFixer()
        self.verifier = Verifier()

    def review(self, request: ReviewRequest) -> ReviewRun:
        """执行只读审查，并持久化 Finding、事件、报告和项目记忆。"""

        # Workspace 先统一解析仓库根目录并验证 Git；Runtime 只接收验证后的对象。
        workspace = GitWorkspace(request.repository)
        runtime = build_runtime(request.runtime)

        # 先保存 reviewing 状态，即使中途失败也能留下可追踪的 run_id 和错误报告。
        run = ReviewRun(
            request=request,
            repository_root=str(workspace.root),
            repository_id=workspace.repository_id,
            commit_sha=workspace.commit_sha,
            branch=workspace.branch,
            runtime_used=runtime.runtime_name,
        )
        self.store.save(run)
        try:
            runtime.set_memory_context(
                self.memory.context_for_review(run.repository_id, run.commit_sha)
            )
            analysis = runtime.analyze(workspace, request)
            run.findings = analysis.findings
            run.events.extend(analysis.events)

            # Skill 只按实际规则渐进激活，不把所有领域说明一次塞入上下文。
            run.activated_skills = self.skills.activate(run.findings)
            run.status = (
                RunStatus.awaiting_approval
                if any(finding.auto_fixable for finding in run.findings)
                else RunStatus.review_complete
            )
            run.events.append(
                RuntimeEvent(
                    event_type="review.completed",
                    message=f"Review completed with {len(run.findings)} findings",
                )
            )
            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            self.memory.remember(run)
            return run
        except Exception as exc:
            # 失败也写入事件和报告，避免只在终端看到一次性堆栈。
            run.status = RunStatus.failed
            run.error = str(exc)
            run.events.append(RuntimeEvent(event_type="review.failed", message=str(exc)))
            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            raise

    def approve_and_fix(
        self,
        run_id: str,
        approval: ApprovalRequest,
    ) -> ReviewRun:
        """校验一次人工审批，在 Worktree 修复验证后把安全 Diff 写回原仓库。"""

        run = self.store.load(run_id)

        # 第一层门禁：任务状态、审批列表、Finding ID 和可修复路径必须全部合法。
        if run.status != RunStatus.awaiting_approval:
            raise RuntimeError(f"Run {run_id} is not awaiting approval")
        if not approval.finding_ids:
            raise ValueError("Select at least one finding_id; blank approval is never implicit.")
        by_id = {finding.finding_id: finding for finding in run.findings}
        unknown = sorted(set(approval.finding_ids) - set(by_id))
        if unknown:
            raise KeyError(f"Unknown finding IDs: {', '.join(unknown)}")
        selected = [by_id[finding_id] for finding_id in approval.finding_ids]
        not_fixable = [finding.finding_id for finding in selected if not finding.auto_fixable]
        if not_fixable:
            raise ValueError(
                "These findings have no approved deterministic or Agent repair path: "
                + ", ".join(not_fixable)
            )

        run.status = RunStatus.fixing
        run.events.append(
            RuntimeEvent(
                event_type="approval.received",
                message=f"Approved {len(selected)} findings",
                data={"finding_ids": approval.finding_ids},
            )
        )
        self.store.save(run)

        # 第二层门禁：重新检查 commit 和工作区清洁度后，才允许创建隔离 Worktree。
        workspace = GitWorkspace(run.repository_root)
        worktree_path = settings.worktrees_dir / run.run_id

        try:
            workspace.create_isolated_worktree(worktree_path, run.commit_sha)
            # 先证明仓库在修改前的测试或语法检查可以通过。若基线已经失败，
            # 此时无法可靠判断修复后的失败是谁引入的，因此停止自动修改并保留证据。
            baseline_verification = None
            if approval.run_tests:
                baseline_verification = self.verifier.verify(
                    worktree_path,
                    run_tests=True,
                    run_ruff=False,
                )
                if not baseline_verification.passed:
                    run.patch = PatchResult(
                        approved_finding_ids=approval.finding_ids,
                        worktree_path=str(worktree_path),
                        baseline_verification=baseline_verification,
                        runtime_used=run.runtime_used,
                    )
                    run.status = RunStatus.verification_failed
                    run.events.append(
                        RuntimeEvent(
                            event_type="verification.baseline_failed",
                            message=(
                                "Repository tests or syntax checks already failed before repair"
                            ),
                            data={
                                "checks": [
                                    check.model_dump() for check in baseline_verification.checks
                                ]
                            },
                        )
                    )
                    run.report_path = str(write_report(run, self.store.root))
                    self.store.save(run)
                    self.memory.remember(run)
                    return run
            runtime = build_runtime(run.runtime_used)
            runtime.set_memory_context(
                self.memory.context_for_review(run.repository_id, run.commit_sha)
            )
            repair = runtime.repair(
                worktree_path,
                selected,
                run_tests=approval.run_tests,
                run_ruff=approval.run_ruff,
                fixer=self.fixer,
                verifier=self.verifier,
            )
            changed_files = repair.changed_files
            verification = repair.verification
            if verification is None:
                raise RuntimeError("Runtime repair returned no verification evidence")
            run.events.extend(repair.events)

            # 修复成功不等于任务成功；只有验证通过并成功写回原仓库才标记 fixed。

            diff = _git_diff(worktree_path)
            run.patch = PatchResult(
                approved_finding_ids=approval.finding_ids,
                changed_files=changed_files,
                worktree_path=str(worktree_path),
                diff=diff,
                baseline_verification=baseline_verification,
                verification=verification,
                runtime_used=runtime.runtime_name,
                agent_attempts=repair.attempts,
            )

            run.events.append(
                RuntimeEvent(
                    event_type="verification.completed",
                    message="Verification passed" if verification.passed else "Verification failed",
                    data={"checks": [check.model_dump() for check in verification.checks]},
                )
            )

            if not verification.passed:
                # 验证失败时只保留 Worktree、Diff 和错误证据，原仓库保持不变。
                run.status = RunStatus.verification_failed
            else:
                try:
                    original_hashes, applied_hashes = _apply_verified_patch(
                        Path(run.repository_root),
                        worktree_path,
                        changed_files,
                        diff,
                        expected_commit=run.commit_sha,
                    )
                    run.patch.original_file_sha256 = original_hashes
                    run.patch.applied_file_sha256 = applied_hashes
                    run.patch.applied_to_repository = True
                    run.status = RunStatus.fixed
                    run.events.append(
                        RuntimeEvent(
                            event_type="patch.applied",
                            message="Verified patch applied to the original repository",
                            data={"changed_files": changed_files},
                        )
                    )
                except Exception as exc:
                    # 写回失败和补丁验证失败分开记录；已验证 Diff 仍可供用户人工检查。
                    run.patch.apply_error = str(exc)[:2000]
                    run.status = RunStatus.apply_failed
                    run.error = run.patch.apply_error
                    run.events.append(
                        RuntimeEvent(
                            event_type="patch.apply.failed",
                            message="Verified patch could not be applied to the original repository",
                            data={"error": run.patch.apply_error},
                        )
                    )

            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            self.memory.remember(run)
            return run

        except Exception as exc:
            # 写回动作有自己的 apply_failed 分支；到达这里的异常发生在修复或验证主流程中。
            run.status = RunStatus.failed
            run.error = str(exc)
            run.events.append(RuntimeEvent(event_type="fix.failed", message=str(exc)))
            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            raise

    def undo_fix(self, run_id: str) -> ReviewRun:
        """安全撤销已经写回原仓库、但尚未提交的本次修复。"""

        run = self.store.load(run_id)
        if run.status != RunStatus.fixed:
            raise RuntimeError(f"Run {run_id} does not have an applied fix to undo")
        if run.patch is None or not run.patch.applied_to_repository:
            raise RuntimeError("Run does not contain a patch applied to the original repository")
        if run.patch.reverted:
            raise RuntimeError("This repair has already been reverted")

        workspace = GitWorkspace(run.repository_root)
        if workspace.commit_sha != run.commit_sha:
            raise RuntimeError(
                "Repository HEAD changed after the fix; use Git to revert the committed change."
            )
        current_hashes = _file_hashes(workspace.root, run.patch.changed_files)
        if current_hashes != run.patch.applied_file_sha256:
            raise RuntimeError(
                "A repaired file changed after RepoGuard applied the patch; automatic undo was refused."
            )

        try:
            _git_apply(workspace.root, run.patch.diff, reverse=True, check=True)
            _git_apply(workspace.root, run.patch.diff, reverse=True)
            restored_hashes = _file_hashes(workspace.root, run.patch.changed_files)
            if restored_hashes != run.patch.original_file_sha256:
                # 撤销结果异常时重新应用原补丁，先恢复到撤销前的已修复状态。
                _git_apply(workspace.root, run.patch.diff, check=True)
                _git_apply(workspace.root, run.patch.diff)
                recovered_hashes = _file_hashes(workspace.root, run.patch.changed_files)
                if recovered_hashes != run.patch.applied_file_sha256:
                    raise RuntimeError(
                        "Undo verification failed and the applied state could not be restored"
                    )
                raise RuntimeError(
                    "Reverted files did not match their pre-fix hashes; the applied state was restored"
                )
        except Exception as exc:
            run.events.append(
                RuntimeEvent(
                    event_type="patch.revert.failed",
                    message="Applied patch could not be safely reverted",
                    data={"error": str(exc)[:2000]},
                )
            )
            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            raise

        run.patch.applied_to_repository = False
        run.patch.reverted = True
        run.status = RunStatus.reverted
        run.error = None
        run.events.append(
            RuntimeEvent(
                event_type="patch.reverted",
                message="Applied patch was safely removed from the original repository",
                data={"changed_files": run.patch.changed_files},
            )
        )
        run.report_path = str(write_report(run, self.store.root))
        self.store.save(run)
        self.memory.remember(run)
        return run

    def get(self, run_id: str) -> ReviewRun:
        """读取单个历史任务。"""

        return self.store.load(run_id)

    def list(self) -> list[ReviewRun]:
        """按更新时间列出历史任务。"""

        return self.store.list()


def _apply_verified_patch(
    repository: Path,
    worktree: Path,
    changed_files: list[str],
    diff: str,
    *,
    expected_commit: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """把 Worktree 中已经验证通过的 Diff 安全写回原仓库。"""

    if not diff.strip() or not changed_files:
        raise RuntimeError("Verified repair produced no patch to apply")
    workspace = GitWorkspace(repository)
    if workspace.commit_sha != expected_commit:
        raise RuntimeError(
            "Repository HEAD changed while the repair was running; verified patch was not applied."
        )
    if not workspace.is_clean:
        raise RuntimeError(
            "Repository gained uncommitted changes while the repair was running; verified patch was not applied."
        )

    original_hashes = _file_hashes(workspace.root, changed_files, allow_missing=True)
    expected_hashes = _file_hashes(worktree, changed_files)
    _git_apply(workspace.root, diff, check=True)
    _git_apply(workspace.root, diff)
    try:
        applied_hashes = _file_hashes(workspace.root, changed_files)
        if applied_hashes != expected_hashes:
            raise RuntimeError(
                "Files written to the original repository differ from the verified Worktree"
            )
    except Exception as apply_exc:
        try:
            _git_apply(workspace.root, diff, reverse=True, check=True)
            _git_apply(workspace.root, diff, reverse=True)
            restored_hashes = _file_hashes(
                workspace.root,
                changed_files,
                allow_missing=True,
            )
            if restored_hashes != original_hashes:
                raise RuntimeError("Automatic rollback did not restore the original file hashes")
        except Exception as rollback_exc:
            raise RuntimeError(
                "Patch write-back verification failed and automatic rollback also failed: "
                + str(rollback_exc)
            ) from apply_exc
        raise
    return original_hashes, applied_hashes


def _file_hashes(
    repository: Path,
    relative_files: list[str],
    *,
    allow_missing: bool = False,
) -> dict[str, str]:
    """计算仓库内获批文本文件的规范化 SHA-256，供写回确认和撤销门禁使用。"""

    workspace = GitWorkspace(repository)
    hashes: dict[str, str] = {}
    for relative in sorted(set(relative_files)):
        normalized = relative.replace("\\", "/")
        path = workspace.safe_path(normalized)
        if allow_missing and not path.exists():
            hashes[normalized] = "__REPOGUARD_MISSING_FILE__"
            continue
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Patch target must remain a regular file: {normalized}")
        content = path.read_bytes()
        normalized_content = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        hashes[normalized] = hashlib.sha256(normalized_content).hexdigest()
    return hashes


def _git_apply(
    repository: Path,
    diff: str,
    *,
    reverse: bool = False,
    check: bool = False,
) -> None:
    """通过标准输入执行固定的 git apply；可选择只预检查或反向撤销。"""

    command = ["git", "-C", str(repository), "apply", "--whitespace=nowarn"]
    if reverse:
        command.append("--reverse")
    if check:
        command.append("--check")
    command.append("-")
    result = subprocess.run(  # noqa: S603
        command,  # noqa: S607 - Git 程序固定，Diff 通过标准输入传递，不经过 Shell
        input=diff,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if result.returncode != 0:
        action = "reverse git apply" if reverse else "git apply"
        detail = result.stderr.strip() or result.stdout.strip() or f"{action} failed"
        raise RuntimeError(detail)


def _git_diff(worktree: Path) -> str:
    """读取隔离 Worktree 的 Git Diff，作为最终可审计交付物。"""

    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(worktree), "diff", "--no-ext-diff", "--"],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git diff failed")
    return result.stdout
