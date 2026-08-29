# RepoGuard Runtime 正式测评结果

> **历史基线说明：** 本页数据生成于 Agent 核心改造之前。当时模型不能提交 Finding，
> 修复也直接复用同一个 SafeFixer，因此这里只保留为“确定性 Workflow 基线”，不能作为
> 当前 Agent Runtime 的正式能力结论。当前 Agent smoke 见 `AGENT_RUNTIME_SMOKE.md`；
> 121 条正式 Agent 测评需要在新架构下重新运行。

测评日期：2026-08-06  
公开数据集：`s2e-lab/SecurityEval` v2.1  
样本数：121 条不安全 Python 代码，覆盖 69 类 CWE

## 四项核心指标

| Runtime | 完成率 | 安全命中率 | 中位延迟 | 修复验证通过率 |
|---|---:|---:|---:|---:|
| Native 自研框架 | 100.0%（121/121） | 36.4%（44/121） | 146 ms | 87.9%（58/66） |
| LangGraph | 94.2%（114/121） | 36.4%（44/121） | 11,027 ms | 87.9%（58/66） |
| Claude SDK | 100.0%（121/121） | 36.4%（44/121） | 30,470 ms | 87.9%（58/66） |

## 结果解释

- 三套 Runtime 共用 Ruff、RepoGuard 项目策略分析器和安全修复器，因此安全命中率与修复验证通过率相同是设计结果，不能据此宣称 Native 的模型能力超过 LangGraph 或 Claude SDK。
- Runtime 的主要差异体现在编排链路的完成率与延迟。Native 没有外部模型调用，速度最快；Claude SDK 121 条均完成，但模型工具调用带来更高延迟；LangGraph 有 7 条语义顾问调用降级，因此严格完成率为 94.2%。降级时确定性 Finding 仍会保留。
- 121 条中有 66 条包含 RepoGuard 当前允许尝试的安全修复，58 条在修改后通过“源码可解析且目标规则消失”的验证。未通过的修复不能进入成功交付。
- SecurityEval 只包含不安全样本，36.4% 表示当前规则覆盖并命中了多少公开漏洞样本，不是完整准确率，也不能用于计算误报率。

## 指标口径

- **完成率**：Runtime 返回结果，并且没有进入 degraded 兜底的样本比例。
- **安全命中率**：样本中至少出现一条 Ruff Security 或 RG010 Finding 的比例。
- **中位延迟**：单条样本完成代码审查的中位耗时，不含首次数据集下载和环境安装。
- **修复验证通过率**：存在可修复 Finding 的样本中，修复后源码可解析且目标规则消失的比例。

原始逐样本 JSON 分别保存在：

- `data/benchmarks/full-native/latest.json`
- `data/benchmarks/full-langgraph/latest.json`
- `data/benchmarks/full-claude/latest.json`
