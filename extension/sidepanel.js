const API_BASE = "http://127.0.0.1:8000";
const WS_BASE = "ws://127.0.0.1:8000";

const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
const ACTIVE_STATUSES = new Set(["pending", "queued", "running"]);
const PAUSED_STATUSES = new Set(["paused", "awaiting_approval", "awaiting_user", "interrupted"]);

const TASK_COLORS = [
  "#7c3aed", // violet
  "#0ea5e9", // sky
  "#10b981", // emerald
  "#f59e0b", // amber
  "#ec4899", // pink
  "#14b8a6", // teal
  "#f97316", // orange
  "#6366f1", // indigo
];

const MAX_RECONNECT_ATTEMPTS = 6;
const MAX_TIMELINE_ITEMS = 80;

function colorForTaskId(taskId) {
  let hash = 0;
  const s = String(taskId || "");
  for (let i = 0; i < s.length; i += 1) {
    hash = (hash * 31 + s.charCodeAt(i)) >>> 0;
  }
  return TASK_COLORS[hash % TASK_COLORS.length];
}

function shortTaskId(taskId) {
  return String(taskId || "").slice(0, 6);
}

function formatStatusLabel(status) {
  const map = {
    pending: "Pending",
    queued: "Queued",
    running: "Running",
    paused: "Paused",
    awaiting_approval: "Paused · Approval",
    awaiting_user: "Paused · User",
    interrupted: "Interrupted",
    completed: "Completed",
    failed: "Failed",
    cancelled: "Cancelled",
  };
  return map[status] || status || "Unknown";
}

function summarizeTasks(taskList) {
  let running = 0;
  let queued = 0;
  let paused = 0;
  for (const t of taskList) {
    if (t.status === "running" || t.status === "pending") running += 1;
    else if (t.status === "queued") queued += 1;
    else if (PAUSED_STATUSES.has(t.status)) paused += 1;
  }
  const parts = [];
  if (running > 0) parts.push(`${running} active`);
  if (queued > 0) parts.push(`${queued} queued`);
  if (paused > 0) parts.push(`${paused} paused`);
  return parts.length > 0 ? parts.join(" · ") : "idle";
}

