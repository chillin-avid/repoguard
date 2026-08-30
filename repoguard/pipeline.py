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
        *,
        repair_instruction: str = "",
        force_agent_patch: bool = False,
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
        selected = [
            by_id[finding_id].model_copy(deep=True)
            for finding_id in approval.finding_ids
        ]
        not_fixable = [finding.finding_id for finding in selected if not finding.auto_fixable]
        if not_fixable:
            raise ValueError(
                "These findings have no approved deterministic or Agent repair path: "
                + ", ".join(not_fixable)
            )

        instruction = repair_instruction.strip()[:4000]
        if instruction:
            for finding in selected:
                finding.metadata["user_repair_instruction"] = instruction
                if force_agent_patch:
                    finding.metadata["fix_strategy"] = "agent"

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
        worktree_path = settings.worktrees_dir / (
            run.run_id
            if not run.patch_history
            else f"{run.run_id}-revision-{len(run.patch_history):03d}"
        )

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

    def revise_fix(
        self,
        run_id: str,
        approval: ApprovalRequest,
        *,
        repair_instruction: str,
    ) -> ReviewRun:
        """验证替代补丁后直接更新已应用修复，并保留上一版补丁快照。"""

        run = self.store.load(run_id)
        if run.status != RunStatus.fixed or run.patch is None:
            raise RuntimeError(f"Run {run_id} does not have an applied fix to revise")
        if not run.patch.applied_to_repository or run.patch.reverted:
            raise RuntimeError("Run does not contain an active applied patch")
        if not approval.finding_ids:
            raise ValueError("Select at least one finding_id to revise")

        by_id = {finding.finding_id: finding for finding in run.findings}
        unknown = sorted(set(approval.finding_ids) - set(by_id))
        if unknown:
            raise KeyError(f"Unknown finding IDs: {', '.join(unknown)}")
        selected = [by_id[item].model_copy(deep=True) for item in approval.finding_ids]
        not_fixable = [item.finding_id for item in selected if not item.auto_fixable]
        if not_fixable:
            raise ValueError(
                "These findings have no approved deterministic or Agent repair path: "
                + ", ".join(not_fixable)
            )
        instruction = repair_instruction.strip()[:4000]
        if not instruction:
            raise ValueError("A revision instruction is required")
        for finding in selected:
            finding.metadata["user_repair_instruction"] = instruction
            finding.metadata["fix_strategy"] = "agent"

        workspace = GitWorkspace(run.repository_root)
        old_patch = run.patch.model_copy(deep=True)
        if workspace.commit_sha != run.commit_sha:
            raise RuntimeError("Repository HEAD changed after the applied fix")
        if _file_hashes(workspace.root, old_patch.changed_files) != old_patch.applied_file_sha256:
            raise RuntimeError("A repaired file changed after the applied fix")

        revision = len(run.patch_history) + 1
        worktree_path = settings.worktrees_dir / f"{run.run_id}-revision-{revision:03d}"
        while worktree_path.exists():
            revision += 1
            worktree_path = settings.worktrees_dir / f"{run.run_id}-revision-{revision:03d}"
        workspace.create_isolated_worktree(
            worktree_path,
            run.commit_sha,
            require_clean=False,
        )
        candidate_files = sorted(
            set(old_patch.changed_files) | {item.file_path for item in selected}
        )
        original_hashes = _file_hashes(
            worktree_path,
            candidate_files,
            allow_missing=True,
        )
        _git_apply(worktree_path, old_patch.diff, check=True)
        _git_apply(worktree_path, old_patch.diff)

        baseline = None
        if approval.run_tests:
            baseline = self.verifier.verify(worktree_path, run_tests=True, run_ruff=False)
            if not baseline.passed:
                raise RuntimeError("The currently applied repair does not pass its baseline checks")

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
        if repair.verification is None or not repair.verification.passed:
            raise RuntimeError("The revised repair did not pass verification; the current fix was kept")

        changed_files = sorted(set(old_patch.changed_files) | set(repair.changed_files))
        for relative in changed_files:
            original_hashes.setdefault(relative, "__REPOGUARD_MISSING_FILE__")
        new_diff = _git_diff(worktree_path)
        applied_hashes = _replace_applied_patch(
            workspace.root,
            old_patch,
            worktree_path,
            changed_files,
            new_diff,
            expected_commit=run.commit_sha,
            original_hashes=original_hashes,
        )
        run.patch_history.append(old_patch)
        run.patch = PatchResult(
            approved_finding_ids=list(
                dict.fromkeys([*old_patch.approved_finding_ids, *approval.finding_ids])
            ),
            changed_files=changed_files,
            worktree_path=str(worktree_path),
            diff=new_diff,
            baseline_verification=baseline,
            verification=repair.verification,
            runtime_used=runtime.runtime_name,
            agent_attempts=repair.attempts,
            applied_to_repository=True,
            original_file_sha256=original_hashes,
            applied_file_sha256=applied_hashes,
        )
        run.events.extend(repair.events)
        run.events.append(
            RuntimeEvent(
                event_type="patch.revised",
                message="Verified revision replaced the previously applied patch",
                data={"revision": revision, "finding_ids": approval.finding_ids},
            )
        )
        run.status = RunStatus.fixed
        run.error = None
        run.report_path = str(write_report(run, self.store.root))
        self.store.save(run)
        self.memory.remember(run)
        return run

    def undo_fix(self, run_id: str) -> ReviewRun:
        """按历史补丁逐级撤销已写回、但尚未提交的修复。"""

        run = self.store.load(run_id)
        if run.status != RunStatus.fixed:
            raise RuntimeError(f"Run {run_id} does not have an applied fix to undo")
        if run.patch is None or not run.patch.applied_to_repository:
            raise RuntimeError("Run does not contain a patch applied to the original repository")
        if run.patch.reverted:
            raise RuntimeError("This repair has already been reverted")

        workspace = GitWorkspace(run.repository_root)
        current_patch = run.patch.model_copy(deep=True)
        previous_patch = (
            run.patch_history[-1].model_copy(deep=True)
            if run.patch_history
            else None
        )
        if workspace.commit_sha != run.commit_sha:
            raise RuntimeError(
                "Repository HEAD changed after the fix; use Git to revert the committed change."
            )
        current_hashes = _file_hashes(workspace.root, current_patch.changed_files)
        if current_hashes != current_patch.applied_file_sha256:
            raise RuntimeError(
                "A repaired file changed after RepoGuard applied the patch; automatic undo was refused."
            )

        try:
            _git_apply(workspace.root, current_patch.diff, reverse=True, check=True)
            _git_apply(workspace.root, current_patch.diff, reverse=True)
            baseline_hashes = _file_hashes(
                workspace.root,
                current_patch.changed_files,
                allow_missing=True,
            )
            if baseline_hashes != current_patch.original_file_sha256:
                raise RuntimeError("Removing the current patch did not restore its baseline")
            if previous_patch is not None:
                _git_apply(workspace.root, previous_patch.diff, check=True)
                _git_apply(workspace.root, previous_patch.diff)
                previous_hashes = _file_hashes(
                    workspace.root,
                    previous_patch.changed_files,
                )
                if previous_hashes != previous_patch.applied_file_sha256:
                    raise RuntimeError("Restored revision does not match its saved file hashes")
        except Exception as undo_exc:
            failure: Exception = undo_exc
            try:
                if previous_patch is not None:
                    try:
                        _git_apply(
                            workspace.root,
                            previous_patch.diff,
                            reverse=True,
                            check=True,
                        )
                    except Exception:
                        previous_was_applied = False
                    else:
                        previous_was_applied = True
                    if previous_was_applied:
                        _git_apply(workspace.root, previous_patch.diff, reverse=True)
                _git_apply(workspace.root, current_patch.diff, check=True)
                _git_apply(workspace.root, current_patch.diff)
                recovered_hashes = _file_hashes(
                    workspace.root,
                    current_patch.changed_files,
                )
                if recovered_hashes != current_patch.applied_file_sha256:
                    raise RuntimeError("The pre-undo repair could not be restored")
            except Exception as rollback_exc:
                failure = RuntimeError(
                    "Undo failed and the pre-undo repair could not be restored: "
                    + str(rollback_exc)
                )
            run.events.append(
                RuntimeEvent(
                    event_type="patch.revert.failed",
                    message="Applied patch could not be safely reverted",
                    data={"error": str(failure)[:2000]},
                )
            )
            run.report_path = str(write_report(run, self.store.root))
            self.store.save(run)
            if failure is undo_exc:
                raise
            raise failure from undo_exc

        if previous_patch is not None:
            run.patch_history.pop()
            previous_patch.applied_to_repository = True
            previous_patch.reverted = False
            run.patch = previous_patch
            run.status = RunStatus.fixed
            event_type = "patch.revision.reverted"
            message = "The latest repair revision was reverted to its previous version"
            event_data = {
                "changed_files": previous_patch.changed_files,
                "remaining_revision_steps": len(run.patch_history),
            }
        else:
            current_patch.applied_to_repository = False
            current_patch.reverted = True
            run.patch = current_patch
            run.status = RunStatus.reverted
            event_type = "patch.reverted"
            message = "The initial applied patch was removed from the original repository"
            event_data = {"changed_files": current_patch.changed_files}
        run.error = None
        run.events.append(
            RuntimeEvent(
                event_type=event_type,
                message=message,
                data=event_data,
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


def _replace_applied_patch(
    repository: Path,
    old_patch: PatchResult,
    worktree: Path,
    changed_files: list[str],
    new_diff: str,
    *,
    expected_commit: str,
    original_hashes: dict[str, str],
) -> dict[str, str]:
    """Replace an applied patch with a verified cumulative revision."""

    if not new_diff.strip() or not changed_files:
        raise RuntimeError("Verified revision produced no patch")
    workspace = GitWorkspace(repository)
    if workspace.commit_sha != expected_commit:
        raise RuntimeError("Repository HEAD changed while the revision was running")
    if _file_hashes(workspace.root, old_patch.changed_files) != old_patch.applied_file_sha256:
        raise RuntimeError("The applied repair changed while the revision was running")

    expected_hashes = _file_hashes(worktree, changed_files)
    _git_apply(workspace.root, old_patch.diff, reverse=True, check=True)
    _git_apply(workspace.root, old_patch.diff, reverse=True)
    try:
        restored = _file_hashes(workspace.root, changed_files, allow_missing=True)
        if restored != original_hashes:
            raise RuntimeError("Removing the previous patch did not restore the review baseline")
        _git_apply(workspace.root, new_diff, check=True)
        _git_apply(workspace.root, new_diff)
        applied = _file_hashes(workspace.root, changed_files)
        if applied != expected_hashes:
            raise RuntimeError("Revised repository files differ from the verified Worktree")
        return applied
    except Exception as replace_exc:
        try:
            current = _file_hashes(workspace.root, changed_files, allow_missing=True)
            if current == expected_hashes:
                _git_apply(workspace.root, new_diff, reverse=True, check=True)
                _git_apply(workspace.root, new_diff, reverse=True)
            _git_apply(workspace.root, old_patch.diff, check=True)
            _git_apply(workspace.root, old_patch.diff)
            if _file_hashes(workspace.root, old_patch.changed_files) != old_patch.applied_file_sha256:
                raise RuntimeError("The previous applied repair could not be restored")
        except Exception as rollback_exc:
            raise RuntimeError(
                "Revision replacement failed and the previous repair could not be restored: "
                + str(rollback_exc)
            ) from replace_exc
        raise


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
