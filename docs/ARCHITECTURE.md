# RepoGuard 架构与下一阶段

## 当前主链路

```text
本地可视化控制台
    ↓ HTTP/JSON
FastAPI API
    ↓
中心协调 Agent / ReviewRequest
    ├─ review_only：只审查并等待逐条审批
    └─ review_and_fix_all：预先授权全部可修复 Finding
    ↓
GitWorkspace 预检
    ├─ 校验 Git 仓库 / commit / branch
    └─ 收集 all 或 changed Python 文件
    ↓
Runtime（native / LangGraph / Claude SDK）
    ↓
AST + Ruff → 结构化 ReviewFinding
    ↓
可选只读语义顾问（失败时保留确定性结果）
    ↓
Skills 按规则渐进加载 + commit-bound Memory
    ↓
Markdown / JSON 报告
    ↓
共享 ReviewRun 保存完整 Finding
    ↓
显式 ApprovalRequest(finding_ids) / 一键模式自动取得全部可修复 ID
    ↓
检查 HEAD 与 file hash 是否过期
    ↓
detached Git Worktree
    ↓
SafeFixer 白名单补丁
    ↓
pytest / compileall + ruff
    ↓
VerificationResult + Git Diff
    ↓
再次检查原仓库 HEAD、清洁度和目标文件
    ↓
git apply --check → git apply 写回原仓库工作区
    ↓
保存写回前后文件哈希；未发生后续修改时每次回退一个修复版本
    ↓
追问中可由中心 Agent 调用 delegate_repair / undo_repair
    ├─ 普通修复：验证通过后直接写回
    ├─ 已修复 Finding 返工：在新 Worktree 复现旧补丁，验证后替换并保存补丁历史
    └─ 无对应 Finding 的新问题：不强行关联，提示切换编程模式
    ↓
页面展示 Finding / 验证结果 / Diff
```

中心协调层控制“调用审查、等待审批、调用修复、回答追问”的控制流；结构化 Finding、Diff
和验证结果构成独立数据流。审查 Agent 不向修复 Agent 发送自然语言总结，而是先把完整
`ReviewFinding` 保存到 `RunStore`，修复 Agent 再根据稳定 `finding_id` 读取同一对象。
中心模型通过 Function Calling 自主选择读取证据、委派修复或撤销，但不能删除、合并或改写
前端逐条展示的 Finding。用户明确要求返工时，中心 Agent 将稳定 ID 和用户反馈交给修复
Agent；新补丁验证通过后直接替换旧版本，不增加第二次确认。旧补丁作为历史栈，每次撤销只恢复上一个
已验证版本，历史耗尽后再恢复审查前代码。无对应 Finding 的新修改需求会被引导到编程模式。

前端只负责输入和结果展示，不包含审查规则、权限判断或修复逻辑。即使替换前端技术，
后端的 ReviewService 与安全门禁也不需要重写。

## 为什么模型不在主安全链路里

模型擅长理解复杂语义，但不能可靠承担权限判断。RepoGuard 将职责拆开：

- 模型/Agent：提出候选问题、解释影响、建议测试。
- 确定性程序：文件范围、哈希、Git 状态、工具权限、命令执行和验证结果。
- 用户：批准具有副作用的修改。

因此模型即使出现幻觉，也不能绕过审批直接写原仓库。

## 框架替换边界

共享业务协议：

```text
ReviewRequest
ReviewFinding
CoordinatorMessage
RuntimeEvent
ApprovalRequest
PatchResult
VerificationResult
```

Runtime 负责 Agent 的调查决策和审批后修复决策；外层 Pipeline 仍独占审批、隔离
Worktree 创建、验证后写回与安全撤销。Runtime 只能通过受控工具读取代码或修改获批
Worktree，不能直接写原仓库。

### Native Runtime

```text
model → tool call → observation → model → submit_finding / finish
```

Native 自己实现 OpenAI-compatible Function Calling、工具结果回填、工作记忆、最大轮数和
验证错误重试，不依赖 Agent 框架。模型不可用时才降级到确定性分析器。

### LangGraph Runtime

```text
START → agent_decide ↔ execute_tools → finalize → END
```

模型节点决定下一步工具；工具节点执行收集、静态检查、上下文读取、搜索或 Finding 提交，
结果写回图状态后再次进入模型节点。修复图把验证错误写回工作记忆，允许在补丁次数上限内
重新修复。模型失败时产生降级事件并保留确定性 Finding。

### Claude Agent SDK Runtime

