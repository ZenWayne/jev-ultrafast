const $ = (id) => document.getElementById(id);

const TERMINAL_STATUSES = new Set(["passed", "failed", "blocked", "cancelled"]);
const REMEMBERED_USER_KEY = "jev_workbench_last_username";

const state = {
  authenticated: false,
  username: null,
  csrfToken: null,
  environments: [],
  playbooks: [],
  profiles: [],
  runs: [],
  suites: [],
  activeRunId: null,
  activeRun: null,
  steps: [],
  live: {
    elements: [],
    pending_decision: null,
    latest_frame_url: null,
    telemetry: null,
  },
  selectedStepIndex: null, // null means follow Live
  hoveredElementIndex: null,
  activeTab: "verifiers",
  eventSource: null,
  suitePollTimer: null,
};

function escapeHtml(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
}

function formatPct(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const pct = value * 100;
  return `${pct < 1 && pct > 0 ? pct.toFixed(1) : Math.round(pct)}%`;
}

function formatDuration(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function statusPillClass(status) {
  switch (String(status || "").toLowerCase()) {
    case "passed":
    case "pass":
      return "ok";
    case "running":
    case "queued":
      return "accent";
    case "paused":
      return "warn";
    case "failed":
    case "fail":
    case "blocked":
      return "danger";
    default:
      return "neutral";
  }
}

function showGlobalError(message) {
  const el = $("global-banner");
  if (!message) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.textContent = message;
  el.hidden = false;
}

function showLoginError(message) {
  const el = $("login-error");
  if (!message) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.textContent = message;
  el.hidden = false;
}

async function apiFetch(path, { method = "GET", body = null, skipAuthRedirect = false } = {}) {
  const headers = {};
  if (body !== null) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && method !== "HEAD" && state.csrfToken) {
    headers["X-CSRF-Token"] = state.csrfToken;
  }
  const resp = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    body: body !== null ? JSON.stringify(body) : undefined,
  });
  let payload = {};
  try {
    payload = await resp.json();
  } catch {
    payload = {};
  }
  if (resp.status === 401 && !skipAuthRedirect) {
    enterLoginView("登录会话已失效，请重新登录。");
    throw new Error(payload.error || "Authentication required");
  }
  if (!resp.ok) {
    const err = new Error(payload.error || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

function closeStream() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  updateSseIndicator("IDLE", "neutral");
}

function stopSuitePolling() {
  if (state.suitePollTimer) {
    clearInterval(state.suitePollTimer);
    state.suitePollTimer = null;
  }
}

function updateSseIndicator(text, tone = "neutral") {
  const el = $("sse-indicator");
  el.textContent = text;
  el.className = `pill ${tone}`;
}

function enterLoginView(errorMessage = "") {
  closeStream();
  stopSuitePolling();
  state.authenticated = false;
  state.username = null;
  state.csrfToken = null;
  $("app-view").hidden = true;
  $("login-view").hidden = false;
  const savedUser = localStorage.getItem(REMEMBERED_USER_KEY);
  if (savedUser && !$("login-username").value) {
    $("login-username").value = savedUser;
  }
  showLoginError(errorMessage);
}

async function enterAppView(session) {
  state.authenticated = true;
  state.username = session.username;
  state.csrfToken = session.csrf_token;
  $("user-badge").textContent = `@${session.username}`;
  $("login-view").hidden = true;
  $("app-view").hidden = false;
  showGlobalError("");
  await loadInitialData();
}

async function loadInitialData() {
  try {
    const [envRes, pbRes, profRes, runsRes, suitesRes] = await Promise.all([
      apiFetch("/api/environments"),
      apiFetch("/api/playbooks"),
      apiFetch("/api/profiles"),
      apiFetch("/api/runs?limit=50"),
      apiFetch("/api/suites?limit=20"),
    ]);
    state.environments = envRes.environments || [];
    state.playbooks = pbRes.playbooks || [];
    state.profiles = profRes.profiles || [];
    state.runs = runsRes.runs || [];
    state.suites = suitesRes.suite_runs || [];
    renderComposerOptions();
    renderHistoryTab();
    ensureSuitePolling();

    if (!state.activeRunId && state.runs.length > 0) {
      await selectRun(state.runs[0].id);
    } else {
      renderAll();
    }
  } catch (err) {
    showGlobalError(`加载工作台数据失败：${err.message}`);
  }
}

function renderComposerOptions() {
  const envSelect = $("env-select");
  const prevEnv = envSelect.value;
  envSelect.innerHTML =
    '<option value="">直接输入目标 URL（不使用环境模板）</option>' +
    state.environments
      .map(
        (env) =>
          `<option value="${escapeHtml(env.id)}">${escapeHtml(env.name)} (${escapeHtml(env.base_url)})</option>`,
      )
      .join("");
  if (prevEnv && state.environments.some((e) => e.id === prevEnv)) {
    envSelect.value = prevEnv;
  } else if (!prevEnv && state.environments.length > 0) {
    envSelect.value = state.environments[0].id;
  }

  const pbSelect = $("playbook-select");
  const prevPb = pbSelect.value;
  pbSelect.innerHTML =
    '<option value="">自由自然语言指令（自定义）</option>' +
    state.playbooks
      .map(
        (pb) =>
          `<option value="${escapeHtml(pb.id)}">[${escapeHtml(pb.category)}] ${escapeHtml(pb.name)}</option>`,
      )
      .join("");
  if (prevPb && state.playbooks.some((p) => p.id === prevPb)) {
    pbSelect.value = prevPb;
  }

  const profSelect = $("profile-select");
  const prevProf = profSelect.value;
  profSelect.innerHTML =
    '<option value="">全新匿名会话（不加载 Profile）</option>' +
    state.profiles
      .map((p) => {
        const pid = typeof p === "string" ? p : p.profile_id || p.id || "";
        return `<option value="${escapeHtml(pid)}">${escapeHtml(pid)}</option>`;
      })
      .join("");
  if (prevProf) {
    profSelect.value = prevProf;
  }

  syncComposerHints();
}

function syncComposerHints() {
  const envId = $("env-select").value;
  const pbId = $("playbook-select").value;
  const env = state.environments.find((e) => e.id === envId) || null;
  const pb = state.playbooks.find((p) => p.id === pbId) || null;

  if (env) {
    $("target-url").placeholder = `${env.base_url}（留空则使用环境/模板默认路径）`;
    if (env.default_profile_id && !$("profile-select").value) {
      const exists = [...$("profile-select").options].some((o) => o.value === env.default_profile_id);
      if (exists) $("profile-select").value = env.default_profile_id;
    }
  } else {
    $("target-url").placeholder = "http://127.0.0.1:3000/studio";
  }

  if (pb) {
    $("playbook-hint").textContent = pb.description || `模板路径：${pb.url_path}`;
    if (pb.id === "custom-freeform") {
      if ($("goal-input").dataset.playbookId !== pb.id) {
        $("goal-input").value = "";
        $("goal-input").dataset.playbookId = pb.id;
        $("goal-input").dataset.userEdited = "";
      }
      $("target-url").placeholder = env
        ? `${env.base_url.replace(/\/$/, "")}/studio 或完整目标 URL`
        : "http://127.0.0.1:3000/studio（必填）";
    } else if (!$("goal-input").dataset.userEdited || $("goal-input").dataset.playbookId !== pb.id) {
      $("goal-input").value = pb.goal_template || "";
      $("goal-input").dataset.playbookId = pb.id;
      $("goal-input").dataset.userEdited = "";
    }
    if (pb.url_path && pb.url_path !== "{{TARGET_URL}}") {
      $("target-url").placeholder = `${env ? env.base_url.replace(/\/$/, "") : ""}${pb.url_path}`;
    }
    if (pb.default_variables && Object.keys(pb.default_variables).length > 0 && !$("variables-json").value.trim()) {
      $("variables-json").placeholder = JSON.stringify(pb.default_variables);
    }
  } else {
    $("playbook-hint").textContent = "直接描述目标，Jev 将基于观测索引自动执行";
    $("goal-input").dataset.playbookId = "";
  }
}

async function selectRun(runId) {
  closeStream();
  state.activeRunId = runId;
  state.selectedStepIndex = null;
  state.hoveredElementIndex = null;
  showGlobalError("");
  try {
    const detail = await apiFetch(`/api/runs/${encodeURIComponent(runId)}`);
    if (state.activeRunId !== runId) return;
    applyRunSnapshot(detail);
    if (state.activeRun && !TERMINAL_STATUSES.has(state.activeRun.status)) {
      connectRunStream(runId);
    } else {
      updateSseIndicator("COMPLETED", statusPillClass(state.activeRun?.status));
    }
  } catch (err) {
    if (state.activeRunId !== runId) return;
    showGlobalError(`读取运行详情失败：${err.message}`);
  }
}

function applyRunSnapshot(detail) {
  if (!detail || !detail.run) return;
  state.activeRun = detail.run;
  state.steps = Array.isArray(detail.steps) ? detail.steps : [];
  state.live = detail.live || {
    elements: [],
    pending_decision: null,
    latest_frame_url: null,
    telemetry: null,
  };
  upsertRunSummary(detail.run);
  renderAll();
}

function upsertRunSummary(run) {
  if (!run || !run.id) return;
  const idx = state.runs.findIndex((r) => r.id === run.id);
  if (idx >= 0) {
    state.runs[idx] = run;
  } else {
    state.runs.unshift(run);
  }
}

function connectRunStream(runId) {
  closeStream();
  updateSseIndicator("CONNECTING", "warn");
  const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`);
  state.eventSource = es;

  es.onopen = () => {
    updateSseIndicator("SSE LIVE", "ok");
  };

  es.addEventListener("snapshot", (ev) => {
    try {
      applyRunSnapshot(JSON.parse(ev.data));
    } catch {
      /* ignore malformed frame */
    }
  });

  es.addEventListener("status", (ev) => {
    try {
      const { run } = JSON.parse(ev.data);
      if (run) {
        state.activeRun = run;
        upsertRunSummary(run);
        renderAll();
      }
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("prediction", (ev) => {
    try {
      const data = JSON.parse(ev.data);
      state.live.elements = data.elements || state.live.elements;
      state.live.pending_decision = data.decision || null;
      if (data.frame_url) {
        state.live.latest_frame_url = data.frame_url;
      }
      renderWorkspace();
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("step", (ev) => {
    try {
      const { step } = JSON.parse(ev.data);
      if (!step) return;
      const existingIdx = state.steps.findIndex((s) => s.step_index === step.step_index);
      if (existingIdx >= 0) {
        state.steps[existingIdx] = step;
      } else {
        state.steps.push(step);
        state.steps.sort((a, b) => a.step_index - b.step_index);
      }
      state.live.pending_decision = null;
      if (step.elements_summary) state.live.elements = step.elements_summary;
      if (step.frame_url) state.live.latest_frame_url = step.frame_url;
      renderAll();
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("telemetry", (ev) => {
    try {
      const { telemetry } = JSON.parse(ev.data);
      if (telemetry) {
        state.live.telemetry = telemetry;
        renderDiagnostics();
      }
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("verdict", (ev) => {
    try {
      const { verdict } = JSON.parse(ev.data);
      if (verdict && state.activeRun) {
        state.activeRun = { ...state.activeRun, verdict };
        renderDiagnostics();
      }
    } catch {
      /* ignore */
    }
  });

  es.addEventListener("done", (ev) => {
    try {
      const { run } = JSON.parse(ev.data);
      if (run) {
        state.activeRun = run;
        upsertRunSummary(run);
      }
    } catch {
      /* ignore */
    }
    closeStream();
    updateSseIndicator("DONE", statusPillClass(state.activeRun?.status));
    renderAll();
    refreshHistoryLists();
  });

  es.onerror = () => {
    if (state.eventSource !== es) return;
    if (state.activeRun && TERMINAL_STATUSES.has(state.activeRun.status)) {
      closeStream();
      return;
    }
    if (es.readyState === EventSource.CLOSED) {
      closeStream();
      updateSseIndicator("DISCONNECTED", "danger");
      apiFetch("/api/auth/me").catch(() => {
        /* 401 redirects to login via apiFetch; other errors keep DISCONNECTED state */
      });
      return;
    }
    updateSseIndicator("RECONNECTING", "warn");
  };
}

function getViewedState() {
  const run = state.activeRun;
  const steps = state.steps;
  const isLiveMode = state.selectedStepIndex === null;
  const latestStep = steps.length > 0 ? steps[steps.length - 1] : null;
  const step = isLiveMode
    ? latestStep
    : steps[Math.max(0, Math.min(state.selectedStepIndex, steps.length - 1))] || null;

  const isRunning = Boolean(run && !TERMINAL_STATUSES.has(run.status));
  const useLivePending = isLiveMode && isRunning && Boolean(state.live.pending_decision);

  const elements = useLivePending
    ? state.live.elements || []
    : step?.elements_summary || state.live.elements || [];
  const decision = useLivePending ? state.live.pending_decision : step?.decision || null;
  const frameUrl = useLivePending
    ? state.live.latest_frame_url || step?.frame_url || null
    : step?.frame_url || state.live.latest_frame_url || null;

  return {
    run,
    step,
    isLiveMode,
    isRunning,
    elements,
    decision,
    frameUrl,
  };
}

function renderAll() {
  renderRunToolbar();
  renderWorkspace();
  renderDiagnostics();
  renderHistoryTab();
}

function renderRunToolbar() {
  const run = state.activeRun;
  const dot = $("run-status-dot");
  const badge = $("run-status-badge");
  const viewBadge = $("view-mode-badge");

  if (!run) {
    $("run-title").textContent = "尚未选择或启动测试任务";
    $("run-meta").textContent = "启动新任务，或在下方「历史运行与套件」中选择任意记录回放。";
    dot.className = "status-dot idle";
    badge.className = "pill neutral";
    badge.textContent = "IDLE";
    viewBadge.hidden = true;
    $("btn-pause").disabled = true;
    $("btn-resume").disabled = true;
    $("btn-step-exec").disabled = true;
    $("btn-step-skip").disabled = true;
    $("btn-cancel").disabled = true;
    return;
  }

  $("run-title").textContent = run.title || run.id;
  const metaParts = [
    run.id,
    run.mode === "step" ? "单步模式" : "自动模式",
    run.target_url,
    run.elapsed_ms ? formatDuration(run.elapsed_ms) : null,
    run.stop_reason ? `stop: ${run.stop_reason}` : null,
  ].filter(Boolean);
  $("run-meta").textContent = metaParts.join(" · ");

  dot.className = `status-dot ${run.status}`;
  badge.className = `pill ${statusPillClass(run.status)}`;
  badge.textContent = run.status;

  const isReplay = state.selectedStepIndex !== null;
  viewBadge.hidden = !isReplay;
  if (isReplay) {
    const replayStep = state.steps[state.selectedStepIndex];
    viewBadge.className = "pill warn";
    viewBadge.textContent = `REPLAY #${replayStep?.step_index ?? state.selectedStepIndex}`;
  }

  const isTerminal = TERMINAL_STATUSES.has(run.status);
  $("btn-pause").disabled = isTerminal || run.status !== "running";
  $("btn-resume").disabled = isTerminal || run.status !== "paused";
  $("btn-step-exec").disabled = isTerminal || run.status !== "paused";
  $("btn-step-skip").disabled = isTerminal || run.status !== "paused";
  $("btn-cancel").disabled = isTerminal;
}

