# RepoGuard：Python 代码审查与受控修复 Agent

RepoGuard 是一个自研仓库级代码审查与受控修复项目，并增加了可持续追问的通用编程模式。
它接收本地 Git 仓库，先以只读方式收集 Python 代码证据，输出带文件、
行号、严重级别和修复建议的结构化 Finding；中心协调 Agent 支持只审查、逐条选择修复和
一键审查修复三种流程。只有用户明确批准某个 Finding，或主动选择一键模式提前授权后，系统才会
在隔离 Git Worktree 中生成补丁并通过 pytest、ruff 验证，随后由 Pipeline 把验证通过的
Git Diff 写回原仓库。模型不能直接操作原仓库，写回后还可以在文件未被继续修改时安全撤销。
编程模式则让一个会话持续使用同一隔离 Worktree，用户可以反复追问和返工，满意后再验证写回。

当前版本是可运行的 `v0.1.0`，重点是把安全闭环做真实，而不是堆很多尚未完成的功能。

## 一句话业务价值

它解决的不是“让模型随便帮我改代码”，而是团队在合并 Python 代码前遇到的三个问题：

1. 审查结论缺少文件、行号和证据，容易产生幻觉或误报。
2. 自动修复直接作用于开发仓库，权限和副作用不可控。
3. 修完没有自动测试和静态检查，无法证明补丁没有引入回归。

## 已完成能力

- Python Git 仓库扫描，支持全仓库和 Git changed scope。
- Ruff 作为通用确定性检测器，固定启用 E、F、I、B、UP 和 S 规则并归一化 Finding。
- AST 只保留 Ruff 未覆盖的项目策略 RG010：外部子进程调用缺少有界 `timeout`。
- Finding 包含严重级别、文件、行号、原始证据、置信度和修复建议。
- 中心协调 Agent 负责流程路由和追问；Finding 通过共享 ReviewRun 按 ID在审查 Agent 与修复 Agent 间交接，不经过自然语言转述。
- 明确的人工审批接口；空审批不会被当作同意。
- 提交号和文件哈希双重过期检测，代码变更后旧结论不能继续修。
- 在 detached Git Worktree 中修复和验证；通过后二次检查仓库状态，再由 Pipeline 写回原仓库。
- 写回只修改 Git 工作区，不自动提交；保存前后文件哈希，支持不会覆盖用户后续修改的安全撤销。
- Ruff 官方 `safe` edits 可在审批后精确应用；S307/S506 使用 RepoGuard 的 AST 定位修复，
  Ruff 标记为 unsafe 或没有安全方案的问题只报告。
- 每次先运行 compileall；发现 pytest 文件时再运行完整测试，并按配置运行 Ruff，保留命令、退出码、耗时和输出。
- 仓库没有用户 pytest 时，修复 Agent 可按问题依赖新增一份顺序编号的回归测试；旧测试只读保留并持续回归。
- Markdown 报告、JSON 运行记录、结构化事件，以及工作/短期/长期三层项目记忆。
- Native、LangGraph、Claude Agent SDK 三套 Runtime 边界。
- HelloAgents 1.0 `ToolRegistry + ToolResponse` 适配器。
- 持续编程会话：读取和搜索代码、生成补丁、运行验证、继续返工、写回与撤销。
- 网页搜索作为编程 Agent 的可选只读工具，带搜索次数限制、URL 去重和来源记录。
- 编程消息、历史摘要、Diff、验证结果和来源保存在结构化 JSON 中。
- 本地可视化控制台、FastAPI 接口和 Swagger 页面。
- Runtime 公开样本能力测评，可输出完成率、安全命中率、中位延迟和修复验证通过率。
- 39 个自动测试及一个端到端缺陷仓库演示。

## 最快体验

直接双击 `run_demo.cmd`。它会自动：

```text
创建带缺陷的示例 Git 仓库
→ 只读审查
→ 展示结构化 Finding
→ 仅批准示例中的安全修复
→ 创建隔离 Worktree
→ 生成 Diff
→ 运行 compileall、pytest 与 ruff
→ 验证通过后写回原仓库工作区
→ 输出 Markdown 报告
```

也可以在终端运行：

