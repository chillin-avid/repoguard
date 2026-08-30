/**
 * RepoGuard 本地控制台的全部交互逻辑。
 *
 * 设计边界：
 * - 浏览器只提交 Request、展示 Run，并收集用户明确选择的 finding_id。
 * - 审查规则、可修复判断、路径校验和 Worktree 权限全部由后端决定。
 * - 编程会话保存消息、Diff、验证和来源，用户可继续返工、写回或撤销。
 * - 原来独立 DeepResearch 挂在 Finding 下；现在网页搜索只是编程 Agent 的工具。
 * - 所有后端文本在写入 HTML 前转义；Markdown 只支持一个很小的安全子集。
 */

// 原来保存独立研究 Job；现在只保存审查 Run 和当前编程会话。
const state = {
  currentRun: null,
  runs: [],
  codingSession: null,
  codingSessions: [],
  codingCapability: null,
};

// 缓存固定 DOM 引用，避免渲染函数反复查询同一个元素。
const elements = {
  serviceState: document.querySelector("#serviceState"),
  repositoryInput: document.querySelector("#repositoryInput"),
  scopeSelect: document.querySelector("#scopeSelect"),
  runtimeSelect: document.querySelector("#runtimeSelect"),
  // 用户明确选择只审查或一键审查修复，中心 Agent 不猜测授权。
  reviewModeSelect: document.querySelector("#reviewModeSelect"),
  ruffToggle: document.querySelector("#ruffToggle"),
  reviewForm: document.querySelector("#reviewForm"),
  reviewButton: document.querySelector("#reviewButton"),
  prepareDemoButton: document.querySelector("#prepareDemoButton"),
  refreshRunsButton: document.querySelector("#refreshRunsButton"),
  runList: document.querySelector("#runList"),
  resultEmpty: document.querySelector("#resultEmpty"),
  resultContent: document.querySelector("#resultContent"),
  runTitle: document.querySelector("#runTitle"),
  runMeta: document.querySelector("#runMeta"),
  reportLink: document.querySelector("#reportLink"),
  metrics: document.querySelector("#metrics"),
  findingList: document.querySelector("#findingList"),
  approveButton: document.querySelector("#approveButton"),
  selectionHint: document.querySelector("#selectionHint"),
  coordinatorMessages: document.querySelector("#coordinatorMessages"),
  coordinatorForm: document.querySelector("#coordinatorForm"),
  coordinatorInput: document.querySelector("#coordinatorInput"),
  coordinatorSendButton: document.querySelector("#coordinatorSendButton"),
  patchSection: document.querySelector("#patchSection"),
  verificationBadge: document.querySelector("#verificationBadge"),
  checkList: document.querySelector("#checkList"),
  diffOutput: document.querySelector("#diffOutput"),
  copyDiffButton: document.querySelector("#copyDiffButton"),
  loadingOverlay: document.querySelector("#loadingOverlay"),
  loadingTitle: document.querySelector("#loadingTitle"),
  loadingMessage: document.querySelector("#loadingMessage"),
  toast: document.querySelector("#toast"),
  // 持续编程模式输入、消息、验证、Diff 和操作按钮。
  codingCapability: document.querySelector("#codingCapability"),
  codingForm: document.querySelector("#codingForm"),
  codingRepositoryInput: document.querySelector("#codingRepositoryInput"),
  codingInstructionInput: document.querySelector("#codingInstructionInput"),
  codingTestsToggle: document.querySelector("#codingTestsToggle"),
  codingRuffToggle: document.querySelector("#codingRuffToggle"),
  codingWebToggle: document.querySelector("#codingWebToggle"),
  codingStartButton: document.querySelector("#codingStartButton"),
  codingSession: document.querySelector("#codingSession"),
  codingSessionTitle: document.querySelector("#codingSessionTitle"),
  codingSessionMeta: document.querySelector("#codingSessionMeta"),
  codingSessionSelect: document.querySelector("#codingSessionSelect"),
  codingMessages: document.querySelector("#codingMessages"),
  codingChecks: document.querySelector("#codingChecks"),
  codingSources: document.querySelector("#codingSources"),
  codingDiff: document.querySelector("#codingDiff"),
  codingFollowupForm: document.querySelector("#codingFollowupForm"),
  codingFollowupInput: document.querySelector("#codingFollowupInput"),
  codingApplyButton: document.querySelector("#codingApplyButton"),
  codingUndoButton: document.querySelector("#codingUndoButton"),
};