function renderWorkspace() {
  const { run, step, isLiveMode, isRunning, elements, decision, frameUrl } = getViewedState();

  $("viewport-url").textContent = step?.url || run?.target_url || "等待浏览器页面帧…";
  $("viewport-page-title").textContent = step?.page_title || run?.title || "—";
  $("viewport-live-tag").textContent = isLiveMode ? (isRunning ? "LIVE" : "FINAL") : `STEP #${step?.step_index ?? 0}`;

  if (step?.action) {
    const actText = step.action.action || step.action.kind || "";
    const typed = step.action.text ? ` “${step.action.text}”` : "";
    $("viewport-action-note").textContent = `${actText}${typed}`;
  } else {
    $("viewport-action-note").textContent = "DOM Snapshot → Indexed Choices → CDP";
  }

  const img = $("viewport-img");
  const empty = $("viewport-empty");
  if (frameUrl) {
    if (img.getAttribute("src") !== frameUrl) {
      img.setAttribute("src", frameUrl);
    }
    img.hidden = false;
    empty.hidden = true;
  } else {
    img.hidden = true;
    empty.hidden = false;
  }

  // Render [1], [2]... overlays
  const selectedIndex = decision?.target ? String(decision.target).split(":")[0] : null;
  const overlayEl = $("targets-overlay");
  overlayEl.hidden = !$("toggle-overlays").checked;
  overlayEl.innerHTML = elements
    .filter((el) => {
      if (!el || !el.box) return false;
      const b = el.box;
      return (
        Number.isFinite(Number(b.left_pct)) &&
        Number.isFinite(Number(b.top_pct)) &&
        Number.isFinite(Number(b.width_pct)) &&
        Number.isFinite(Number(b.height_pct))
      );
    })
    .map((el) => {
      const idx = String(el.index ?? el.id ?? "");
      const isHighlighted = idx === selectedIndex || idx === state.hoveredElementIndex;
      const b = el.box;
      return `<div class="target-box ${isHighlighted ? "selected" : ""}" data-index="${escapeHtml(idx)}" style="left:${Number(b.left_pct)}%;top:${Number(b.top_pct)}%;width:${Number(b.width_pct)}%;height:${Number(b.height_pct)}%"><span>${escapeHtml(idx)}</span></div>`;
    })
    .join("");

  // Playback controls
  const total = state.steps.length;
  const slider = $("step-slider");
  const currentPos = total === 0 ? 0 : isLiveMode ? total - 1 : Math.min(state.selectedStepIndex, total - 1);
  slider.max = String(Math.max(0, total - 1));
  slider.value = String(currentPos);
  slider.disabled = total <= 1;
  $("btn-prev-step").disabled = total === 0 || currentPos <= 0;
  $("btn-next-step").disabled = total === 0 || currentPos >= total - 1;
  $("btn-back-live").hidden = isLiveMode || !isRunning;
  $("step-counter").textContent = total > 0 ? `Step ${currentPos} / ${total - 1}` : "0 / 0";

  $("step-chips").innerHTML = state.steps
    .map((s, idx) => {
      const op = s.decision?.operation || s.action?.kind || "obs";
      const isActive = idx === currentPos;
      return `<button type="button" class="step-chip ${isActive ? "active" : ""}" data-step-pos="${idx}">#${s.step_index} ${escapeHtml(op)}</button>`;
    })
    .join("");

  // Decision Inspector
  $("elements-count").textContent = `${elements.length} 控件`;
  if (decision) {
    const targetSuffix = decision.target ? ` → [${decision.target}]` : "";
    $("decision-headline").textContent = `${decision.operation || "DECISION"}${targetSuffix}`;
    $("metric-op").textContent = decision.operation || "—";
    $("metric-conf").textContent = formatPct(decision.target_confidence ?? decision.confidence);
    $("metric-latency").textContent = `${decision.latency_ms ?? 0} ms`;
    $("metric-backend").textContent = decision.backend || "—";
  } else {
    $("decision-headline").textContent = run ? "当前步无模型决策（观测/等待）" : "等待决策数据";
    $("metric-op").textContent = "—";
    $("metric-conf").textContent = "—";
    $("metric-latency").textContent = "—";
    $("metric-backend").textContent = "—";
  }
  $("metric-elapsed").textContent = formatDuration(step?.elapsed_ms ?? run?.elapsed_ms);

  // Operation probabilities
  const opEntries = Object.entries(decision?.operation_probabilities || {}).sort((a, b) => b[1] - a[1]);
  $("op-probs").innerHTML = opEntries.length
    ? opEntries
        .map(
          ([name, prob]) =>
            `<span class="op-pill ${name === decision?.operation ? "best" : ""}">${escapeHtml(name)} ${formatPct(prob)}</span>`,
        )
        .join("")
    : '<span class="muted">暂无操作概率</span>';

  // Ranked elements
  const targetProbs = decision?.target_probabilities || {};
  const probOf = (el) => {
    const idx = String(el.index ?? el.id ?? "");
    if (typeof targetProbs[idx] === "number") return targetProbs[idx];
    // Handle select sub-options like "3:1"
    let best = -1;
    for (const [k, v] of Object.entries(targetProbs)) {
      if ((k === idx || k.startsWith(`${idx}:`)) && typeof v === "number" && v > best) {
        best = v;
      }
    }
    return best;
  };

  const sortedElements = [...elements];
  if (Object.keys(targetProbs).length > 0) {
    sortedElements.sort((a, b) => probOf(b) - probOf(a));
  }

  $("elements-list").innerHTML = sortedElements.length
    ? sortedElements
        .map((el) => {
          const idx = String(el.index ?? el.id ?? "");
          const p = probOf(el);
          const opsText = Array.isArray(el.operations) && el.operations.length ? ` · ${el.operations.join("/")}` : "";
          const valText = el.value ? ` · ${el.value}` : "";
          return `<div class="element-row ${idx === selectedIndex ? "best" : ""}" data-el-index="${escapeHtml(idx)}">
            <span class="element-id">[${escapeHtml(idx)}]</span>
            <div class="element-body">
              <div>${escapeHtml(el.label || "(unlabeled)")}</div>
              <small>${escapeHtml(el.role || "control")}${escapeHtml(opsText)}${escapeHtml(valText)}</small>
              ${p >= 0 ? `<div class="prob-bar-track"><div class="prob-bar-fill" style="width:${Math.max(2, Math.min(100, p * 100))}%"></div></div>` : ""}
            </div>
            <span class="element-prob">${p >= 0 ? formatPct(p) : "—"}</span>
          </div>`;
        })
        .join("")
    : '<p class="muted">当前页面无已观测交互控件。</p>';
}

