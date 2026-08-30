# RepoGuard Agent Runtime 全量测评结果

本页记录 Agent 核心改造完成后，Native、LangGraph 和 Claude Agent SDK 三套 Runtime
分别运行 SecurityEval v2.1 全部 121 条不安全 Python 样本的结果。三套跑批于
2026-08-08（北京时间）完成。

- 公开数据集：`s2e-lab/SecurityEval` v2.1
- 样本数量：每套 Runtime 均为 121 条，覆盖 69 类 CWE
- 比较方式：三套 Runtime 使用相同的数据集、Finding 协议、审批边界和验证口径

## 四项核心指标

| Runtime | 完成率 | 安全命中率 | 中位延迟 | 修复验证通过率 |
|---|---:|---:|---:|---:|
| Native 自研 Runtime | 95.0%（115/121） | 90.9%（110/121） | 29,048 ms | 63.6%（75/118） |
| LangGraph | 94.2%（114/121） | 91.7%（111/121） | 27,444 ms | 54.7%（64/117） |
| Claude Agent SDK | 85.1%（103/121） | 90.1%（109/121） | 39,348 ms | 94.8%（109/115） |

## 指标口径

- **完成率**：Runtime 返回结果，并且没有进入 `degraded` 兜底的样本比例。
- **安全命中率**：样本中至少出现一条 Ruff Security、RepoGuard 安全规则，或达到置信度
  与严重度门槛的 Agent 语义 Finding 的比例。
- **中位延迟**：单条样本完成审查的中位耗时，不包含数据下载和临时 Git 仓库初始化时间。
- **修复验证通过率**：实际尝试修复的样本中，Runtime 修改了文件，并通过测试、语法检查
  与 Ruff 差量验证的比例。该指标的分母不是全部 121 条样本。

## 结果说明

- 三套 Runtime 的安全命中率均超过 90%，说明在相同公开不安全样本上都能稳定提交安全
  Finding；SecurityEval 没有安全对照组，因此这里不能计算误报率或宣称通用准确率。
- Native、LangGraph 和 Claude Agent SDK 分别有 6、7、18 条样本进入降级或未完整结束，
  所以严格完成率存在差异；降级样本即使保留确定性 Finding，也不计为完整 Agent 成功。
- Claude Agent SDK 本轮修复验证通过率最高，为 94.8%。Native 和 LangGraph 分别为
  63.6% 与 54.7%；94.8% 是三套中的最高结果，不代表三套 Runtime 都达到该数值。
- 这些数字用于比较当前实现的工具调用、Finding 提交和受控修复链路，不能单独证明某个
  编排框架或模型在其他代码仓库上始终更强。

## 原始结果

逐样本结果已脱敏并随仓库保存：

- [Native JSON](../benchmarks/results/securityeval-v2.1/native.json)
- [LangGraph JSON](../benchmarks/results/securityeval-v2.1/langgraph.json)
- [Claude Agent SDK JSON](../benchmarks/results/securityeval-v2.1/claude-agent-sdk.json)

运行方法和数据集限制见 [BENCHMARK.md](BENCHMARK.md)。
