"""把 ReviewRun 渲染为面向用户的中文 Markdown 报告。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from .models import ReviewFinding, ReviewRun

RULE_COPY = {
    "RG000": (
        "Python 语法错误",
        "Python 解析器无法读取该文件，需要先修复语法后再继续审查。",
        "根据代码证据定位语法错误，修复后重新运行审查。",
    ),
    "RG001": (
        "使用 eval 执行不可信代码",
        "eval 会把字符串当作 Python 表达式执行。如果参数来自用户输入，攻击者可能借此执行任意代码。",
        "如果只需要解析 Python 字面量，请改用 ast.literal_eval；"
        "其他输入应使用格式明确、校验严格的解析器。",
    ),
    "RG002": (
        "使用 exec 动态执行代码",
        "exec 会直接执行任意 Python 语句，一旦输入可控就可能造成严重安全问题。",
        "不要动态执行字符串代码，应改为显式的命令映射、白名单或专用解析器。",
    ),
    "RG003": (
        "shell=True 可能造成命令注入",
        "shell=True 会让 Shell 解释特殊字符；如果命令中包含外部输入，"
        "攻击者可能拼接并执行额外命令。",
        "使用参数列表并设置 shell=False，同时分别校验每一个外部参数。",
    ),
    "RG004": (
        "函数使用了可变默认参数",
        "列表、字典等默认对象只会创建一次，多次调用会复用同一个对象并泄漏状态。",
        "把默认值改为 None，并在函数内部为每次调用创建新的容器对象。",
    ),
    "RG005": (
        "裸 except 会掩盖真实故障",
        "不指定异常类型会捕获过多错误，甚至可能吞掉取消和退出信号。",
        "只捕获当前逻辑能够处理的具体异常类型，无法恢复的异常应继续向上抛出。",
    ),
    "RG006": (
        "HTTP 请求未设置超时",
        "远程服务长时间无响应时，Agent 工作线程可能一直被占用。",
        "设置明确的连接和读取超时，并对超时异常进行有限次数的重试或降级。",
    ),
    "RG007": (
        "不安全的 YAML 反序列化",
        "未指定安全 Loader 的 yaml.load 可能构造任意 Python 对象，"
        "处理不可信 YAML 时存在代码执行风险。",
        "对不可信 YAML 使用 yaml.safe_load，并对解析后的字段进行校验。",
    ),
    "RG008": (
        "不安全的临时文件创建方式",
        "mktemp 在生成文件名和真正打开文件之间存在竞争窗口，可能被其他进程利用。",
        "改用 NamedTemporaryFile 或 mkstemp，并保留其返回的文件句柄。",
    ),
    "RG010": (
        "外部子进程未设置超时",
        "外部命令如果卡住，会长期占用审查、验证或研究工作线程。",
        "为 subprocess 调用设置明确的 timeout，并处理 TimeoutExpired。",
    ),
}


def localized_finding_copy(finding: ReviewFinding) -> tuple[str, str, str]:
    """返回稳定中文标题、说明和建议；Ruff 规则按前缀归类。"""

    if finding.rule_id in RULE_COPY:
        return RULE_COPY[finding.rule_id]
    if finding.rule_id.startswith("RUFF-"):
        code = finding.rule_id.removeprefix("RUFF-")
        category = "代码规范"
        if code.startswith("S"):
            category = "安全"
        elif code.startswith("B"):
            category = "潜在错误"
        elif code.startswith("F"):
            category = "名称、导入或正确性"
        elif code.startswith("I"):
            category = "导入顺序"
        elif code.startswith("UP"):
            category = "Python 语法升级"
        return (
            f"Ruff {category}检查未通过",
            f"静态检查工具发现代码不符合规则 {code}，需要结合对应代码确认影响。",
            "根据规则编号检查对应代码；确认不改变业务行为后再应用修改。",
        )
    return finding.title, finding.description, finding.suggestion


def render_markdown(run: ReviewRun) -> str:
    """将完整 Run 组装为 Markdown 字符串。"""

    counts = Counter(finding.severity.value for finding in run.findings)
    lines = [
        "# RepoGuard Python 代码审查报告",
        "",
        f"- 任务编号：`{run.run_id}`",
        f"- 仓库：`{run.repository_root}`",
        f"- 提交：`{run.commit_sha}`",
        f"- 分支：`{run.branch}`",
        f"- 执行引擎：`{run.runtime_used}`",
        f"- 状态：`{run.status.value}`",
        f"- 问题数量：{len(run.findings)} "
        f"（严重 {counts['critical']}，高危 {counts['high']}，"
        f"中危 {counts['medium']}，低危 {counts['low']}）",
        f"- 已激活技能：{', '.join(run.activated_skills) or '无'}",
        "",
        "## 审查结论",
        "",
    ]
    if not run.findings:
        lines.extend(["当前规则没有发现问题。", ""])
    for index, finding in enumerate(run.findings, 1):
        title, description, suggestion = localized_finding_copy(finding)
        memory = finding.metadata.get("memory")
        memory_line = ""
        if isinstance(memory, dict):
            memory_line = (
                "- 历史记忆：此前同规则出现 "
                f"{int(memory.get('previous_rule_hits') or 0)} 次，"
                f"同文件出现 {int(memory.get('previous_file_hits') or 0)} 次"
            )
        agent_contexts = finding.metadata.get("agent_contexts")
        agent_lines: list[str] = []
        if isinstance(agent_contexts, list):
            for context in agent_contexts:
                if not isinstance(context, dict):
                    continue
                agent_lines.extend(
                    [
                        "",
                        "Agent 语义补充：" + str(context.get("description") or ""),
                        "",
                        "Agent 补充建议：" + str(context.get("suggestion") or ""),
                    ]
                )
        lines.extend(
            [
                f"### {index}. [{finding.severity.value.upper()}] {title}",
                "",
                f"- ID：`{finding.finding_id}`",
                f"- 规则：`{finding.rule_id}`",
                f"- 位置：`{finding.file_path}:{finding.line_start}`",
                f"- 来源：`{finding.source}`",
                f"- 修复策略：`{finding.metadata.get('fix_strategy', 'none')}`",
                f"- 置信度：`{finding.confidence:.2f}`",
                f"- 是否支持审批后修复：`{finding.auto_fixable}`",
                *([memory_line] if memory_line else []),
                "",
                description,
                *agent_lines,
                "",
                f"代码证据：`{finding.evidence.replace('`', chr(39))}`",
                "",
                f"修改建议：{suggestion}",
                "",
            ]
        )
    advisor_events = [
        event
        for event in run.events
        if event.event_type
        in {
            "native_agent.completed",
            "langgraph.agent.completed",
            "claude_sdk.completed",
        }
    ]
    """
    遍历任务的全部事件

    只保留:
        Native/LangGraph 语义顾问完成事件
        Claude SDK 建议事件
    """

    if advisor_events:
        lines.extend(
            [
                "## 模型语义补充",
                "",
                "以下内容记录 Agent 的工具调查与上下文结论；Agent 提交的语义候选已在"
                " Finding 列表中单独标记，任何修复仍不能绕过人工审批。",
                "",
            ]
        )
        for event in advisor_events:
            lines.extend([event.message.strip(), ""])
    degraded_events = [event for event in run.events if "degraded" in event.event_type]
    if degraded_events:
        lines.extend(
            [
                "## 模型调用降级",
                "",
                "语义顾问未完成，但确定性静态审查结果已保留。",
                "",
            ]
        )
    if run.coordinator_messages:
        lines.extend(["## 中心 Agent 协调记录", ""])
        for message in run.coordinator_messages:
            finding_suffix = (
                "（Finding：" + ", ".join(message.finding_ids) + "）" if message.finding_ids else ""
            )
            role = "用户" if message.role == "user" else "中心 Agent"
            lines.extend(
                [
                    f"- **{role} / {message.action}**{finding_suffix}：{message.content}",
                    "",
                ]
            )
    if run.patch:
        lines.extend(
            [
                "## 已批准补丁",
                "",
                f"- 隔离 Worktree：`{run.patch.worktree_path}`",
                f"- 修改文件：{', '.join(run.patch.changed_files) or '无'}",
                "- 原仓库写回：`"
                + (
                    "reverted"
                    if run.patch.reverted
                    else "applied"
                    if run.patch.applied_to_repository
                    else "failed"
                    if run.patch.apply_error
                    else "not_applied"
                )
                + "`",
                "- 验证结果：`"
                + (
                    "passed"
                    if run.patch.verification and run.patch.verification.passed
                    else "failed"
                )
                + "`",
                "",
                "```diff",
                run.patch.diff.rstrip(),
                "```",
                "",
            ]
        )
        if run.patch.apply_error:
            lines.extend([f"- 写回错误：{run.patch.apply_error}", ""])

        if run.patch.baseline_verification:
            lines.extend(["### 修复前基线检查", ""])
            for check in run.patch.baseline_verification.checks:
                lines.append(
                    f"- `{check.name}`: {'PASS' if check.passed else 'FAIL'} "
                    f"(exit={check.exit_code}, {check.duration_ms} ms)"
                )
            lines.append("")
        """
            包含

            Worktree 路径
            实际修改的文件
            验证结果
            Git Diff
        """

        if run.patch.verification:
            lines.extend(["### 修复后验证检查", ""])
            for check in run.patch.verification.checks:
                lines.append(
                    f"- `{check.name}`: {'PASS' if check.passed else 'FAIL'} "
                    f"(exit={check.exit_code}, {check.duration_ms} ms)"
                )
            lines.append("")
    lines.extend(
        [
            "## 安全边界",
            "",
            "静态工具只负责提出候选问题。只有用户明确选择并批准受支持的问题后，"
            "模型才会在独立 Git Worktree 中生成补丁；只有真实验证通过，并且原仓库"
            "仍与审查基线一致时，Pipeline 才会把同一份 Diff 写回原仓库。",
            "",
        ]
    )
    return "\n".join(lines)


def write_report(run: ReviewRun, run_dir: Path) -> Path:
    """把报告写入对应 run_id 目录并返回绝对可下载路径。"""

    directory = run_dir / run.run_id
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "review_report.md"
    target.write_text(render_markdown(run), encoding="utf-8")
    return target