function renderDiagnostics() {
  const run = state.activeRun;
  const verdict = run?.verdict || null;
  const telemetry = run?.telemetry_summary || state.live.telemetry || null;
  const recent = telemetry?.recent_errors || {};
  const networkFailures = recent.network_failures || [];
  const wsErrors = recent.websocket_errors || [];
  const consoleErrors = recent.console || [];
  const jsExceptions = recent.exceptions || [];

  // Badges
  const verifierResults = Array.isArray(verdict?.results) ? verdict.results : [];
  const failedRules = verifierResults.filter((r) => !r.passed).length;
  $("badge-verifiers").textContent = String(verifierResults.length);
  $("badge-verifiers").className = `tab-badge ${failedRules > 0 ? "has-errors" : ""}`;

  const netCount = networkFailures.length + wsErrors.length;
  $("badge-network").textContent = String(netCount);
  $("badge-network").className = `tab-badge ${netCount > 0 ? "has-errors" : ""}`;

  const consoleCount = consoleErrors.length + jsExceptions.length;
  $("badge-console").textContent = String(consoleCount);
  $("badge-console").className = `tab-badge ${consoleCount > 0 ? "has-errors" : ""}`;

  // Tab 1: Verifiers
  if (!verdict) {
    $("verifiers-content").innerHTML = run?.error_message
      ? `<div class="alert-banner">运行异常：${escapeHtml(run.error_message)}</div>`
      : '<p class="muted">任务结束后将在此展示独立只读终态断言（DONE 不等于测试通过）。</p>';
  } else {
    const summaryHtml = `<div class="verdict-summary">
      <div>
        <span class="pill ${statusPillClass(verdict.verdict)}">${escapeHtml(verdict.verdict || "UNKNOWN")}</span>
        <strong style="margin-left:8px">${escapeHtml(verdict.reason || verdict.note || "终态核验完成")}</strong>
      </div>
      <span class="mono muted">${
        verdict.summary
          ? `${verdict.summary.passed ?? 0} PASS / ${verdict.summary.failed ?? 0} FAIL (共 ${verdict.summary.total ?? 0})`
          : verdict.verified === false
            ? "未配置独立断言规则"
            : ""
      }</span>
    </div>`;

    const rulesHtml = verifierResults.length
      ? `<div class="rule-list">${verifierResults
          .map(
            (rule) => `<div class="rule-item">
              <div class="rule-head">
                <div>
                  <span class="pill ${rule.passed ? "ok" : "danger"}">${rule.passed ? "PASS" : "FAIL"}</span>
                  <strong class="mono" style="margin-left:8px">${escapeHtml(rule.type)}</strong>
                </div>
                <span class="muted">${escapeHtml(rule.message || "")}</span>
              </div>
              ${
                rule.evidence
                  ? `<pre class="rule-evidence">${escapeHtml(JSON.stringify(rule.evidence, null, 2))}</pre>`
                  : ""
              }
            </div>`,
          )
          .join("")}</div>`
      : '<p class="muted">本次运行未配置显式断言规则；建议选择带断言的 Playbook 以获得强验证结论。</p>';

    $("verifiers-content").innerHTML = summaryHtml + rulesHtml;
  }

  // Tab 2: Network
  if (netCount === 0) {
    $("network-content").innerHTML = '<p class="muted">暂无 HTTP 4xx/5xx、网络加载失败或 WebSocket 异常。</p>';
  } else {
    const netItems = networkFailures.map(
      (item) => `<div class="diag-item">
        <div class="diag-head">
          <div>
            <span class="pill danger">${escapeHtml(item.status || item.kind || "ERR")}</span>
            <strong class="mono" style="margin-left:6px">${escapeHtml(item.method || "GET")}</strong>
            <span class="mono" style="margin-left:6px">${escapeHtml(item.url || "")}</span>
          </div>
          <span class="mono muted">${item.duration_ms != null ? `${item.duration_ms} ms` : ""} ${escapeHtml(item.resource_type || "")}</span>
        </div>
        ${item.error_text || item.status_text ? `<p class="muted" style="margin-top:6px">${escapeHtml(item.error_text || item.status_text)}</p>` : ""}
      </div>`,
    );
    const wsItems = wsErrors.map(
      (item) => `<div class="diag-item">
        <div class="diag-head">
          <span class="pill danger">WS ERROR</span>
          <span class="mono">${escapeHtml(item.url || "")}</span>
        </div>
        <p class="muted" style="margin-top:6px">${escapeHtml(item.error || item.message || JSON.stringify(item))}</p>
      </div>`,
    );
    $("network-content").innerHTML = `<div class="diag-list">${[...netItems, ...wsItems].join("")}</div>`;
  }

  // Tab 3: Console & JS Exceptions
  if (consoleCount === 0) {
    $("console-content").innerHTML = '<p class="muted">暂无浏览器 Console Error 或未捕获 JS 异常。</p>';
  } else {
    const excItems = jsExceptions.map(
      (item) => `<div class="diag-item">
        <div class="diag-head">
          <span class="pill danger">UNCAUGHT EXCEPTION</span>
          <span class="mono muted">${escapeHtml(item.url || "")}${item.line_number != null ? `:${item.line_number}` : ""}</span>
        </div>
        <p style="margin:6px 0 0;font-size:13px">${escapeHtml(item.text || "Exception")}</p>
        ${item.description ? `<pre class="rule-evidence">${escapeHtml(item.description)}</pre>` : ""}
      </div>`,
    );
    const conItems = consoleErrors.map(
      (item) => `<div class="diag-item">
        <div class="diag-head">
          <span class="pill warn">CONSOLE ERROR</span>
          <span class="mono muted">${escapeHtml(item.url || "")}${item.line_number != null ? `:${item.line_number}` : ""}</span>
        </div>
        <p style="margin:6px 0 0;font-size:13px">${escapeHtml(item.text || "")}</p>
      </div>`,
    );
    $("console-content").innerHTML = `<div class="diag-list">${[...excItems, ...conItems].join("")}</div>`;
  }
}