```powershell
cd C:\Users\ChenYonglin\Desktop\hello-agents-code-review-agent
python -m repoguard.cli doctor
python -m repoguard.cli demo
```

## 审查自己的项目

第一步只读审查：

```powershell
python -m repoguard.cli review C:\path\to\your-python-repo
```

如果已经决定修复本轮全部可修复问题，可以显式使用一键模式：

```powershell
python -m repoguard.cli review C:\path\to\your-python-repo --fix-all
```

输出中会给出 `run_id` 和每个 `finding_id`。只有确认需要修复后，才显式批准：

```powershell
python -m repoguard.cli approve <run_id> <finding_id>
```

批准后的补丁验证并写回成功时，原仓库会留下可见但未提交的 Git 修改。需要撤销时执行：

```powershell
python -m repoguard.cli undo <run_id>
```

如果 Finding 没有标记 `[approval-gated fix]`，系统会拒绝自动修改，让人手工处理。

## 使用可视化控制台

双击：

```text
打开RepoGuard可视化页面.cmd
```

程序会自动打开 <http://127.0.0.1:8020/app/>。使用页面期间命令行窗口必须保持打开，
关闭窗口或按 `Ctrl+C` 才会停止本地后端。

页面支持：

- 准备独立的示例 Git 仓库。
- 输入自己的本地仓库路径。
- 选择可用 Runtime 和审查范围。
- 选择“只审查”或“一键审查并修复”，并通过中心 Agent 继续询问具体 Finding 或验证结果。
- 查看结构化 Finding、文件位置和代码证据。
- 创建持续编程会话，在同一份隔离代码上继续追问和返工。
- 必要时允许编程 Agent 搜索网页，并查看实际使用过的来源。
- 人工勾选可安全修复的问题。
- 查看 pytest、Ruff 结果和最终 Git Diff。
- 查看最近任务并下载 Markdown 报告。

`run_demo.cmd` 仍然是一次性命令行演示。它运行结束后显示“按任意键”，按键后窗口关闭
属于正常行为，不代表运行失败。

## API 与 Swagger

可视化页面启动后，也可以打开：

- 可视化控制台：<http://127.0.0.1:8020/app/>
- Swagger 接口页：<http://127.0.0.1:8020/docs>
- 健康检查：<http://127.0.0.1:8020/health>
- Runtime 状态：<http://127.0.0.1:8020/api/runtimes>

Swagger 页面可直接调用：

- `POST /api/reviews`：根据 `workflow_mode` 创建只读审查或一键审查修复。
- `GET /api/reviews/{run_id}`：查看结果。
- `POST /api/reviews/{run_id}/messages`：让中心 Agent 基于结构化 Finding、Diff 和验证结果回答追问。
- `POST /api/reviews/{run_id}/approve`：批准指定 Finding，验证补丁并写回原仓库。
- `POST /api/reviews/{run_id}/undo`：在 HEAD 和修复后文件哈希未变化时撤销本次写回。
- `POST /api/coding/sessions`：创建持续编程会话并运行第一轮。
- `POST /api/coding/sessions/{session_id}/messages`：在同一 Worktree 上继续返工。
- `POST /api/coding/sessions/{session_id}/apply`：最终验证并写回原仓库。
- `POST /api/coding/sessions/{session_id}/undo`：安全撤销本会话写回的修改。

## 持续编程模式怎样工作

编程模式不是固定步骤的脚本。模型可以根据用户目标自主决定先列目录、读取文件、搜索代码、
加载本地 Skill，或者在本地资料不足时搜索网页。它只能调用 RepoGuard 提供的白名单工具，
不能获得任意 Shell，也不能访问隔离 Worktree 外的文件。

```text
用户提出需求
→ 已有 Git 仓库直接使用；普通空文件夹自动建立本地空提交
→ 创建 CodingSession 和持续存在的隔离 Worktree
→ Agent 自主读取、搜索、修改并运行 pytest/compileall 和可选 Ruff
→ 保存消息、当前 Diff、验证结果和实际网页来源
→ 用户可以继续返工，也可以只询问代码原理并获得文字回答
→ 用户满意后最终验证并写回原仓库
→ 文件未被继续修改时可以撤销
```

