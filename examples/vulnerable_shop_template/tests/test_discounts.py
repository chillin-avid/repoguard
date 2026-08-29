"""示例仓库的最小业务回归测试，供 Worktree 修复后的 pytest 验证使用。"""

from vulnerable_shop import parse_discount


def test_parse_discount() -> None:
    """确定 eval→ast.literal_eval 修复后仍能解析 Python 字面量。"""

    assert parse_discount("{'rate': 0.2}") == {"rate": 0.2}