function renderHistoryTab() {
  const filter = $("history-status-filter").value;
  const filteredRuns = filter ? state.runs.filter((r) => r.status === filter) : state.runs;
  $("badge-history").textContent = String(state.runs.length + state.suites.length);

  $("runs-list").innerHTML = filteredRuns.length
    ? filteredRuns
        .map(
          (r) => `<div class="record-item ${r.id === state.activeRunId ? "active" : ""}" data-run-id="${escapeHtml(r.id)}">
            <div class="record-head">
              <strong>${escapeHtml(r.title || r.id)}</strong>
              <span class="pill ${statusPillClass(r.status)}">${escapeHtml(r.status)}</span>
            </div>
            <p class="muted" style="margin-top:4px">${escapeHtml(r.target_url)} · ${formatDuration(r.elapsed_ms)} · ${escapeHtml(r.created_at || "")}</p>
          </div>`,
        )
        .join("")
    : '<p class="muted">暂无匹配的运行记录。</p>';

  $("suites-list").innerHTML = state.suites.length
    ? state.suites
        .map((s) => {
          const isActive = !TERMINAL_STATUSES.has(s.status);
          const itemsHtml = (s.items || [])
            .map((item) => {
              const clickable = item.run_id ? `data-jump-run="${escapeHtml(item.run_id)}"` : "";
              return `<button type="button" class="suite-chip" ${clickable} ${item.run_id ? "" : "disabled"}>
                ${escapeHtml(item.playbook_id)} · ${escapeHtml(item.status)}
              </button>`;
            })
            .join("");
          return `<div class="record-item">
            <div class="record-head">
              <strong>${escapeHtml(s.title || s.id)}</strong>
              <div>
                <span class="pill ${statusPillClass(s.status)}">${escapeHtml(s.status)}</span>
                ${isActive ? `<button type="button" class="btn small danger" data-cancel-suite="${escapeHtml(s.id)}" style="margin-left:6px">中止套件</button>` : ""}
              </div>
            </div>
            <p class="muted" style="margin-top:4px">${escapeHtml(s.id)} · 环境: ${escapeHtml(s.environment_id || "—")} · ${escapeHtml(s.created_at || "")}</p>
            <div class="suite-items">${itemsHtml}</div>
          </div>`;
        })
        .join("")
    : '<p class="muted">暂无套件执行记录。</p>';
}