网页搜索只是其中一个可选工具，不再单独运行研究 Agent。会话超过消息上限时，程序会把较早
内容压缩为摘要并保留最近消息；代码状态、Diff 和验证结果仍独立保存，不依赖模型“记住”。
第一版定位为 Python 优先，只修改常见文本文件，不开放任意命令、依赖安装、文件删除和二进制修改。
为避免意外记录密钥和虚拟环境，非空且不是 Git 仓库的文件夹仍会被拒绝。
如果模型在修改任务中提前只返回文字，程序会在总轮数限制内自动提醒一次继续修改和验证；
用户确实只是在提问时，模型通过 `finish_answer` 正常结束，不会为了回答问题强行改代码。

命令行也可使用：

```powershell
python -m repoguard.cli code C:\path\to\repo "给订单接口增加参数校验并补测试"
python -m repoguard.cli code-continue <session_id> "实现太复杂，请简化后重新测试"
python -m repoguard.cli code-apply <session_id>
python -m repoguard.cli code-undo <session_id>
```

## Runtime 怎么选

| Runtime | 当前定位 | 是否需要模型 | 当前完成度 |
|---|---|---:|---|
| `native` | 自研 Function Calling 循环，自主管理工具、工作记忆和验证重试 | 是；缺失时降级 | 已完成并测试 |
| `langgraph` | StateGraph 在模型决策与工具执行间循环，验证失败可回到修复节点 | 是；缺失时降级 | 已完成并测试 |
| `claude_sdk` | Claude SDK 自主调用审查、Finding、Patch 和验证 MCP 工具 | 是；缺失时降级 | 已完成并测试 |

三套 Runtime 复用同一组 `ReviewRequest`、`ReviewFinding`、工具、审批、验证和报告，
更换框架不会复制底层业务组件。Native 自己实现模型—工具—观察循环；LangGraph 用条件
状态图保存决策、工具结果和验证反馈；Claude SDK 通过进程内 MCP 工具自行决定调查与
修复步骤。三者都能提交证据绑定的语义 Finding，并在人工审批后生成 Patch、运行验证、
根据错误有限重试。自动测试验证框架切换不能绕过 Finding、审批和 Worktree 边界。Claude SDK
可以直接连接 Anthropic-compatible 地址，也可以通过项目隔离的 Claude Code Router 复用
OpenAI-compatible 模型配置。

LangGraph 当前状态图：

```text
agent_decide ↔ execute_tools
      ↓              ↑
  submit_finding / verification feedback
      ↓
   finalize
```

Claude SDK 当前链路：

```text
Claude Agent SDK + DeepSeek 官方 Anthropic-compatible API
    ↓ 自主编排
进程内受控 MCP 工具
    ├─ collect_scope
    ├─ run_policy_review
    ├─ run_ruff_review（可选）
    ├─ read_code_context
    ├─ search_code
    ├─ submit_finding
    ├─ submit_patch（仅审批后的 Worktree）
    └─ run_verification
    ↓
确定性 Finding + Agent 语义 Finding + 已验证 Patch
```

这里复用的是 `GitWorkspace`、`ProjectPolicyAnalyzer`、`RuffAnalyzer` 等框架中立组件，不是
`NativeReviewRuntime` 的最终结果。只有 SDK、网络或模型链路失败时，Runtime 才直接
调用同一组确定性分析器兜底，并明确记录 `claude_sdk.degraded`。

三套实现的同仓库 Smoke Test、耗时和一致性门禁见
[docs/RUNTIME_COMPARISON.md](docs/RUNTIME_COMPARISON.md)。真实语义 Finding 与 Agent Patch
结果见 [docs/AGENT_RUNTIME_SMOKE.md](docs/AGENT_RUNTIME_SMOKE.md)。

## Runtime 能力测评

项目使用 SecurityEval v2.1 的公开不安全代码样本比较三套 Runtime，只保留四项指标：
完成率、安全命中率、中位延迟和修复验证通过率。默认按 CWE 分层抽取 20 条：

```powershell
python -m repoguard.cli benchmark
```