const severityLabels = {
  critical: "严重",
  high: "高危",
  medium: "中危",
  low: "低危",
  info: "提示",
};

const statusLabels = {
  reviewing: "审查中",
  awaiting_approval: "等待审批",
  review_complete: "审查完成",
  fixing: "修复中",
  fixed: "修复已写回",
  verification_failed: "验证失败",
  apply_failed: "写回失败",
  reverted: "修复已撤销",
  failed: "任务失败",
};

const builtInFindingCopy = {
  RG000: {
    title: "Python 语法错误",
    description: "Python 解析器无法读取该文件，需要先修复语法后再继续审查。",
    suggestion: "根据代码证据定位语法错误，修复后重新运行审查。",
  },
  RG001: {
    title: "使用 eval 执行不可信代码",
    description:
      "eval 会把字符串当作 Python 表达式执行。如果参数来自用户输入，攻击者可能借此执行任意代码。",
    suggestion:
      "如果只需要解析 Python 字面量，请改用 ast.literal_eval；其他输入应使用格式明确、校验严格的解析器。",
  },
  RG002: {
    title: "使用 exec 动态执行代码",
    description: "exec 会直接执行任意 Python 语句，一旦输入可控就可能造成严重安全问题。",
    suggestion: "不要动态执行字符串代码，应改为显式的命令映射、白名单或专用解析器。",
  },
  RG003: {
    title: "shell=True 可能造成命令注入",
    description:
      "shell=True 会让 Shell 解释特殊字符；如果命令中包含外部输入，攻击者可能拼接并执行额外命令。",
    suggestion: "使用参数列表并设置 shell=False，同时分别校验每一个外部参数。",
  },
  RG004: {
    title: "函数使用了可变默认参数",
    description: "列表、字典等默认对象只会创建一次，多次调用会复用同一个对象并泄漏状态。",
    suggestion: "把默认值改为 None，并在函数内部为每次调用创建新的容器对象。",
  },
  RG005: {
    title: "裸 except 会掩盖真实故障",
    description: "不指定异常类型会捕获过多错误，甚至可能吞掉取消和退出信号。",
    suggestion: "只捕获当前逻辑能够处理的具体异常类型，无法恢复的异常应继续向上抛出。",
  },
  RG006: {
    title: "HTTP 请求未设置超时",
    description: "远程服务长时间无响应时，Agent 工作线程可能一直被占用。",
    suggestion: "设置明确的连接和读取超时，并对超时异常进行有限次数的重试或降级。",
  },
  RG007: {
    title: "不安全的 YAML 反序列化",
    description:
      "未指定安全 Loader 的 yaml.load 可能构造任意 Python 对象，处理不可信 YAML 时存在代码执行风险。",
    suggestion: "对不可信 YAML 使用 yaml.safe_load，并对解析后的字段进行校验。",
  },
  RG008: {
    title: "不安全的临时文件创建方式",
    description: "mktemp 在生成文件名和真正打开文件之间存在竞争窗口，可能被其他进程利用。",
    suggestion: "改用 NamedTemporaryFile 或 mkstemp，并保留其返回的文件句柄。",
  },
};

/** 统一调用 JSON API，并把非 2xx 响应转换成可展示的 Error。 */
async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try {
      const payload = await response.json();
      message = payload.detail || message;
    } catch {
      // Keep the HTTP fallback message.
    }
    throw new Error(message);
  }
  return response.json();
}

/** 展示编程模型和网页搜索是否已经配置，不会读取或显示任何密钥。 */
function renderCodingCapability() {
  const capability = state.codingCapability || {};
  const modelReady = Boolean(capability.model_configured);
  const webReady = Boolean(capability.web_search?.available);
  elements.codingCapability.textContent = modelReady
    ? `模型已配置 · 网页搜索${webReady ? "可用" : "未配置"}`
    : "编程模型未配置";
  elements.codingCapability.className = `status-chip ${modelReady ? "ready" : "failed"}`;
  elements.codingStartButton.disabled = !modelReady;
  elements.codingWebToggle.disabled = !webReady;
  if (!webReady) elements.codingWebToggle.checked = false;
}

/** 读取最近编程会话，并保留当前正在查看的会话。 */
async function refreshCodingSessions() {
  state.codingSessions = await api("/api/coding/sessions");
  elements.codingSessionSelect.innerHTML = state.codingSessions.length
    ? state.codingSessions
        .map(
          (session) =>
            `<option value="${session.session_id}">${escapeHtml(shortPath(session.repository_root))} · ${escapeHtml(session.status)} · ${formatDate(session.updated_at)}</option>`,
        )
        .join("")
    : '<option value="">还没有编程会话</option>';
  if (state.codingSession) {
    elements.codingSessionSelect.value = state.codingSession.session_id;
  }
}