async function refreshHistoryLists() {
  if (!state.authenticated) return;
  try {
    const [runsRes, suitesRes] = await Promise.all([
      apiFetch("/api/runs?limit=50"),
      apiFetch("/api/suites?limit=20"),
    ]);
    state.runs = runsRes.runs || [];
    state.suites = suitesRes.suite_runs || [];
    renderHistoryTab();
    ensureSuitePolling();
  } catch {
    /* ignore transient refresh failures */
  }
}

function ensureSuitePolling() {
  const hasRunningSuite = state.suites.some((s) => !TERMINAL_STATUSES.has(s.status));
  if (hasRunningSuite && !state.suitePollTimer) {
    state.suitePollTimer = setInterval(refreshHistoryLists, 3000);
  } else if (!hasRunningSuite) {
    stopSuitePolling();
  }
}

function parseOptionalVariables() {
  const raw = $("variables-json").value.trim();
  if (!raw) return undefined;
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("模板变量覆盖必须是 JSON 对象，例如 {\"PROJECT_PREFIX\": \"qa\"}");
  }
  return parsed;
}

async function submitRun(mode) {
  showGlobalError("");
  const envId = $("env-select").value.trim();
  const pbId = $("playbook-select").value.trim();
  const profileId = $("profile-select").value.trim();
  const saveProfileId = $("save-profile").value.trim();
  const targetUrl = $("target-url").value.trim();
  const goal = $("goal-input").value.trim();
  const choiceBackend = $("choice-backend").value.trim();
  const maxStepsRaw = $("max-steps").value.trim();
  const timeoutRaw = $("timeout-sec").value.trim();

  let variables;
  try {
    variables = parseOptionalVariables();
  } catch (err) {
    showGlobalError(err.message);
    return;
  }

  const body = { mode };
  if (envId) body.environment_id = envId;
  if (profileId) body.profile_id = profileId;
  if (saveProfileId) body.save_profile_id = saveProfileId;
  if (choiceBackend) body.choice_backend = choiceBackend;
  if (maxStepsRaw) body.max_steps = Number(maxStepsRaw);
  if (timeoutRaw) body.timeout_sec = Number(timeoutRaw);
  if (variables) body.variables = variables;

  const selectedPb = state.playbooks.find((p) => p.id === pbId);
  const editedGoal = Boolean($("goal-input").dataset.userEdited);

  if (selectedPb && selectedPb.id === "custom-freeform") {
    if (!goal) {
      showGlobalError("使用自定义自由模板时，请输入自然语言测试指令。");
      return;
    }
    const resolvedTarget = targetUrl || (envId ? "/" : "");
    if (!resolvedTarget) {
      showGlobalError("使用自定义自由模板且未选择环境时，必须填写目标 URL。");
      return;
    }
    body.playbook_id = selectedPb.id;
    body.variables = {
      ...(body.variables || {}),
      TARGET_URL: resolvedTarget,
      GOAL: goal,
    };
  } else if (selectedPb && !editedGoal) {
    body.playbook_id = selectedPb.id;
  } else {
    if (!goal) {
      showGlobalError("请输入自然语言测试指令，或选择一个预置冒烟模板。");
      return;
    }
    body.goal = goal;
    if (envId) {
      if (targetUrl) body.target_url = targetUrl;
    } else {
      if (!targetUrl) {
        showGlobalError("未选择受测环境时，必须填写目标 URL。");
        return;
      }
      body.target_url = targetUrl;
    }
  }

  try {
    const res = await apiFetch("/api/runs", { method: "POST", body });
    if (res.run) {
      upsertRunSummary(res.run);
      await selectRun(res.run.id);
    }
  } catch (err) {
    showGlobalError(`启动任务失败：${err.message}`);
  }
}