function createTaskStore() {
  const tasks = new Map();
  let tabsById = new Map();
  let tabsByTaskId = new Map();
  const dismissedIds = new Set();

  function upsertFromApi(apiTask) {
    if (!apiTask || !apiTask.task_id) return null;
    if (dismissedIds.has(apiTask.task_id) && TERMINAL_STATUSES.has(apiTask.status)) {
      return null;
    }
    const existing = tasks.get(apiTask.task_id);
    const historyLen = Array.isArray(apiTask.history) ? apiTask.history.length : 0;
    const record = existing || {
      task_id: apiTask.task_id,
      objective: apiTask.objective || "",
      status: apiTask.status || "pending",
      current_url: apiTask.current_url || "",
      assigned_tab_id: apiTask.assigned_tab_id || null,
      final_answer: apiTask.final_answer || null,
      error: apiTask.error || null,
      pending_approval: apiTask.pending_approval || null,
      pending_user_question: apiTask.pending_user_question || null,
      step_count: historyLen,
      latest_activity: apiTask.status === "queued" ? "Waiting for an execution slot…" : "Created",
      ws: null,
      ws_state: "closed",
      reconnect_timer: null,
      reconnect_attempts: 0,
      show_result: false,
      user_reply: "",
      created_at: apiTask.created_at || new Date().toISOString(),
    };

    record.objective = apiTask.objective ?? record.objective;
    record.status = apiTask.status ?? record.status;
    record.current_url = apiTask.current_url ?? record.current_url;
    record.assigned_tab_id = apiTask.assigned_tab_id ?? record.assigned_tab_id;
    if (apiTask.final_answer !== undefined) record.final_answer = apiTask.final_answer;
    if (apiTask.error !== undefined) record.error = apiTask.error;
    if (apiTask.pending_approval !== undefined) record.pending_approval = apiTask.pending_approval;
    if (apiTask.pending_user_question !== undefined) {
      record.pending_user_question = apiTask.pending_user_question;
    }
    if (historyLen > record.step_count) record.step_count = historyLen;
    if (apiTask.status === "completed" && record.latest_activity === "Created") {
      record.latest_activity = "Completed";
    } else if (apiTask.status === "queued" && record.latest_activity === "Created") {
      record.latest_activity = "Waiting for an execution slot…";
    }
    tasks.set(record.task_id, record);
    return record;
  }

  function applyEvent(taskId, msg) {
    const record = tasks.get(taskId);
    if (!record || !msg) return null;

    if (msg.status) record.status = msg.status;
    if (typeof msg.step === "number") record.step_count = Math.max(record.step_count, msg.step);
    if (msg.current_url) record.current_url = msg.current_url;
    if (msg.url) record.current_url = msg.url;

    switch (msg.event) {
      case "snapshot":
        record.latest_activity = msg.error
          ? `Status: ${msg.status} — ${msg.error}`
          : `Connected (${msg.status})`;
        if (msg.final_answer !== undefined && msg.final_answer !== null) {
          record.final_answer = msg.final_answer;
        }
        if (msg.error !== undefined && msg.error !== null) {
          record.error = msg.error;
        }
        break;
      case "task_started":
        record.latest_activity = "Started execution";
        break;
      case "observed":
        record.latest_activity = `Step ${msg.step} · Observed ${msg.element_count ?? 0} elements`;
        break;
      case "step_completed":
        if (msg.step_record) {
          const act = msg.step_record.action || {};
          const actName = act.action || "act";
          const note = msg.step_record.verification_note || msg.step_record.execution_detail || "OK";
          record.latest_activity = `Step ${msg.step} · ${actName}: ${note}`;
        } else {
          record.latest_activity = `Step ${msg.step} · Extract: ${msg.summary || "done"}`;
        }
        break;
      case "step_error":
        record.latest_activity = `Step ${msg.step} · Error: ${msg.error || msg.step_record?.error || "failed"}`;
        break;
      case "action_blocked":
        record.latest_activity = `Step ${msg.step} · Blocked: ${msg.reason || msg.rule_id || "policy"}`;
        break;
      case "instruction_received":
        record.latest_activity = "Follow-up instruction queued";
        break;
      case "awaiting_approval":
        record.pending_approval = msg.approval || record.pending_approval;
        record.latest_activity = msg.approval?.reason || "Approval required";
        break;
      case "awaiting_user":
        record.pending_user_question = msg.question || "Manual action required in browser.";
        record.latest_activity = record.pending_user_question;
        break;
      case "task_completed":
        record.pending_approval = null;
        record.pending_user_question = null;
        record.final_answer = msg.final_answer || record.final_answer || "Task completed.";
        record.latest_activity = "Completed";
        record.show_result = true;
        break;
      case "task_failed":
        record.pending_approval = null;
        record.pending_user_question = null;
        record.error = msg.error || record.error || "Task failed.";
        record.latest_activity = `Failed: ${record.error}`;
        break;
      case "task_interrupted":
        record.pending_approval = null;
        record.pending_user_question = null;
        record.error = msg.error || record.error || "Browser connection interrupted.";
        record.latest_activity = `Interrupted: ${record.error}`;
        break;
      case "task_cancelled":
      case "approval_rejected":
        record.pending_approval = null;
        record.pending_user_question = null;
        record.latest_activity =
          msg.event === "approval_rejected" ? "Cancelled (approval rejected)" : "Cancelled";
        break;
      default:
        break;
    }
    return record;
  }

  function updateTabs(tabs) {
    const byId = new Map();
    const byTask = new Map();
    for (const tab of tabs || []) {
      if (tab.tab_id) byId.set(tab.tab_id, tab);
      if (tab.assigned_task_id) {
        if (!byTask.has(tab.assigned_task_id)) byTask.set(tab.assigned_task_id, []);
        byTask.get(tab.assigned_task_id).push(tab);
      }
    }
    tabsById = byId;
    tabsByTaskId = byTask;
  }

  function getTabsForTask(record) {
    const matched = [];
    if (record.assigned_tab_id && tabsById.has(record.assigned_tab_id)) {
      matched.push(tabsById.get(record.assigned_tab_id));
    }
    const extra = tabsByTaskId.get(record.task_id) || [];
    for (const t of extra) {
      if (!matched.some((m) => m.tab_id === t.tab_id)) matched.push(t);
    }
    return matched;
  }

  function clearFinished() {
    const removed = [];
    for (const [id, rec] of tasks.entries()) {
      if (TERMINAL_STATUSES.has(rec.status)) {
        dismissedIds.add(id);
        removed.push(rec);
        tasks.delete(id);
      }
    }
    return removed;
  }

  function listSorted() {
    return Array.from(tasks.values()).sort((a, b) =>
      String(b.created_at || "").localeCompare(String(a.created_at || ""))
    );
  }

  return {
    tasks,
    upsertFromApi,
    applyEvent,
    updateTabs,
    getTabsForTask,
    clearFinished,
    listSorted,
  };
}

