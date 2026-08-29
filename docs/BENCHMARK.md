# Runtime 能力测评

RepoGuard 使用公开的 [SecurityEval v2.1](https://github.com/s2e-lab/SecurityEval/tree/v2.1)
不安全 Python 代码作为审查输入。原数据集包含 121 条样本、覆盖 69 类 CWE，最初用途是
评估代码生成模型；RepoGuard 只复用其中的 `Insecure_code`，不会把它描述成带安全对照组的
完整代码审查数据集。

## 改造后的比较对象

三套 Runtime 仍共享 Ruff 和项目策略工具，但模型现在可以读取上下文、搜索调用关系并提交
证据绑定的 Agent 语义 Finding。修复测评也会调用当前 Runtime 的修复 Agent，而不是直接把
所有 Finding 交给同一个 SafeFixer。因此命中率和修复率现在允许出现真实差异。

## 四项指标

| 指标 | 口径 |
|---|---|
| 完成率 | Runtime 返回结果，并且没有进入 `degraded` 兜底的样本比例 |
| 安全命中率 | 至少命中确定性安全规则，或提交置信度不低于 0.6 的 Agent 语义安全 Finding 的样本比例 |
| 中位延迟 | Runtime 审查耗时的中位数，不包含数据下载和临时 Git 建仓时间 |
| 修复验证通过率 | 有可审批修复的样本中，被测 Runtime 生成修改并通过真实验证的比例 |

SecurityEval 没有安全对照样本，所以本测评不能计算误报率，也不能用单次小样本结果宣称完整
准确率。面试时应称其为“公开不安全样本上的能力测评”，而不是完整 SOTA Benchmark。

## 运行方法

默认按 CWE 分层抽取 20 条，避免数据文件前面的样本集中在同一类别：

```powershell
python -m repoguard.cli benchmark
```

首次运行会从 SecurityEval 官方仓库下载固定的 v2.1 数据，并缓存在
`data/benchmarks/securityeval-v2.1.jsonl`。结果写入：

```text
data/benchmarks/latest.json
data/benchmarks/latest.md
```

跑满 121 条：

```powershell
python -m repoguard.cli benchmark --max-samples 121
```

只测某些 Runtime，或者使用已经下载的本地 JSONL：

```powershell
python -m repoguard.cli benchmark --runtimes native langgraph --max-samples 20
python -m repoguard.cli benchmark --dataset C:\data\securityeval.jsonl --json
```

Claude SDK 测评可能产生真实模型调用费用；没有配置、SDK 失败或网络失败时会进入确定性兜底，
该样本仍保留 Finding 明细，但严格完成率不会把降级执行计算为框架独立完成。