async function submitVideoMakerSuite() {
  showGlobalError("");
  const envId = $("env-select").value.trim() || state.environments[0]?.id;
  if (!envId) {
    showGlobalError("请先选择一个受测环境后再运行冒烟套件。");
    return;
  }
  const vmPlaybooks = state.playbooks.filter((p) => p.category === "video_maker").map((p) => p.id);
  if (vmPlaybooks.length === 0) {
    showGlobalError("未找到 video_maker 预置冒烟模板。");
    return;
  }
  let variables;
  try {
    variables = parseOptionalVariables();
  } catch (err) {
    showGlobalError(err.message);
    return;
  }

  const body = {
    environment_id: envId,
    playbook_ids: vmPlaybooks,
    title: "video_maker 端到端冒烟套件",
    stop_on_failure: true,
  };
  const profileId = $("profile-select").value.trim();
  if (profileId) body.profile_id = profileId;
  const choiceBackend = $("choice-backend").value.trim();
  if (choiceBackend) body.choice_backend = choiceBackend;
  if (variables) body.variables = variables;

  try {
    const res = await apiFetch("/api/suites/run", { method: "POST", body });
    if (res.suite_run) {
      state.suites.unshift(res.suite_run);
      switchTab("history");
      renderHistoryTab();
      ensureSuitePolling();
    }
  } catch (err) {
    showGlobalError(`启动冒烟套件失败：${err.message}`);
  }
}

