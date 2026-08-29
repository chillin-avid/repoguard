"""公开代码样本 Runtime 能力测评的最小回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

from repoguard.benchmark import RuntimeBenchmark, SecurityEvalLoader, write_benchmark_report


def test_native_benchmark_reports_four_core_metrics(tmp_path: Path) -> None:
    """本地 JSONL 应能完成审查、命中、延迟和修复验证统计。"""

    dataset = tmp_path / "securityeval.jsonl"
    records = [
        {
            "ID": "CWE-095_eval.py",
            "Insecure_code": "def parse(raw):\n    return eval(raw)\n",
        },
        {
            "ID": "CWE-400_subprocess.py",
            "Insecure_code": (
                "import subprocess\n\n"
                "def execute():\n"
                "    return subprocess.run(['git', 'status'])\n"
            ),
        },
    ]
    dataset.write_text(
        "\n".join(json.dumps(item) for item in records),
        encoding="utf-8",
    )

    report = RuntimeBenchmark(loader=SecurityEvalLoader(tmp_path / "cache.jsonl")).run(
        ["native"],
        max_samples=2,
        dataset_path=dataset,
    )
    summary = report.summaries[0]

    assert report.sample_count == 2
    assert summary.runtime == "native"
    # 单元测试关闭真实模型，严格完成率会把确定性兜底记为 degraded。
    assert summary.completion_rate == 0.0
    assert summary.security_hit_rate == 1.0
    assert summary.median_latency_ms is not None
    # Ruff 做差量验证：获批问题必须消失，未获批的旧 S607 不再阻止当前修复。
    assert summary.verified_fix_rate == 1.0

    json_path, markdown_path = write_benchmark_report(report, tmp_path / "output")
    assert json.loads(json_path.read_text(encoding="utf-8"))["sample_count"] == 2
    assert "修复验证通过率" in markdown_path.read_text(encoding="utf-8")