JSON 明细和 Markdown 摘要默认写入 `data/benchmarks/`。改造后的测评会同时统计确定性安全
规则与有代码证据的 Agent 语义 Finding，修复率也会调用被测 Runtime 自己的修复 Agent，
不再把三套框架强制锁成相同结果。完整口径见 [docs/BENCHMARK.md](docs/BENCHMARK.md)。

## HelloAgents 在哪里

RepoGuard 的审查、审批、修复、持续编程和网页搜索主链都不依赖 HelloAgents。当前只保留一处
可选适配：

`repoguard/helloagents_adapter.py` 可以把只读审查注册为 HelloAgents 1.0 工具，但不是默认
Runtime，也不参与持续编程模式。这个适配器用于说明框架接入能力，快速阅读项目时可跳过。

依赖固定到已审计提交，避免 main 更新后接口突然变化：

```text
hello-agents @ git+https://github.com/jjyaoao/HelloAgents.git@5432566d01ea1c2095c4a717fe2a010aa1c3b0bd
```

具体来源、复用边界和许可证见 [docs/UPSTREAM.md](docs/UPSTREAM.md)。

## 安装

本机已有依赖时可直接运行 Demo。新环境先双击 `setup.cmd`，或执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
```

需要 HelloAgents 适配器时：

```powershell
.\.venv\Scripts\python -m pip install -r requirements.txt
```

需要 LangGraph 或 Claude Agent SDK 时：

```powershell
.\.venv\Scripts\python -m pip install -r requirements-frameworks.txt
```

如果 `.env` 已配置 `LLM_BASE_URL`、`LLM_API_KEY` 和 `LLM_MODEL_ID`，LangGraph 会
使用这组 OpenAI-compatible 配置。Claude SDK 需要额外配置 `ANTHROPIC_BASE_URL`、
`ANTHROPIC_API_KEY` 和 `CLAUDE_COMPAT_MODEL`，并直接调用模型厂商官方提供的
Anthropic-compatible 接口。可执行以下命令检查状态：

```powershell
.\.venv\Scripts\python -m repoguard.cli doctor
```

编程模式默认复用 `LLM_*`；需要单独指定时可填写 `CODING_AGENT_BASE_URL`、
`CODING_AGENT_API_KEY` 和 `CODING_AGENT_MODEL_ID`。只有需要网页搜索时才配置
`TAVILY_API_KEY`，不配置也不影响本地代码读取、修改和验证。

## 测试

```powershell
python -m pytest -q
python -m ruff check repoguard tests
```

真实模型的小型编程黄金集共 24 条，运行与查看结果：

```powershell
python -m repoguard.coding_benchmark
```

结果见 [docs/CODING_AGENT_GOLDEN_RESULTS.md](docs/CODING_AGENT_GOLDEN_RESULTS.md)。任务结构借鉴
SWE-bench，执行正确性与隐藏检查借鉴 RepoExec、HumanEval；具体仓库由项目自建，因此不冒充
上述公开数据集的官方分数。

## 当前边界

- 审查模式只支持 Python；编程模式为 Python 优先，并允许修改常见文本文件。
- 目前不是 PR 平台插件，需要输入本地仓库路径。
- 语义级业务 Bug 仍需要模型和人工复核；第一版不会为了“显得智能”伪造这部分。
- 确定性修复目录刻意很小，复杂修复应走“生成 Patch → 人工确认 → 验证”新阶段。
- Memory 是提交绑定的 JSON 项目记忆，不是向量数据库。
- 三份本地 Skill 通过唯一的只读 `load_skill` 工具按需进入模型上下文；Claude SDK 下复用为进程内 MCP 工具。
- 网页搜索由编程 Agent 按需调用；搜索结果只作参考，不能绕过本地验证。
- 编程模式暂不开放任意 Shell、依赖安装、文件删除和二进制修改。
- 还没有并发任务队列、持久化数据库、登录和多租户权限。

下一阶段优先级见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。面试介绍和常见追问见
[docs/INTERVIEW_GUIDE.md](docs/INTERVIEW_GUIDE.md)。开始阅读源码时建议先打开
[docs/CODE_READING_GUIDE.md](docs/CODE_READING_GUIDE.md)。