async function controlActiveRun(action, payload = null) {
  if (!state.activeRunId) return;
  showGlobalError("");
  try {
    const res = await apiFetch(`/api/runs/${encodeURIComponent(state.activeRunId)}/${action}`, {
      method: "POST",
      body: payload,
    });
    if (res.run) {
      state.activeRun = res.run;
      upsertRunSummary(res.run);
      renderRunToolbar();
    }
  } catch (err) {
    showGlobalError(`控制指令 (${action}) 失败：${err.message}`);
  }
}

function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    const active = panel.id === `tab-${tabName}`;
    panel.classList.toggle("active", active);
    panel.hidden = !active;
  });
}

function setSelectedStep(pos) {
  if (state.steps.length === 0) return;
  const clamped = Math.max(0, Math.min(pos, state.steps.length - 1));
  const isRunning = Boolean(state.activeRun && !TERMINAL_STATUSES.has(state.activeRun.status));
  if (isRunning && clamped === state.steps.length - 1) {
    state.selectedStepIndex = null;
  } else {
    state.selectedStepIndex = clamped;
  }
  renderRunToolbar();
  renderWorkspace();
}

function updateOverlayHighlights() {
  const { decision } = getViewedState();
  const selectedIndex = decision?.target ? String(decision.target).split(":")[0] : null;
  const overlayEl = $("targets-overlay");
  if (!overlayEl) return;
  overlayEl.querySelectorAll(".target-box").forEach((box) => {
    const idx = box.dataset.index || null;
    box.classList.toggle("selected", idx === selectedIndex || idx === state.hoveredElementIndex);
  });
}

