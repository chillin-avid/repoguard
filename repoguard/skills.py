"""按 Finding 渐进激活并安全读取本地 Agent Skills。"""

from __future__ import annotations

from pathlib import Path

from .config import settings
from .models import ReviewFinding

SKILL_RULES = {
    "python-security": {"RG001", "RG002", "RG003", "RG007", "RG008"},
    "python-quality": {"RG004", "RG005", "RG006", "RG009", "RG010"},
}
SKILL_NAMES = ("python-security", "python-quality", "python-testing")


class SkillCatalog:
    """只暴露与当前 Finding 相关且实际存在的 Skill。"""

    def __init__(self, root: Path | None = None) -> None:
        """默认读取项目 skills 目录。"""

        self.root = (root or settings.skills_dir).resolve()

    def activate(self, findings: list[ReviewFinding]) -> list[str]:
        """根据规则交集返回 Skill 名称；同时识别 Ruff 规则族和可修复问题。"""

        rules = {finding.rule_id for finding in findings}
        activated = [
            name
            for name, relevant_rules in SKILL_RULES.items()
            if rules & relevant_rules and (self.root / name / "SKILL.md").is_file()
        ]

        # Ruff Finding 的 rule_id 带 RUFF- 前缀，原始编号也会保存在 metadata 中。
        ruff_codes = {
            str(finding.metadata.get("ruff_code") or finding.rule_id.removeprefix("RUFF-"))
            for finding in findings
            if finding.source == "ruff" or finding.rule_id.startswith("RUFF-")
        }
        if any(code.startswith("S") for code in ruff_codes):
            if "python-security" in self.available() and "python-security" not in activated:
                activated.append("python-security")
        quality_prefixes = ("E", "F", "I", "B", "UP")
        if any(code.startswith(quality_prefixes) for code in ruff_codes):
            if "python-quality" in self.available() and "python-quality" not in activated:
                activated.append("python-quality")

        if any(finding.auto_fixable for finding in findings):
            testing = self.root / "python-testing" / "SKILL.md"
            if testing.is_file():
                activated.append("python-testing")
        return activated

    def available(self) -> list[str]:
        """返回本地真实存在的固定 Skill 名称，供工具 Schema 生成枚举。"""

        return [name for name in SKILL_NAMES if (self.root / name / "SKILL.md").is_file()]

    def load(self, name: str) -> str:
        """安全读取一个 SKILL.md，并拒绝目录穿越。"""

        path = (self.root / name / "SKILL.md").resolve()
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise KeyError(name) from exc
        if not path.is_file():
            raise KeyError(name)
        return path.read_text(encoding="utf-8")