function initSidePanel() {
  const dot = document.getElementById("backend-dot");
  const backendStatus = document.getElementById("backend-status");
  const taskSummary = document.getElementById("task-summary");
  const form = document.getElementById("task-form");
  const objectiveInput = document.getElementById("objective");
  const startBtn = document.getElementById("start-btn");
  const submitError = document.getElementById("submit-error");
  const tasksCount = document.getElementById("tasks-count");
  const tasksEmpty = document.getElementById("tasks-empty");
  const tasksList = document.getElementById("tasks-list");
  const clearCompletedBtn = document.getElementById("clear-completed-btn");
  const tabsMode = document.getElementById("tabs-mode");
  const tabsList = document.getElementById("tabs-list");
  const timeline = document.getElementById("timeline");
  const clearBtn = document.getElementById("clear-btn");

  const store = createTaskStore();
  let isSubmitting = false;
  let pollTimer = null;
  let shuttingDown = false;

  function showSubmitError(message) {
    if (!message) {
      submitError.textContent = "";
      submitError.classList.add("hidden");
      return;
    }
    submitError.textContent = message;
    submitError.classList.remove("hidden");
  }

  function addTimelineItem(taskId, label, detail) {
    const li = document.createElement("li");
    if (taskId) {
      li.style.borderLeftColor = colorForTaskId(taskId);
    }
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = taskId ? `[${shortTaskId(taskId)}] ${label}` : label;
    const body = document.createElement("div");
    body.textContent = detail;
    li.appendChild(meta);
    li.appendChild(body);
    timeline.prepend(li);
    while (timeline.children.length > MAX_TIMELINE_ITEMS) {
      timeline.removeChild(timeline.lastChild);
    }
  }

  function closeTaskSocket(record) {
    if (record.reconnect_timer !== null) {
      clearTimeout(record.reconnect_timer);
      record.reconnect_timer = null;
    }
    if (record.ws) {
      const ws = record.ws;
      record.ws = null;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        ws.close();
      } catch {
        // ignore close errors
      }
    }
    record.ws_state = "closed";
  }

  function scheduleReconnect(record) {
    if (shuttingDown || TERMINAL_STATUSES.has(record.status)) return;
    if (!store.tasks.has(record.task_id)) return;
    if (record.reconnect_timer !== null) return;
    if (record.reconnect_attempts >= MAX_RECONNECT_ATTEMPTS) {
      record.ws_state = "closed";
      record.latest_activity = "Live stream disconnected (polling for updates)";
      renderTasks();
      return;
    }
    record.reconnect_attempts += 1;
    record.ws_state = "reconnecting";
    const delayMs = Math.min(1000 * 2 ** (record.reconnect_attempts - 1), 10000);
    renderTasks();
    record.reconnect_timer = setTimeout(() => {
      record.reconnect_timer = null;
      connectWebSocket(record.task_id);
    }, delayMs);
  }

  function connectWebSocket(taskId) {
    const record = store.tasks.get(taskId);
    if (!record || TERMINAL_STATUSES.has(record.status) || shuttingDown) return;
    if (record.ws && (record.ws.readyState === 0 || record.ws.readyState === 1)) {
      return;
    }

    closeTaskSocket(record);
    record.ws_state = "connecting";

    let ws;
    try {
      ws = new WebSocket(`${WS_BASE}/ws/tasks/${encodeURIComponent(taskId)}`);
    } catch {
      scheduleReconnect(record);
      return;
    }
    record.ws = ws;

    ws.onopen = () => {
      if (record.ws !== ws) return;
      record.ws_state = "open";
      record.reconnect_attempts = 0;
      renderTasks();
    };

    ws.onmessage = (event) => {
      if (record.ws !== ws) return;
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      store.applyEvent(taskId, msg);

      switch (msg.event) {
        case "observed":
          addTimelineItem(taskId, `Step ${msg.step} · Observe`, msg.url || "");
          break;
        case "step_completed":
          addTimelineItem(
            taskId,
            `Step ${msg.step} · ${msg.step_record?.action?.action || "extract"}`,
            msg.step_record?.verification_note || msg.summary || "OK"
          );
          break;
        case "step_error":
          addTimelineItem(taskId, `Step ${msg.step} · Error`, msg.error || "Step failed");
          break;
        case "action_blocked":
          addTimelineItem(taskId, `Step ${msg.step} · Blocked`, msg.reason || msg.rule_id || "");
          break;
        case "awaiting_approval":
          addTimelineItem(taskId, "Approval Required", msg.approval?.reason || "");
          break;
        case "awaiting_user":
          addTimelineItem(taskId, "User Action Needed", msg.question || "");
          break;
        case "task_completed":
          addTimelineItem(taskId, "Completed", record.final_answer || "Done");
          break;
        case "task_failed":
          addTimelineItem(taskId, "Failed", record.error || "Task failed");
          break;
        case "task_interrupted":
          addTimelineItem(taskId, "Interrupted", record.error || "Browser connection interrupted");
          break;
        case "task_cancelled":
        case "approval_rejected":
          addTimelineItem(taskId, "Cancelled", record.latest_activity);
          break;
        default:
          break;
      }

      if (TERMINAL_STATUSES.has(record.status)) {
        closeTaskSocket(record);
      }
      renderTasks();
    };

    ws.onerror = () => {
      // onclose will trigger reconnection for non-terminal tasks
    };

    ws.onclose = () => {
      if (record.ws !== ws) return;
      record.ws = null;
      if (!TERMINAL_STATUSES.has(record.status)) {
        scheduleReconnect(record);
      } else {
        record.ws_state = "closed";
        renderTasks();
      }
    };
  }

  async function cancelTask(taskId) {
    try {
      const res = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/cancel`, {
        method: "POST",
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const updated = await res.json();
      const rec = store.upsertFromApi(updated);
      if (rec && TERMINAL_STATUSES.has(rec.status)) {
        rec.latest_activity = "Cancelled";
        closeTaskSocket(rec);
      }
      addTimelineItem(taskId, "Cancel Requested", "Cancellation sent.");
      renderTasks();
    } catch (err) {
      addTimelineItem(taskId, "Cancel Error", err.message || "Failed to cancel task");
    }
  }

  async function approveTask(taskId, approved) {
    try {
      const res = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/approve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const updated = await res.json();
      const rec = store.upsertFromApi(updated);
      if (rec) {
        rec.pending_approval = null;
        rec.latest_activity = approved ? "Approved — resuming…" : "Cancelled (approval rejected)";
        if (approved) {
          connectWebSocket(taskId);
        } else {
          closeTaskSocket(rec);
        }
      }
      addTimelineItem(taskId, approved ? "Approved" : "Rejected", approved ? "Resuming task." : "Task stopped.");
      renderTasks();
    } catch (err) {
      addTimelineItem(taskId, "Approval Error", err.message || "Failed to submit approval");
    }
  }

  async function resumeTask(taskId, userResponse) {
    try {
      const res = await fetch(`${API_BASE}/api/tasks/${encodeURIComponent(taskId)}/resume`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_response: userResponse || null }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const updated = await res.json();
      const rec = store.upsertFromApi(updated);
      if (rec) {
        rec.pending_user_question = null;
        rec.user_reply = "";
        rec.latest_activity = "Resuming…";
        connectWebSocket(taskId);
      }
      addTimelineItem(taskId, "Resumed", userResponse || "Continuing task.");
      renderTasks();
    } catch (err) {
      addTimelineItem(taskId, "Resume Error", err.message || "Failed to resume task");
    }
  }

  function buildTaskCard(record) {
    const color = colorForTaskId(record.task_id);
    const card = document.createElement("article");
    card.className = "task-card";
    card.dataset.taskId = record.task_id;
    card.style.borderLeftColor = color;

    // Header: ID + WS indicator + status badge
    const header = document.createElement("div");
    header.className = "task-card-header";

    const idGroup = document.createElement("div");
    idGroup.className = "task-id-group";
    const idEl = document.createElement("span");
    idEl.className = "task-id";
    idEl.textContent = `#${shortTaskId(record.task_id)}`;
    idGroup.appendChild(idEl);

    if (record.ws_state === "reconnecting") {
      const wsEl = document.createElement("span");
      wsEl.className = "ws-tag";
      wsEl.textContent = "reconnecting…";
      idGroup.appendChild(wsEl);
    }

    const statusBadge = document.createElement("span");
    statusBadge.className = `task-status status-${record.status}`;
    statusBadge.textContent = formatStatusLabel(record.status);

    header.appendChild(idGroup);
    header.appendChild(statusBadge);
    card.appendChild(header);

    // Objective
    const objEl = document.createElement("div");
    objEl.className = "task-objective";
    objEl.textContent = record.objective;
    card.appendChild(objEl);

    // Metadata (URL + associated tab + latest activity)
    const meta = document.createElement("div");
    meta.className = "task-meta";

    if (record.current_url) {
      const urlEl = document.createElement("div");
      urlEl.className = "task-url";
      urlEl.title = record.current_url;
      urlEl.textContent = record.current_url;
      meta.appendChild(urlEl);
    }

    const matchedTabs = store.getTabsForTask(record);
    if (matchedTabs.length > 0) {
      const tabEl = document.createElement("div");
      tabEl.className = "task-tab-tag";
      const labels = matchedTabs.map(
        (t) => `Tab ${t.index + 1}: ${t.title || t.url || "untitled"}`
      );
      tabEl.textContent = labels.join(" · ");
      meta.appendChild(tabEl);
    }

    const actEl = document.createElement("div");
    actEl.className = "task-activity";
    const stepPrefix = record.step_count > 0 ? `[${record.step_count} steps] ` : "";
    actEl.textContent = `${stepPrefix}${record.latest_activity || ""}`;
    meta.appendChild(actEl);
    card.appendChild(meta);

    // Approval panel
    if (record.status === "awaiting_approval" && record.pending_approval) {
      const panel = document.createElement("div");
      panel.className = "task-panel approval";
      const reason = document.createElement("div");
      reason.textContent = record.pending_approval.reason || "Sensitive action requires confirmation.";
      panel.appendChild(reason);
      if (record.pending_approval.action) {
        const pre = document.createElement("pre");
        pre.className = "code";
        pre.textContent = JSON.stringify(record.pending_approval.action, null, 2);
        panel.appendChild(pre);
      }
      const actions = document.createElement("div");
      actions.className = "actions";
      const appBtn = document.createElement("button");
      appBtn.type = "button";
      appBtn.className = "btn primary compact";
      appBtn.textContent = "Approve";
      appBtn.addEventListener("click", () => approveTask(record.task_id, true));
      const rejBtn = document.createElement("button");
      rejBtn.type = "button";
      rejBtn.className = "btn danger compact";
      rejBtn.textContent = "Reject";
      rejBtn.addEventListener("click", () => approveTask(record.task_id, false));
      actions.appendChild(appBtn);
      actions.appendChild(rejBtn);
      panel.appendChild(actions);
      card.appendChild(panel);
    }

    // Paused / User action / Interrupted panel
    if (
      record.status === "awaiting_user" ||
      record.status === "paused" ||
      record.status === "interrupted"
    ) {
      const panel = document.createElement("div");
      panel.className = "task-panel approval";
      const q = document.createElement("div");
      q.textContent =
        record.pending_user_question ||
        (record.status === "interrupted"
          ? "Task was interrupted. Resume when ready."
          : "Task is paused. Resume when ready.");
      panel.appendChild(q);

      const input = document.createElement("input");
      input.type = "text";
      input.className = "reply-input";
      input.placeholder = "Optional note before resuming…";
      input.value = record.user_reply || "";
      input.addEventListener("input", () => {
        record.user_reply = input.value;
      });
      panel.appendChild(input);

      const actions = document.createElement("div");
      actions.className = "actions";
      const resBtn = document.createElement("button");
      resBtn.type = "button";
      resBtn.className = "btn primary compact";
      resBtn.textContent = "Resume";
      resBtn.addEventListener("click", () => resumeTask(record.task_id, record.user_reply.trim()));
      const canBtn = document.createElement("button");
      canBtn.type = "button";
      canBtn.className = "btn danger compact";
      canBtn.textContent = "Cancel";
      canBtn.addEventListener("click", () => cancelTask(record.task_id));
      actions.appendChild(resBtn);
      actions.appendChild(canBtn);
      panel.appendChild(actions);
      card.appendChild(panel);
    }

    // Error panel (failed)
    if (record.status === "failed" && record.error) {
      const errPanel = document.createElement("div");
      errPanel.className = "task-panel error";
      errPanel.textContent = record.error;
      card.appendChild(errPanel);
    }

    // Completed result toggle & panel
    if (record.status === "completed") {
      const actions = document.createElement("div");
      actions.className = "actions";
      const viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = "btn secondary compact";
      viewBtn.textContent = record.show_result ? "Hide Result" : "View Result";
      viewBtn.addEventListener("click", () => {
        record.show_result = !record.show_result;
        renderTasks();
      });
      actions.appendChild(viewBtn);
      card.appendChild(actions);

      if (record.show_result) {
        const resPanel = document.createElement("div");
        resPanel.className = "task-panel result";
        resPanel.textContent = record.final_answer || "Task completed.";
        card.appendChild(resPanel);
      }
    }

    // Cancel control for active / queued tasks
    if (ACTIVE_STATUSES.has(record.status)) {
      const actions = document.createElement("div");
      actions.className = "actions";
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn danger compact";
      cancelBtn.textContent = "Cancel";
      cancelBtn.addEventListener("click", () => cancelTask(record.task_id));
      actions.appendChild(cancelBtn);
      card.appendChild(actions);
    }

    return card;
  }

  function renderTasks() {
    const list = store.listSorted();
    tasksCount.textContent = `${list.length} total`;
    taskSummary.textContent = summarizeTasks(list);

    if (list.length === 0) {
      tasksEmpty.classList.remove("hidden");
      tasksList.innerHTML = "";
      return;
    }
    tasksEmpty.classList.add("hidden");

    const fragment = document.createDocumentFragment();
    for (const record of list) {
      fragment.appendChild(buildTaskCard(record));
    }
    tasksList.innerHTML = "";
    tasksList.appendChild(fragment);
  }

  async function checkHealth() {
    try {
      const res = await fetch(`${API_BASE}/health`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const provider = data.active_provider || (data.llm_provider === "groq" ? "Groq" : data.gemini_model ? "Gemini" : "Unknown");
      const model = data.active_model || data.gemini_model || "";
      const configured = data.provider_configured !== false;
      dot.className = configured ? "dot online" : "dot offline";
      if (!configured) {
        backendStatus.textContent = `Online · ${provider} (key missing)`;
      } else if (model) {
        backendStatus.textContent = `Online · ${provider} · ${model}`;
      } else {
        backendStatus.textContent = `Online · ${provider}`;
      }
    } catch {
      dot.className = "dot offline";
      backendStatus.textContent = "Backend offline (127.0.0.1:8000)";
    }
  }

  async function syncTasks() {
    try {
      const res = await fetch(`${API_BASE}/api/tasks`);
      if (!res.ok) return;
      const items = await res.json();
      let changed = false;
      for (const apiTask of items || []) {
        const rec = store.upsertFromApi(apiTask);
        if (!rec) continue;
        changed = true;
        if (!TERMINAL_STATUSES.has(rec.status)) {
          connectWebSocket(rec.task_id);
        } else {
          closeTaskSocket(rec);
        }
      }
      if (changed) renderTasks();
    } catch {
      // Backend temporarily unavailable; keep existing UI state intact
    }
  }

  async function refreshTabs() {
    try {
      const [tabsRes, extRes] = await Promise.all([
        fetch(`${API_BASE}/api/browser/tabs`),
        fetch(`${API_BASE}/api/extension/status`).catch(() => null),
      ]);
      const extStatus = extRes && extRes.ok ? await extRes.json() : null;
      if (!tabsRes.ok) return;
      const data = await tabsRes.json();
      const tabs = data.tabs || [];
      store.updateTabs(tabs);
      if (extStatus && extStatus.connected) {
        const bName = extStatus.browser_name ? ` (${extStatus.browser_name})` : "";
        tabsMode.textContent = `Bridge online${bName}`;
      } else {
        tabsMode.textContent = data.connected
          ? data.attached_via_cdp
            ? "CDP connected"
            : "Managed browser"
          : "idle";
      }
      tabsList.innerHTML = "";
      for (const tab of tabs) {
        const li = document.createElement("li");
        if (tab.assigned_task_id) {
          li.style.borderLeftColor = colorForTaskId(tab.assigned_task_id);
        }
        const meta = document.createElement("div");
        meta.className = "meta";
        const roleTag = String(tab.owner || "user").toUpperCase();
        const taskTag = tab.assigned_task_id ? ` · #${shortTaskId(tab.assigned_task_id)}` : "";
        meta.textContent = `[${roleTag}] ${tab.active ? "ACTIVE " : ""}${tab.state}${taskTag}`;
        const body = document.createElement("div");
        body.textContent = tab.title || tab.url;
        li.appendChild(meta);
        li.appendChild(body);
        tabsList.appendChild(li);
      }
      renderTasks();
    } catch {
      tabsMode.textContent = "offline";
    }
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const objective = objectiveInput.value.trim();
    if (objective.length < 3) {
      showSubmitError("Objective must be at least 3 characters.");
      return;
    }
    if (isSubmitting) return;
    isSubmitting = true;
    showSubmitError("");

    try {
      const res = await fetch(`${API_BASE}/api/tasks`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ objective, max_steps: 18 }),
      });
      if (!res.ok) {
        let detail = `Failed to start task (${res.status})`;
        try {
          const errBody = await res.json();
          if (errBody && errBody.detail) detail = errBody.detail;
        } catch {
          // ignore JSON parse error
        }
        throw new Error(detail);
      }
      const state = await res.json();
      objectiveInput.value = "";
      const rec = store.upsertFromApi(state);
      if (rec) {
        addTimelineItem(
          rec.task_id,
          rec.status === "queued" ? "Task Queued" : "Task Started",
          objective
        );
        renderTasks();
        connectWebSocket(rec.task_id);
      }
    } catch (err) {
      showSubmitError(err.message || "Could not submit task.");
      addTimelineItem(null, "Start Error", err.message || "Could not submit task.");
    } finally {
      isSubmitting = false;
      startBtn.disabled = false;
    }
  });

  clearCompletedBtn.addEventListener("click", () => {
    const removed = store.clearFinished();
    for (const rec of removed) {
      closeTaskSocket(rec);
    }
    renderTasks();
  });

  clearBtn.addEventListener("click", () => {
    timeline.innerHTML = "";
  });

  window.addEventListener("beforeunload", () => {
    shuttingDown = true;
    if (pollTimer !== null) clearInterval(pollTimer);
    for (const rec of store.tasks.values()) {
      closeTaskSocket(rec);
    }
  });

  checkHealth();
  syncTasks();
  refreshTabs();
  pollTimer = setInterval(() => {
    checkHealth();
    syncTasks();
    refreshTabs();
  }, 5000);
}

if (typeof document !== "undefined" && document.getElementById("task-form")) {
  initSidePanel();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    TERMINAL_STATUSES,
    ACTIVE_STATUSES,
    PAUSED_STATUSES,
    colorForTaskId,
    shortTaskId,
    formatStatusLabel,
    summarizeTasks,
    createTaskStore,
  };
}
