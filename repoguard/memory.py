"""提交绑定的项目记忆。"""

from __future__ import annotations

import json
from pathlib import Path

from .config import settings
from .models import ReviewRun, utc_now


class ProjectMemory:
    """保存最近 50 次提交绑定审查，绝不静默复用过期代码证据。"""

    def __init__(self, root: Path | None = None) -> None:
        """默认使用 data/memory；测试可注入隔离目录。"""

        self.root = (root or settings.memory_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def remember(self, run: ReviewRun) -> None:
        """更新当前 Run 的摘要，并通过临时文件原子替换。"""

        target = self.root / f"{run.repository_id}.json"
        payload = self._load_payload(target)
        history = payload.setdefault("review_history", [])
        record = {
            "run_id": run.run_id,
            "commit_sha": run.commit_sha,
            "branch": run.branch,
            "finding_rules": [finding.rule_id for finding in run.findings],
            "finding_files": sorted({finding.file_path for finding in run.findings}),
            "file_hashes": {finding.file_path: finding.file_sha256 for finding in run.findings},
            "findings": [
                {"rule_id": finding.rule_id, "file_path": finding.file_path}
                for finding in run.findings
            ],
            "status": run.status.value,
            "created_at": run.created_at.isoformat(),
        }
        history = [item for item in history if item.get("run_id") != run.run_id]

        history.append(record)
        # 有界历史防止 JSON 随项目使用无限增长。
        payload.update(
            {
                "repository_id": run.repository_id,
                "repository_root": run.repository_root,
                "last_seen_commit": run.commit_sha,
                "updated_at": utc_now().isoformat(),
                "review_history": history[-50:],
            }
        )
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)

    def history_for_commit(self, repository_id: str, commit_sha: str) -> list[dict]:
        """只返回完全相同 commit 的历史，调用方不能把旧提交当当前证据。"""

        payload = self._load_payload(self.root / f"{repository_id}.json")
        return [
            item
            for item in payload.get("review_history", [])
            if item.get("commit_sha") == commit_sha
        ]

    def context_for_review(
        self,
        repository_id: str,
        commit_sha: str,
        *,
        limit: int = 5,
    ) -> dict[str, list[dict]]:
        """召回同提交短期记忆和最近跨提交长期记忆，供下一次审查使用。"""

        payload = self._load_payload(self.root / f"{repository_id}.json")
        history = [item for item in payload.get("review_history", []) if isinstance(item, dict)]
        recent = history[-max(1, min(limit, 20)) :]
        return {
            "same_commit_runs": [item for item in recent if item.get("commit_sha") == commit_sha],
            "recent_runs": recent,
        }

    @staticmethod
    def _load_payload(path: Path) -> dict:
        """容错读取记忆文件；损坏记忆不应阻断主审查。"""

        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