```text
Claude Agent SDK ↔ DeepSeek 官方 Anthropic-compatible API
  → collect_scope
  → run_policy_review
  → optional run_ruff_review
  → read_code_context / search_code
  → submit_finding
  → 等待人工审批
  → submit_patch / deterministic fix
  → run_verification
```

SDK 设置 `tools=[]` 以禁用内置文件和 Shell 工具，只通过 `allowed_tools` 开放 RepoGuard
进程内 MCP 白名单，并设置 `permission_mode=dontAsk`。模型负责选择工具、组织上下文并通过
`submit_finding` 提交证据逐字存在于文件中的语义候选。审批后另启修复 Agent，只能通过
`submit_patch` 修改获批文件并调用 `run_verification`。连接既支持直接的
Anthropic-compatible 地址，也支持项目隔离的 Claude Code Router 把 OpenAI-compatible
模型转换给 SDK。正常路径复用底层 Workspace/Analyzer，不调用 Native Runtime；SDK、网络或模型
失败时产生 `claude_sdk.degraded`，确定性
Finding 仍正常交付。

### Agent 安全门禁

- Agent Finding 的文件和证据必须属于本次审查范围，证据必须逐字存在于代码。
- Agent Patch 只能修改人工批准 Finding 对应的 Worktree 文件。
- 每次验证先运行 compileall；存在 pytest 文件时再运行完整测试。仓库没有用户测试时，修复
  Agent 只可新增程序分配的下一份 `tests/test_repoguard_NNN.py`，旧测试不会因验证而被改写。
- Runtime 可以调用验证工具，但不能把失败验证伪装成成功交付。
- 模型失败只允许明确降级，不能丢弃已经完成的确定性审查证据。

## Workspace、Memory、Skills

### Workspace

- 审查阶段只读。
- 修改阶段每次任务使用独立 detached Worktree；只有验证通过的 Diff 才由 Pipeline 写回。
- 所有路径都必须位于仓库或 RepoGuard 管理目录内。
- 命令使用参数列表和 `shell=False`，不拼接用户 Shell 字符串。

### Memory

当前记录 repository id、branch、commit、Finding 规则、相关文件和文件哈希。只有同一
commit 的记录能直接检索；代码变化后只能作为历史，不能作为当前证据。

### Skills

项目规则或 Ruff 返回 Finding 时同时给出 `recommended_skills`，模型再通过白名单只读工具
`load_skill(name)` 加载相关说明：

- `python-security`
- `python-quality`
- `python-testing`

Native 和 LangGraph 把它作为 Function Calling 工具；Claude SDK 将同一个处理函数注册为
进程内 MCP 工具。成功读取会记录 `skill.loaded` 事件。Skill 只提供操作说明，不执行代码，
也不会增加模型权限；这对应渐进披露思想，避免把所有说明一次塞入上下文。

## 持续编程 Agent

`repoguard/coding.py` 提供一个单 Agent 编程模式。每个 `CodingSession` 绑定一个持续存在的
隔离 Worktree，模型可以自主选择列出文件、读取文件、搜索代码、加载 Skill、按需搜索网页、
提交补丁和运行预定义验证。用户追问时恢复同一会话和代码状态，不需要重新从原仓库开始。
已有 Git 仓库直接使用；普通空文件夹会自动建立只含空提交的本地 Git 基线。非空且不是
Git 仓库的目录仍然拒绝，避免未经确认记录密钥、虚拟环境或其他文件。

主程序负责路径限制、文本文件白名单、Python 语法检查、补丁与搜索次数限制、真实验证、
最终写回和安全撤销。模型没有任意 Shell 权限，网页来源不能替代测试。消息超过容量后，
较早内容会压缩成摘要，最近消息、当前 Diff、验证结果和来源继续保存在会话 JSON 中。

```text
用户目标 → CodingSession + Worktree
        → Agent 自主调查、修改、验证
        → 保存消息、Diff、来源和验证
        → 继续追问并返工
        → 最终验证后写回
        → 未被继续修改时可撤销
```

## 下一阶段建议

1. 建立 30～50 个含安全与正常样本的多文件黄金集，补充误报和语义修复测试。
2. 给编程模式增加后台任务状态、取消和流式进度，避免长请求一直占用网页。
3. 增加 PR Diff、GitHub PR 评论和 SARIF 输出，并接入 CI 小规模回归。
4. 在容器中执行陌生仓库测试，补充 CPU、内存、时间和网络限制。
5. 在现有中心协调、审查和修复角色上补充并发任务与失败恢复，不再扩展无关的 Agent 或独立子项目。