function bindEvents() {
  $("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    showLoginError("");
    const username = $("login-username").value.trim();
    const password = $("login-password").value;
    $("login-submit").disabled = true;
    try {
      const session = await apiFetch("/api/auth/login", {
        method: "POST",
        body: { username, password },
        skipAuthRedirect: true,
      });
      if ($("login-remember").checked) {
        localStorage.setItem(REMEMBERED_USER_KEY, username);
      } else {
        localStorage.removeItem(REMEMBERED_USER_KEY);
      }
      $("login-password").value = "";
      await enterAppView(session);
    } catch (err) {
      const retryNote = err.payload?.retry_after_sec ? `（请 ${err.payload.retry_after_sec} 秒后重试）` : "";
      showLoginError(`${err.message}${retryNote}`);
    } finally {
      $("login-submit").disabled = false;
    }
  });

  $("btn-logout").addEventListener("click", async () => {
    try {
      await apiFetch("/api/auth/logout", { method: "POST", skipAuthRedirect: true });
    } catch {
      /* proceed to login view regardless */
    }
    enterLoginView("");
  });

  $("btn-refresh").addEventListener("click", () => loadInitialData());
  $("btn-refresh-history").addEventListener("click", () => refreshHistoryLists());
  $("env-select").addEventListener("change", syncComposerHints);
  $("playbook-select").addEventListener("change", () => {
    $("goal-input").dataset.userEdited = "";
    syncComposerHints();
  });
  $("goal-input").addEventListener("input", () => {
    $("goal-input").dataset.userEdited = "1";
  });

  $("btn-run-auto").addEventListener("click", () => submitRun("auto"));
  $("btn-run-step").addEventListener("click", () => submitRun("step"));
  $("btn-run-suite").addEventListener("click", () => submitVideoMakerSuite());

  $("btn-pause").addEventListener("click", () => controlActiveRun("pause"));
  $("btn-resume").addEventListener("click", () => controlActiveRun("resume"));
  $("btn-step-exec").addEventListener("click", () => controlActiveRun("step", { action: "execute" }));
  $("btn-step-skip").addEventListener("click", () => controlActiveRun("step", { action: "skip" }));
  $("btn-cancel").addEventListener("click", () => controlActiveRun("cancel"));

  $("toggle-overlays").addEventListener("change", () => {
    $("targets-overlay").hidden = !$("toggle-overlays").checked;
  });

  $("step-slider").addEventListener("input", (ev) => {
    setSelectedStep(Number(ev.target.value));
  });
  $("btn-prev-step").addEventListener("click", () => {
    const cur = state.selectedStepIndex === null ? state.steps.length - 1 : state.selectedStepIndex;
    setSelectedStep(cur - 1);
  });
  $("btn-next-step").addEventListener("click", () => {
    const cur = state.selectedStepIndex === null ? state.steps.length - 1 : state.selectedStepIndex;
    setSelectedStep(cur + 1);
  });
  $("btn-back-live").addEventListener("click", () => {
    state.selectedStepIndex = null;
    renderRunToolbar();
    renderWorkspace();
  });
  $("step-chips").addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-step-pos]");
    if (!chip) return;
    setSelectedStep(Number(chip.dataset.stepPos));
  });

  $("elements-list").addEventListener("pointerover", (ev) => {
    const row = ev.target.closest("[data-el-index]");
    const idx = row ? row.dataset.elIndex : null;
    if (idx !== state.hoveredElementIndex) {
      state.hoveredElementIndex = idx;
      updateOverlayHighlights();
    }
  });
  $("elements-list").addEventListener("pointerleave", () => {
    if (state.hoveredElementIndex !== null) {
      state.hoveredElementIndex = null;
      updateOverlayHighlights();
    }
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("history-status-filter").addEventListener("change", renderHistoryTab);

  $("runs-list").addEventListener("click", (ev) => {
    const card = ev.target.closest("[data-run-id]");
    if (!card) return;
    selectRun(card.dataset.runId);
  });

  $("suites-list").addEventListener("click", async (ev) => {
    const cancelBtn = ev.target.closest("[data-cancel-suite]");
    if (cancelBtn) {
      ev.stopPropagation();
      try {
        await apiFetch(`/api/suites/${encodeURIComponent(cancelBtn.dataset.cancelSuite)}/cancel`, { method: "POST" });
        await refreshHistoryLists();
      } catch (err) {
        showGlobalError(`中止套件失败：${err.message}`);
      }
      return;
    }
    const jumpBtn = ev.target.closest("[data-jump-run]");
    if (jumpBtn) {
      selectRun(jumpBtn.dataset.jumpRun);
    }
  });
}

async function bootstrap() {
  bindEvents();
  try {
    const session = await apiFetch("/api/auth/me", { skipAuthRedirect: true });
    await enterAppView(session);
  } catch {
    enterLoginView("");
  }
}

bootstrap();