/** 创建绑定隔离 Worktree 的编程会话，并等待 Agent 完成本轮修改和验证。 */
async function startCodingSession(event) {
  event.preventDefault();
  const repository = elements.codingRepositoryInput.value.trim();
  const instruction = elements.codingInstructionInput.value.trim();
  if (!repository || !instruction) {
    showToast("请填写仓库路径和编程需求。", true);
    return;
  }
  try {
    setLoading(true, "编程 Agent 正在工作", "读取代码、修改并运行预定义验证…");
    const session = await api("/api/coding/sessions", {
      method: "POST",
      body: JSON.stringify({
        repository,
        instruction,
        run_tests: elements.codingTestsToggle.checked,
        run_ruff: elements.codingRuffToggle.checked,
        allow_web_search: elements.codingWebToggle.checked,
      }),
    });
    renderCodingSession(session);
    await refreshCodingSessions();
    showToast(session.status === "ready" ? "本轮修改与验证已完成。" : "本轮未完成，请查看错误后继续返工。", session.status !== "ready");
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 把用户补充要求交给同一会话，在原 Worktree 修改结果上继续返工。 */
async function continueCodingSession(event) {
  event.preventDefault();
  if (!state.codingSession) return;
  const message = elements.codingFollowupInput.value.trim();
  if (!message) {
    showToast("请先输入补充要求。", true);
    return;
  }
  try {
    setLoading(true, "Agent 正在继续返工", "恢复同一会话和代码状态并重新验证…");
    const session = await api(
      `/api/coding/sessions/${state.codingSession.session_id}/messages`,
      { method: "POST", body: JSON.stringify({ message }) },
    );
    elements.codingFollowupInput.value = "";
    renderCodingSession(session);
    await refreshCodingSessions();
    showToast(session.status === "ready" ? "返工完成。" : "返工未完成，请查看验证结果。", session.status !== "ready");
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 读取历史编程会话，查看消息、Diff 和验证结果，不会调用模型。 */
async function loadCodingSession(sessionId) {
  if (!sessionId) return;
  try {
    setLoading(true, "正在读取编程会话", "加载消息、验证结果和累计 Diff…");
    renderCodingSession(await api(`/api/coding/sessions/${sessionId}`));
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 最终验证后把当前累计修改写回原仓库。 */
async function applyCodingSession() {
  const session = state.codingSession;
  if (!session || !window.confirm("将重新验证并把当前修改写回原仓库。是否继续？")) return;
  try {
    setLoading(true, "正在最终验证并写回", "验证通过后才会修改原仓库…");
    const updated = await api(`/api/coding/sessions/${session.session_id}/apply`, {
      method: "POST",
    });
    renderCodingSession(updated);
    await refreshCodingSessions();
    showToast("修改已写回原仓库，需要时可以撤销。 ");
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 撤销本会话写回的修改；文件被用户继续编辑时后端会拒绝撤销。 */
async function undoCodingSession() {
  const session = state.codingSession;
  if (!session || !window.confirm("撤销该编程会话已经写回的全部修改？")) return;
  try {
    setLoading(true, "正在安全撤销", "检查文件未被继续修改后反向应用 Diff…");
    const updated = await api(`/api/coding/sessions/${session.session_id}/undo`, {
      method: "POST",
    });
    renderCodingSession(updated);
    await refreshCodingSessions();
    showToast("本会话写回的修改已撤销。 ");
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 渲染编程消息、验证、网页来源、Diff，并按状态控制返工、写回和撤销按钮。 */
function renderCodingSession(session) {
  state.codingSession = session;
  elements.codingSession.classList.remove("hidden");
  elements.codingSessionTitle.textContent = `编程会话 · ${shortPath(session.repository_root)}`;
  elements.codingSessionMeta.textContent = `${session.status} · ${session.session_id.slice(0, 10)} · 修改 ${session.changed_files.length} 个文件`;
  elements.codingMessages.innerHTML = (session.messages || [])
    .map(
      (message) => `
        <article class="coding-message ${message.role}">
          <strong>${message.role === "user" ? "你" : "编程 Agent"}</strong>
          <div>${message.role === "assistant" ? renderSafeMarkdown(message.content) : escapeHtml(message.content)}</div>
        </article>`,
    )
    .join("");
  elements.codingMessages.scrollTop = elements.codingMessages.scrollHeight;
  const checks = session.verification?.checks || [];
  elements.codingChecks.innerHTML = checks.length
    ? checks
        .map(
          (check) => `<span class="check ${check.passed ? "pass" : "fail"}">${check.passed ? "PASS" : "FAIL"} · ${escapeHtml(check.name)}</span>`,
        )
        .join("")
    : '<p class="empty-mini">本轮还没有验证结果</p>';
  const sources = (session.sources || [])
    .map((source) => {
      const url = safeHttpUrl(source.url);
      return url
        ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(source.title)}</a>`
        : "";
    })
    .filter(Boolean);
  elements.codingSources.innerHTML = sources.length
    ? `<div class="coding-sources"><strong>本会话参考来源</strong>${sources.join("")}</div>`
    : '<p class="empty-mini">本会话没有使用网页资料</p>';
  elements.codingDiff.textContent = session.diff || "还没有代码差异。";
  const canContinue = ["ready", "failed", "verification_failed"].includes(session.status);
  elements.codingFollowupInput.disabled = !canContinue;
  elements.codingFollowupForm.querySelector("button").disabled = !canContinue;
  elements.codingApplyButton.disabled = session.status !== "ready" || !session.diff;
  elements.codingUndoButton.disabled = session.status !== "applied";
  elements.codingSessionSelect.value = session.session_id;
}

/** 并行读取服务能力，再加载审查历史和编程会话历史。 */
async function initialize() {
  try {
    const [health, runtimes, config] = await Promise.all([
      api("/health"),
      api("/api/runtimes"),
      api("/api/config"),
    ]);
    elements.serviceState.classList.add("online");
    elements.serviceState.querySelector("span:last-child").textContent =
      `本地服务在线 · v${health.version}`;
    renderRuntimes(runtimes.runtimes);
    state.codingCapability = config.coding_agent;
    renderCodingCapability();
    if (config.demo_repository) {
      elements.repositoryInput.value = config.demo_repository;
      elements.codingRepositoryInput.value = config.demo_repository;
    }
    await Promise.all([refreshRuns(), refreshCodingSessions()]);
  } catch (error) {
    showToast(error.message, true);
    elements.serviceState.querySelector("span:last-child").textContent = "本地服务连接失败";
  }
}

/** 根据后端能力生成 Runtime 下拉框；未安装的实现只展示但不可选择。 */
function renderRuntimes(runtimes) {
  elements.runtimeSelect.innerHTML = "";
  const labels = {
    native: "Native · 自研 Agent",
    langgraph: "LangGraph · 循环状态图",
    claude_sdk: "Claude SDK · MCP Agent",
  };
  for (const runtime of runtimes) {
    const option = document.createElement("option");
    option.value = runtime.name;
    option.textContent = `${labels[runtime.name] || runtime.name}${
      runtime.available ? "" : "（未安装）"
    }`;
    option.disabled = !runtime.available;
    elements.runtimeSelect.append(option);
  }
}

/** 从后端刷新最近 Run，并重新绘制左侧历史列表。 */
async function refreshRuns() {
  state.runs = await api("/api/reviews");
  renderRunList();
}

/** 渲染最近 12 个 Run，并为每个条目绑定按需加载事件。 */
function renderRunList() {
  if (!state.runs.length) {
    elements.runList.innerHTML = '<div class="empty-mini">还没有审查记录</div>';
    return;
  }
  elements.runList.innerHTML = state.runs
    .slice(0, 12)
    .map(
      (run) => `
        <button class="run-item ${state.currentRun?.run_id === run.run_id ? "active" : ""}"
          type="button" data-run-id="${run.run_id}">
          <span class="run-item-top">
            <span>${escapeHtml(shortPath(run.repository_root))}</span>
            <span class="status-chip ${run.status}">${statusLabels[run.status] || run.status}</span>
          </span>
          <small>${run.findings.length} 个问题 · ${formatDate(run.updated_at)}</small>
        </button>
      `,
    )
    .join("");
  elements.runList.querySelectorAll("[data-run-id]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        setLoading(true, "正在读取任务", "加载审查证据与验证结果…");
        const run = await api(`/api/reviews/${button.dataset.runId}`);
        renderRun(run);
      } catch (error) {
        showToast(error.message, true);
      } finally {
        setLoading(false);
      }
    });
  });
}

/** 请求后端重建受控示例仓库，并把路径填入审查表单。 */
async function prepareDemo() {
  try {
    setLoading(true, "正在准备示例仓库", "创建一个独立的 Python Git 项目…");
    const result = await api("/api/demo/prepare", { method: "POST" });
    elements.repositoryInput.value = result.repository;
    showToast("示例仓库已准备好，可以开始只读审查。");
    await refreshRuns();
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 提交只读审查请求；浏览器不参与规则判断。 */
async function submitReview(event) {
  event.preventDefault();
  const repository = elements.repositoryInput.value.trim();
  if (!repository) {
    showToast("请先填写本地 Git 仓库路径。", true);
    return;
  }
  try {
    const workflowMode = elements.reviewModeSelect.value;
    if (
      workflowMode === "review_and_fix_all" &&
      !window.confirm(
        "一键模式会自动批准本轮全部可修复 Finding，并在隔离 Worktree 验证后写回。是否继续？",
      )
    ) {
      return;
    }
    setLoading(
      true,
      workflowMode === "review_and_fix_all" ? "正在审查并修复" : "正在进行只读审查",
      "中心 Agent 正在协调审查、结构化交接与验证…",
    );
    const run = await api("/api/reviews", {
      method: "POST",
      body: JSON.stringify({
        repository,
        scope: elements.scopeSelect.value,
        runtime: elements.runtimeSelect.value,
        include_ruff: elements.ruffToggle.checked,
        workflow_mode: workflowMode,
      }),
    });
    renderRun(run);
    await refreshRuns();
    showToast(
      workflowMode === "review_and_fix_all"
        ? `一键流程完成：发现 ${run.findings.length} 个问题。`
        : `审查完成：发现 ${run.findings.length} 个问题。`,
    );
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 将一个完整 ReviewRun 分发给流程、指标、Finding、Patch 等子视图。 */
function renderRun(run) {
  state.currentRun = run;
  elements.resultEmpty.classList.add("hidden");
  elements.resultContent.classList.remove("hidden");
  elements.runTitle.textContent = statusLabels[run.status] || "审查任务";
  elements.runMeta.textContent = `${run.runtime_used} · ${run.branch} · ${run.commit_sha.slice(0, 12)} · ${run.run_id.slice(0, 8)}`;
  elements.reportLink.href = `/api/reviews/${run.run_id}/report`;

  renderPipeline(run.status);
  renderMetrics(run);
  renderFindings(run);
  renderCoordinator(run);
  renderPatch(run.patch);
  renderRunList();
  document.querySelector("#resultPanel").scrollIntoView({ behavior: "smooth", block: "start" });
}

/** 原样渲染中心 Agent 消息；结构化 Finding 仍由 renderFindings 独立负责。 */
function renderCoordinator(run) {
  const messages = run.coordinator_messages || [];
  elements.coordinatorMessages.innerHTML = messages.length
    ? messages
        .map(
          (message) => `
            <div class="coordinator-message ${message.role === "user" ? "user" : "assistant"}">
              <strong>${message.role === "user" ? "你" : "中心 Agent"}</strong>
              <div>${renderSafeMarkdown(message.content)}</div>
              ${
                message.finding_ids?.length
                  ? `<small>关联 Finding：${message.finding_ids.map(escapeHtml).join("、")}</small>`
                  : ""
              }
            </div>
          `,
        )
        .join("")
    : '<div class="empty-mini">还没有中心 Agent 对话。</div>';
  elements.coordinatorMessages.scrollTop = elements.coordinatorMessages.scrollHeight;
}

/** 把追问和当前勾选 Finding ID交给只读中心 Agent，不触发修复。 */
async function askCoordinator(event) {
  event.preventDefault();
  if (!state.currentRun) return;
  const message = elements.coordinatorInput.value.trim();
  if (!message) return;
  try {
    setLoading(true, "中心 Agent 正在读取证据", "正在读取 Finding、Diff 和验证结果…");
    const run = await api(`/api/reviews/${state.currentRun.run_id}/messages`, {
      method: "POST",
      body: JSON.stringify({
        message,
        finding_ids: selectedFindingIds(),
      }),
    });
    elements.coordinatorInput.value = "";
    renderRun(run);
    await refreshRuns();
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 按 RunStatus 映射五阶段进度条；仅用于展示，不驱动后端状态。 */
function renderPipeline(status) {
  const stages = ["review", "evidence", "approval", "repair", "verify"];
  const completedByStatus = {
    reviewing: 0,
    awaiting_approval: 2,
    review_complete: 2,
    fixing: 3,
    fixed: 5,
    verification_failed: 5,
    apply_failed: 5,
    reverted: 5,
    failed: 1,
  };
  const completed = completedByStatus[status] ?? 0;
  document.querySelectorAll("#pipeline li").forEach((item, index) => {
    item.classList.toggle("complete", index < completed);
    item.classList.toggle("active", index === completed && completed < stages.length);
  });
}

/** 从结构化 Finding 计算总数、高风险数、可审批数和 Commit 摘要。 */
function renderMetrics(run) {
  const highRisk = run.findings.filter((item) =>
    ["critical", "high"].includes(item.severity),
  ).length;
  const fixable = run.findings.filter((item) => item.auto_fixable).length;
  const metrics = [
    ["Finding 总数", run.findings.length, ""],
    ["高风险", highRisk, ""],
    ["可审批修复", fixable, ""],
    ["Commit", run.commit_sha.slice(0, 12), "small-value"],
  ];
  elements.metrics.innerHTML = metrics
    .map(
      ([label, value, className]) => `
        <div class="metric">
          <span>${label}</span>
          <strong class="${className}">${escapeHtml(String(value))}</strong>
        </div>
      `,
    )
    .join("");
}

/** 渲染 Finding 列表，并恢复重绘前已选择的复选框。 */
function renderFindings(run) {
  const selectedBeforeRender = new Set(selectedFindingIds());
  if (!run.findings.length) {
    elements.findingList.innerHTML =
      '<div class="empty-mini">当前规则没有发现问题，仍建议结合业务测试复核。</div>';
    elements.approveButton.disabled = true;
    elements.selectionHint.textContent = "没有可审批修复的问题";
    return;
  }
  elements.findingList.innerHTML = run.findings
    .map((finding) => {
      const copy = localizeFinding(finding);
      return `
        <article class="finding-card severity-${finding.severity}">
          <input class="finding-select" type="checkbox"
            aria-label="选择 ${escapeHtml(copy.title)}"
            data-finding-id="${finding.finding_id}"
            ${finding.auto_fixable && run.status === "awaiting_approval" ? "" : "disabled"} />
          <div>
            <div class="finding-top">
              <h4>${escapeHtml(copy.title)}</h4>
              <span class="severity ${finding.severity}">
                ${severityLabels[finding.severity] || finding.severity} · ${finding.rule_id}
              </span>
            </div>
            <p class="finding-location">${escapeHtml(finding.file_path)}:${finding.line_start}</p>
            <p class="finding-description">${escapeHtml(copy.description)}</p>
            <div class="evidence">${escapeHtml(finding.evidence)}</div>
            <p class="finding-suggestion"><strong>建议：</strong>${escapeHtml(copy.suggestion)}</p>
            ${
              finding.source === "agent_semantic"
                ? '<span class="fix-note">Agent 语义候选 · 证据已绑定代码</span>'
                : ""
            }
            ${
              finding.auto_fixable
                ? `<span class="fix-note">${
                    finding.metadata?.fix_strategy === "agent"
                      ? "支持审批后 Agent Patch 与验证重试"
                      : "支持审批后确定性修复"
                  }</span>`
                : ""
            }
          </div>
        </article>
      `;
    })
    .join("");
  elements.findingList.querySelectorAll(".finding-select").forEach((checkbox) => {
    checkbox.checked = selectedBeforeRender.has(checkbox.dataset.findingId);
    checkbox.addEventListener("change", updateApprovalState);
  });
  updateApprovalState();
}

/** 只接受 http/https URL，拒绝 javascript: 等危险协议。 */
function safeHttpUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

/** 为来源排序计算展示权重：官方 0、维护者 1、普通网页 2。 */
function sourceAuthorityScore(source) {
  if (source.source_type === "official") return 0;
  if (source.source_type === "maintainer") return 1;
  try {
    const hostname = new URL(source.url).hostname.toLowerCase();
    if (
      hostname.endsWith("python.org") ||
      hostname.endsWith("nist.gov") ||
      hostname.endsWith("cve.org") ||
      hostname.endsWith("mitre.org") ||
      hostname.endsWith("readthedocs.io")
    ) {
      return 0;
    }
    if (hostname === "github.com") return 1;
  } catch {
    return 3;
  }
  return 2;
}

/** 根据 Run 状态和勾选数量控制审批按钮，不替代后端审批校验。 */
function updateApprovalState() {
  const selected = selectedFindingIds();
  const canApprove = state.currentRun?.status === "awaiting_approval" && selected.length > 0;
  elements.approveButton.disabled = !canApprove;
  elements.selectionHint.textContent = selected.length
    ? `已选择 ${selected.length} 个可修复问题`
    : state.currentRun?.status === "awaiting_approval"
      ? "勾选可安全修复的问题"
      : "当前任务不在审批阶段";
}

/** 收集用户当前明确勾选的 finding_id。 */
function selectedFindingIds() {
  return [...elements.findingList.querySelectorAll(".finding-select:checked")].map(
    (checkbox) => checkbox.dataset.findingId,
  );
}

/** 二次确认后提交 ApprovalRequest，并展示隔离修复和验证结果。 */
async function approveSelected() {
  const findingIds = selectedFindingIds();
  if (!state.currentRun || !findingIds.length) return;
  const confirmed = window.confirm(
    `将批准 ${findingIds.length} 个问题。\n系统会在隔离 Worktree 修复和验证，通过后写回原仓库。是否继续？`,
  );
  if (!confirmed) return;
  try {
    setLoading(true, "正在隔离修复并验证", "生成补丁，随后运行 pytest 与 Ruff…");
    const run = await api(`/api/reviews/${state.currentRun.run_id}/approve`, {
      method: "POST",
      body: JSON.stringify({
        finding_ids: findingIds,
        run_tests: true,
        run_ruff: true,
      }),
    });
    renderRun(run);
    await refreshRuns();
    const passed = run.patch?.verification?.passed;
    showToast(
      passed && run.patch?.applied_to_repository
        ? "补丁验证通过并已写回原仓库，可随时撤销。"
        : "补丁生成了，但验证或写回未完成。",
      !(passed && run.patch?.applied_to_repository),
    );
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setLoading(false);
  }
}

/** 渲染验证 Badge、各项检查和最终 Git Diff。 */
function renderPatch(patch) {
  if (!patch) {
    elements.patchSection.classList.add("hidden");
    return;
  }
  elements.patchSection.classList.remove("hidden");
  const passed = Boolean(patch.verification?.passed);
  elements.verificationBadge.className = `verification-badge ${passed ? "pass" : "fail"}`;
  elements.verificationBadge.textContent = passed ? "验证通过" : "验证失败";
  elements.checkList.innerHTML = (patch.verification?.checks || [])
    .map(
      (check) => `
        <span class="check ${check.passed ? "pass" : "fail"}">
          ${check.passed ? "PASS" : "FAIL"} · ${escapeHtml(check.name)}
          · ${check.duration_ms} ms
        </span>
      `,
    )
    .join("");
  elements.diffOutput.textContent = patch.diff || "没有产生代码差异。";
}

/** 使用浏览器剪贴板 API 复制 Diff。 */
async function copyDiff() {
  const text = elements.diffOutput.textContent;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Diff 已复制。");
  } catch {
    showToast("浏览器没有授予剪贴板权限。", true);
  }
}

/** 控制全屏加载层，避免重复提交长耗时请求。 */
function setLoading(visible, title = "", message = "") {
  elements.loadingOverlay.classList.toggle("hidden", !visible);
  if (title) elements.loadingTitle.textContent = title;
  if (message) elements.loadingMessage.textContent = message;
}

let toastTimer;
/** 显示自动消失的成功或错误提示。 */
function showToast(message, error = false) {
  window.clearTimeout(toastTimer);
  elements.toast.textContent = message;
  elements.toast.className = `toast${error ? " error" : ""}`;
  toastTimer = window.setTimeout(() => elements.toast.classList.add("hidden"), 4200);
}

/** 从绝对路径中提取末级目录名，用于历史列表紧凑展示。 */
function shortPath(path) {
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  return parts.at(-1) || path;
}

/** 使用中文本地格式显示 Run 时间。 */
function formatDate(value) {
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

/** 为内置规则和 Ruff 规则生成稳定中文文案。 */
function localizeFinding(finding) {
  if (builtInFindingCopy[finding.rule_id]) {
    return builtInFindingCopy[finding.rule_id];
  }
  if (finding.rule_id.startsWith("RUFF-")) {
    const code = finding.rule_id.replace("RUFF-", "");
    let category = "代码规范";
    if (code.startsWith("S")) category = "安全";
    else if (code.startsWith("B")) category = "潜在错误";
    else if (code.startsWith("F")) category = "名称、导入或正确性";
    else if (code.startsWith("I")) category = "导入顺序";
    else if (code.startsWith("UP")) category = "Python 语法升级";
    return {
      title: `Ruff ${category}检查未通过`,
      description: `静态检查工具发现代码不符合规则 ${code}，需要结合对应代码确认影响。`,
      suggestion: "根据规则编号检查对应代码；确认不改变业务行为后再应用修改。",
    };
  }
  return {
    title: finding.title,
    description: finding.description,
    suggestion: finding.suggestion,
  };
}

/** 将受限 Markdown 转成安全 HTML；代码块、标题、列表和引用由本函数显式处理。 */
function renderSafeMarkdown(markdown) {
  let normalized = String(markdown).replaceAll("\r\n", "\n");
  const firstHeading = normalized.search(/^#\s+/m);
  if (firstHeading > 0) normalized = normalized.slice(firstHeading);
  const lines = normalized.split("\n");
  const output = [];
  let listType = null;
  let inCodeBlock = false;
  let codeLines = [];

  // 内部状态机保证 ul/ol 在段落或其他结构开始前正确闭合。
  const closeList = () => {
    if (listType) output.push(`</${listType}>`);
    listType = null;
  };

  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    if (line.trim().startsWith("```")) {
      closeList();
      if (inCodeBlock) {
        output.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
        codeLines = [];
      }
      inCodeBlock = !inCodeBlock;
      continue;
    }
    if (inCodeBlock) {
      codeLines.push(rawLine);
      continue;
    }
    if (!line.trim()) {
      closeList();
      continue;
    }
    if (/^---+$/.test(line.trim())) {
      closeList();
      output.push("<hr>");
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      closeList();
      const level = Math.min(heading[1].length + 1, 5);
      output.push(`<h${level}>${renderMarkdownInline(heading[2])}</h${level}>`);
      continue;
    }

    const unordered = line.match(/^\s*[-*]\s+(.+)$/);
    const ordered = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (unordered || ordered) {
      const nextType = unordered ? "ul" : "ol";
      if (listType !== nextType) {
        closeList();
        output.push(`<${nextType}>`);
        listType = nextType;
      }
      output.push(`<li>${renderMarkdownInline((unordered || ordered)[1])}</li>`);
      continue;
    }

    closeList();
    if (line.startsWith("> ")) {
      output.push(`<blockquote>${renderMarkdownInline(line.slice(2))}</blockquote>`);
    } else if (line.includes("|") && line.trim().startsWith("|")) {
      output.push(`<div class="markdown-table-line">${renderMarkdownInline(line)}</div>`);
    } else {
      output.push(`<p>${renderMarkdownInline(line)}</p>`);
    }
  }
  if (inCodeBlock && codeLines.length) {
    output.push(`<pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre>`);
  }
  closeList();
  return output.join("");
}

/** 渲染 Markdown 行内粗体、代码和安全链接。 */
function renderMarkdownInline(value) {
  let rendered = escapeHtml(value);
  rendered = rendered.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  rendered = rendered.replace(/`([^`]+)`/g, "<code>$1</code>");
  rendered = rendered.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_match, label, url) => {
    const safeUrl = safeHttpUrl(url);
    return safeUrl
      ? `<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">${label}</a>`
      : label;
  });
  return rendered;
}

/** 对所有动态文本做 HTML 转义，是 innerHTML 模板的基础安全边界。 */
function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

// 页面事件入口集中放在文件末尾，方便确认哪些用户操作会触发网络或状态变化。
elements.reviewForm.addEventListener("submit", submitReview);
elements.prepareDemoButton.addEventListener("click", prepareDemo);
elements.refreshRunsButton.addEventListener("click", async () => {
  try {
    await refreshRuns();
    showToast("任务列表已刷新。");
  } catch (error) {
    showToast(error.message, true);
  }
});
elements.approveButton.addEventListener("click", approveSelected);
// 追问入口只调用中心 Agent 的只读消息 API。
elements.coordinatorForm.addEventListener("submit", askCoordinator);
elements.copyDiffButton.addEventListener("click", copyDiff);
// 编程模式所有用户动作仍只调用后端 API，浏览器不直接读写仓库。
elements.codingForm.addEventListener("submit", startCodingSession);
elements.codingFollowupForm.addEventListener("submit", continueCodingSession);
elements.codingApplyButton.addEventListener("click", applyCodingSession);
elements.codingUndoButton.addEventListener("click", undoCodingSession);
elements.codingSessionSelect.addEventListener("change", (event) => {
  loadCodingSession(event.target.value);
});

initialize();
