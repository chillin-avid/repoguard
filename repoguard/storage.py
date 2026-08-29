"""ReviewRun 的轻量 JSON 持久化。"""

from __future__ import annotations

import json
from pathlib import Path

from .config import settings
from .models import ReviewRun, utc_now


class RunStore:
    """保存、读取和列出完整 ReviewRun。"""

    def __init__(self, root: Path | None = None) -> None:
        """默认使用项目 data/runs；测试可注入临时目录。"""

        self.root = (root or settings.runs_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, run: ReviewRun) -> ReviewRun:
        """更新时间戳并通过临时文件原子保存。"""

        run.updated_at = utc_now()
        target = self.root / f"{run.run_id}.json"
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(run.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(target)
        return run

    def load(self, run_id: str) -> ReviewRun:
        """校验十六进制 run_id 后读取，避免利用路径字符访问任意文件。"""

        if not run_id or any(character not in "0123456789abcdef" for character in run_id):
            raise KeyError(run_id)
        target = self.root / f"{run_id}.json"
        if not target.is_file():
            raise KeyError(run_id)
        return ReviewRun.model_validate_json(target.read_text(encoding="utf-8"))

    def list(self) -> list[ReviewRun]:
        """忽略损坏记录，按创建时间倒序返回历史任务。"""

        runs: list[ReviewRun] = []
        for path in self.root.glob("*.json"):
            try:
                runs.append(ReviewRun.model_validate_json(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(runs, key=lambda item: item.created_at, reverse=True)
