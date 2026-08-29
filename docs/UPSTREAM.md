# 上游来源与复用边界

本项目明确标注学习和二次开发来源，不把上游仓库换名后声称为原创框架。

## 1. Datawhale Hello-Agents 教程仓库

- 仓库：<https://github.com/datawhalechina/hello-agents>
- 本地核对提交：`6c616938c521c89bc4b2bf001bf237d259f1726b`
- 提交日期：2026-07-10
- 许可证：CC-BY-NC-SA-4.0

主要学习来源：

- `Co-creation-projects/huailishang-AgentPlatformBase`
- `Co-creation-projects/jjyaoao-CodeReviewAgent`
- `code/chapter14/helloagents-deepresearch`
- `Co-creation-projects/tino-chen-HelloClaw`

原始 CodeReviewAgent 只分析单个示例文件、使用简单 AST 统计并让 LLM 生成报告。本项目
在此方向上增加仓库作用域、结构化 Finding、审批、Worktree、过期检测、测试验证、
Runtime 抽象、API、Skills 和 Memory，代码实现重新编写。

## 2. HelloAgents 1.0 框架仓库

- 仓库：<https://github.com/jjyaoao/HelloAgents>
- 审计提交：`5432566d01ea1c2095c4a717fe2a010aa1c3b0bd`
- 包版本：`1.0.0`
- 许可证：CC-BY-NC-SA-4.0

使用方式是固定版本依赖和适配器，不在本仓库复制其框架源码。重点复用的公开抽象是：

- `Tool`
- `ToolParameter`
- `ToolResponse`
- `ToolRegistry`

适配入口为 `repoguard/helloagents_adapter.py`。

## 3. 早期企业情报原型

复用内容：

- 框架中立 Runtime 协议的设计经验。
- Claude Agent SDK 与模型厂商官方 Anthropic-compatible 接口的兼容性实验结论。
- LangGraph 的模型—工具—模型事件规范经验。
- FastAPI 任务、事件和配置分层经验。
- 网页研究任务的异步执行、搜索重试和来源整理经验。

旧前端、业务数据、虚拟环境和运行记录均未复制到本仓库。

早期原型曾审阅并接入同一官方提交的第十四章 DeepResearch 模块。由于该辅助模块包含规划、
搜索、笔记、逐任务总结、最终报告和流式事件等多套角色，复杂度接近主审查链路，当前版本已
移除 vendored 源码和 HelloAgents 0.2.9 独立环境，重新实现为 RepoGuard 第一方的单模型、
双工具 Research Agent。当前代码不冒充上游实现，历史参考仍在本文中明确记录。

## 4. 社区调研参考

- WhaleCode：借鉴 Workspace、原子工具、Todo、子 Agent 和评测 Harness 思路。
- HelloCodeAgentCli / CodeAgent-CLI：只借鉴补丁确认和备份概念；未复制其
  `shell=True` 命令实现。
- SQL Reconciliation Agent：借鉴窄业务闭环、Golden Set 和评测门禁。

这些项目没有代码被直接复制到 RepoGuard。

## 5. 许可证说明

本项目用于学习、作品集和非商业演示。由于上游采用 CC-BY-NC-SA-4.0，本项目保留
署名、非商业和相同方式共享要求。若未来由公司用于商业环境，应先重新审查所有上游
许可并取得必要授权。
