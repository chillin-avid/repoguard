# 三套 Agent Runtime 对照

三套 Runtime 共享相同的安全工具和业务协议，但 Agent 循环由不同机制实现。

| Runtime | Agent 循环 | 工作记忆 | 修复失败处理 |
|---|---|---|---|
| Native 自研框架 | 自研 Function Calling：模型 → 工具 → 观察 | Python 消息列表和工具结果 | 把验证错误回填模型，有限重试 |
| LangGraph | `agent_decide ↔ execute_tools` 条件状态图 | GraphState | 验证失败路由回决策节点 |
| Claude SDK | SDK 自主管理对话并调用进程内 MCP | Claude SDK 会话 | 调用 Patch/验证 MCP 后继续决策 |

## 共同目标

- 自主决定何时运行 Ruff/项目策略、读取代码和搜索调用关系。
- 通过 `submit_finding` 提交证据绑定的语义风险候选。
- 人工审批后选择确定性修复或生成 Agent Patch。
- 只能修改隔离 Worktree 中与获批 Finding 对应的文件。
- 调用真实测试、Ruff 和语法验证；失败不得交付，可在上限内重试。

## 降级边界

模型或框架不可用时，Runtime 会明确记录 `degraded`，并保留 Ruff/项目策略产生的确定性
Finding。降级模式不是完整 Agent 成功，能力测评的完成率不会把它算作成功。

## 测试门禁

- Fake 模型必须能够自主选择审查工具并提交语义 Finding。
- LangGraph 轨迹必须经过决策、工具和结束节点。
- Claude SDK 成功路径可以交付 Agent Finding，失败路径保留确定性证据。
- 无确定性模板的 Finding 必须能够由 Agent Patch 修复，并通过真实验证。

