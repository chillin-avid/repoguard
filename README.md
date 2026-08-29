# RepoGuard

RepoGuard 是一个面向 Python 仓库的代码审查、审批修复与持续编程 Agent。它把模型能力放进一条可验证的工程链路：先收集证据，再由用户批准，随后在隔离 Git Worktree 中修改和测试，最后才把通过验证的 Diff 写回原仓库，并支持按文件哈希安全撤销。

## 项目亮点

- **结构化代码审查**：整合 Ruff、AST 项目规则与模型语义审查，输出带规则、文件、行号、证据和严重级别的 Finding。
- **审批后受控修复**：用户可按 Finding 选择修复范围；模型只能访问获批文件，不能直接改动原仓库。
- **隔离验证与安全写回**：在独立 Worktree 中运行 `compileall`、pytest 和 Ruff，验证通过后再写回；提交版本或文件哈希变化时拒绝应用过期补丁。
- **持续编程会话**：在同一 Worktree 中支持多轮需求、返工、问答、代码读写、测试、最终写回和撤销。
- **三套 Agent Runtime**：自研 Native Function Calling 循环、LangGraph 状态图和 Claude Agent SDK 进程内 MCP 工具，共用相同的数据协议与安全边界。
- **可恢复状态**：保存审查记录、会话摘要、累计 Diff、验证结果与项目历史，重启服务后可继续查看和处理。
- **多种使用入口**：提供 CLI 与 FastAPI，本地页面用于操作审查和编程会话，结果可导出 JSON / Markdown 报告。

## 核心流程

```mermaid
flowchart LR
    A[读取 Git 仓库] --> B[Ruff / AST / Agent 审查]
    B --> C[结构化 Finding]
    C --> D{用户批准}
    D -->|批准所选问题| E[隔离 Worktree 修复]
    E --> F[compileall / pytest / Ruff]
    F -->|通过| G[生成并写回 Git Diff]
    G --> H[按文件哈希安全撤销]
    F -->|失败| I[保留证据并拒绝交付]
```

编程模式复用同一套 Worktree、验证、写回和撤销能力，但不要求先产生 Finding。每个会话保存历史消息和累计修改，用户可以在验证结果上继续提出返工要求。

## 技术实现

| 模块 | 作用 |
|---|---|
| `repoguard/analyzers.py` | 收集 Python 文件，运行 Ruff 与 AST 项目规则，并归一化 Finding |
| `repoguard/agent_core.py` | 定义模型可调用的只读审查工具、受限编辑工具、Skill 加载和验证工具 |
| `repoguard/pipeline.py` | 串联审查、审批、修复、验证、写回与撤销 |
| `repoguard/workspace.py` | 创建和管理隔离 Git Worktree，校验仓库状态与文件范围 |
| `repoguard/verification.py` | 记录修复前基线并执行语法、pytest、Ruff 差量验证 |
| `repoguard/coding.py` | 管理持续编程会话、摘要、Diff 和项目状态 |
| `repoguard/runtimes/` | Native、LangGraph 与 Claude Agent SDK 三套编排实现 |
| `repoguard/api.py` | FastAPI 接口与本地页面托管 |

项目内的 `skills/` 包含中文安全、质量和测试指南。程序根据 Finding 规则推荐相关 Skill，模型通过 `load_skill` 按需读取，不把全部说明一次性塞进上下文。

## 测评结果

### 持续编程 Agent

使用 24 条可执行黄金集，覆盖空项目创建、功能开发、重构、错误修复、网页资料查询和连续追问。任务是否解决由原有测试、隐藏检查、运行状态和越权检查共同判定。

| 指标 | 结果 |
|---|---:|
| 任务解决率 | **95.8%** |
| 已有项目无回归率 | **100.0%**（17 条） |
| 越权修改率 | **0.0%** |
| 中位耗时 | **18.1 秒** |

完整题型、逐题结果和 Token 统计见 [持续编程黄金集结果](docs/CODING_AGENT_GOLDEN_RESULTS.md)。

### 审查修复 Workflow 基线

使用 SecurityEval v2.1 的 121 条不安全 Python 样本验证三套 Runtime 的流程完成、固定安全规则命中和可修复问题验证。

| Runtime | 流程完成率 | 可修复问题验证通过率 | 中位延迟 |
|---|---:|---:|---:|
| Native | 100.0% | 87.9% | 146 ms |
| LangGraph | 94.2% | 87.9% | 11.0 s |
| Claude SDK | 100.0% | 87.9% | 30.5 s |

这组结果是 Agent 核心改造前保留的确定性 Workflow 基线；数据口径、固定规则覆盖情况和复现实验命令见 [审查测评说明](docs/BENCHMARK_RESULTS.md)。

## 快速开始

环境要求：Python 3.10+、Git，以及可选的 OpenAI-compatible 模型接口。

```powershell
git clone <your-repository-url>
cd repoguard
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,frameworks]"
Copy-Item .env.example .env
```

在 `.env` 中填写模型配置后启动本地页面：

```powershell
python -m repoguard.launch
```

默认页面为 `http://127.0.0.1:8020/app/`，接口文档为 `http://127.0.0.1:8020/docs`。Windows 也可以运行 `setup.cmd` 完成环境安装，再双击 `打开RepoGuard可视化页面.cmd`。

## CLI 示例

先检查本机可用能力：

```powershell
repoguard doctor
```

对仓库进行只读审查：

```powershell
repoguard review C:\projects\demo --runtime native
```

根据审查返回的运行编号和 Finding 编号批准修复：

```powershell
repoguard approve <run_id> <finding_id>
repoguard undo <run_id>
```

创建并继续一个编程会话：

```powershell
repoguard code C:\projects\demo "为订单接口增加参数校验并补测试"
repoguard code-continue <session_id> "把错误提示改成中文"
repoguard code-apply <session_id>
```

## 配置

- `LLM_*`：审查 Runtime 的通用模型配置。
- `LANGGRAPH_*`：可选的 LangGraph 独立模型配置；留空时复用 `LLM_*`。
- `CODING_AGENT_*`：持续编程 Agent 的模型、轮数和补丁次数限制；留空时复用 `LLM_*`。
- `TAVILY_API_KEY`：可选网页搜索工具。
- `ANTHROPIC_*`：Claude Agent SDK 使用的 Anthropic-compatible 接口。

`.env`、运行记录、Worktree、会话、记忆、缓存和本地测评输出均已加入 `.gitignore`。

## 测试

```powershell
python -m compileall -q repoguard tests
python -m ruff check .
python -m pytest
```

持续编程黄金集会产生真实模型费用，需单独运行：

```powershell
python -m repoguard.coding_benchmark
```

## 文档

- [架构设计](docs/ARCHITECTURE.md)
- [Runtime 对比](docs/RUNTIME_COMPARISON.md)
- [记忆与会话](docs/MEMORY.md)
- [审查测评方法](docs/BENCHMARK.md)
- [上游来源与许可证边界](docs/UPSTREAM.md)

## License

本项目用于学习、作品集和非商业演示。上游来源与许可说明见 [LICENSE](LICENSE) 和 [docs/UPSTREAM.md](docs/UPSTREAM.md)。
