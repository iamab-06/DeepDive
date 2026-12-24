const API_BASE = "http://127.0.0.1:8000";
const WS_BASE = "ws://127.0.0.1:8000";

const dot = document.getElementById("backend-dot");
const backendStatus = document.getElementById("backend-status");
const taskStatus = document.getElementById("task-status");
const form = document.getElementById("task-form");
const objectiveInput = document.getElementById("objective");
const startBtn = document.getElementById("start-btn");
const stopBtn = document.getElementById("stop-btn");
const approvalCard = document.getElementById("approval-card");
const approvalReason = document.getElementById("approval-reason");
const approvalAction = document.getElementById("approval-action");
const approveBtn = document.getElementById("approve-btn");
const rejectBtn = document.getElementById("reject-btn");
const userCard = document.getElementById("user-card");
const userQuestion = document.getElementById("user-question");
const userReply = document.getElementById("user-reply");
const resumeBtn = document.getElementById("resume-btn");
const resultCard = document.getElementById("result-card");
const resultText = document.getElementById("result-text");
const timeline = document.getElementById("timeline");
const clearBtn = document.getElementById("clear-btn");
const tabsMode = document.getElementById("tabs-mode");
const tabsList = document.getElementById("tabs-list");

let currentTaskId = null;
let socket = null;

function addTimelineItem(label, detail) {
  const li = document.createElement("li");
  const meta = document.createElement("div");
  meta.className = "meta";
  meta.textContent = label;
  const body = document.createElement("div");
  body.textContent = detail;
  li.appendChild(meta);
  li.appendChild(body);
  timeline.prepend(li);
}

function setStatus(status) {
  taskStatus.textContent = status;
  const active = status === "running" || status === "pending" || status === "awaiting_approval" || status === "awaiting_user";
  stopBtn.disabled = !active;
  startBtn.disabled = active;
}

async function checkHealth() {
  try {
    const res = await fetch(`${API_BASE}/health`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    dot.className = "dot online";
    backendStatus.textContent = `Online · ${data.gemini_model}`;
  } catch {
    dot.className = "dot offline";
    backendStatus.textContent = "Backend offline (127.0.0.1:8000)";
  }
}

function connectWebSocket(taskId) {
  if (socket) {
    socket.close();
  }
  socket = new WebSocket(`${WS_BASE}/ws/tasks/${taskId}`);
  socket.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.status) setStatus(msg.status);

    switch (msg.event) {
      case "snapshot":
        addTimelineItem(
          "Connected",
          msg.error ? `Status: ${msg.status} — ${msg.error}` : `Status: ${msg.status}`
        );
        break;
      case "observed":
        addTimelineItem(`Step ${msg.step} · Observe`, `${msg.url} (${msg.element_count} elements, ${msg.observe_ms}ms)`);
        break;
      case "step_completed":
        if (msg.step_record) {
          const act = msg.step_record.action || {};
          const actName = act.action || "act";
          const target = act.url || (act.text ? `"${act.text}" -> ${act.element_id}` : act.element_id || "");
          const note = msg.step_record.verification_note || msg.step_record.execution_detail || "OK";
          const thought = msg.step_record.thought ? `\nWhy: ${msg.step_record.thought}` : "";
          addTimelineItem(`Step ${msg.step} · ${actName} ${target}`.trim(), `${note}${thought}`);
        } else {
          addTimelineItem(`Step ${msg.step} · Extract`, msg.summary || "");
        }
        break;
      case "step_error":
        addTimelineItem(`Step ${msg.step} · Error`, msg.error || msg.step_record?.error || "Step failed");
        break;
      case "action_blocked":
        addTimelineItem(`Step ${msg.step} · Blocked`, `${msg.rule_id}: ${msg.reason}`);
        break;
      case "awaiting_approval":
        approvalReason.textContent = msg.approval?.reason || "Sensitive action requires confirmation.";
        approvalAction.textContent = JSON.stringify(msg.approval?.action || {}, null, 2);
        approvalCard.classList.remove("hidden");
        addTimelineItem("Approval Required", approvalReason.textContent);
        break;
      case "awaiting_user":
        userQuestion.textContent = msg.question || "Manual action required in browser (e.g. sign in). Click Resume when ready.";
        userCard.classList.remove("hidden");
        addTimelineItem("User Input Needed", userQuestion.textContent);
        break;
      case "task_completed":
        approvalCard.classList.add("hidden");
        userCard.classList.add("hidden");
        resultText.textContent = msg.final_answer || "Task completed.";
        resultCard.classList.remove("hidden");
        addTimelineItem("Completed", resultText.textContent);
        break;
      case "task_failed":
        approvalCard.classList.add("hidden");
        userCard.classList.add("hidden");
        addTimelineItem("Failed", msg.error || "Task failed");
        break;
      case "task_cancelled":
      case "approval_rejected":
        approvalCard.classList.add("hidden");
        userCard.classList.add("hidden");
        addTimelineItem("Stopped", "Task cancelled.");
        break;
    }
  };
  socket.onerror = () => {
    addTimelineItem("WebSocket Error", "Lost connection to DEEPDIVE backend.");
  };
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const objective = objectiveInput.value.trim();
  if (objective.length < 3) return;

  resultCard.classList.add("hidden");
  approvalCard.classList.add("hidden");
  setStatus("pending");

  try {
    const res = await fetch(`${API_BASE}/api/tasks`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ objective, max_steps: 18 }),
    });
    if (!res.ok) throw new Error(`Failed to start task (${res.status})`);
    const state = await res.json();
    currentTaskId = state.task_id;
    addTimelineItem("Task Started", objective);
    connectWebSocket(currentTaskId);
  } catch (err) {
    setStatus("failed");
    addTimelineItem("Start Error", err.message);
  }
});

stopBtn.addEventListener("click", async () => {
  if (!currentTaskId) return;
  await fetch(`${API_BASE}/api/tasks/${currentTaskId}/cancel`, { method: "POST" });
});

approveBtn.addEventListener("click", async () => {
  if (!currentTaskId) return;
  approvalCard.classList.add("hidden");
  await fetch(`${API_BASE}/api/tasks/${currentTaskId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved: true }),
  });
});

rejectBtn.addEventListener("click", async () => {
  if (!currentTaskId) return;
  approvalCard.classList.add("hidden");
  await fetch(`${API_BASE}/api/tasks/${currentTaskId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved: false }),
  });
});

resumeBtn.addEventListener("click", async () => {
  if (!currentTaskId) return;
  const note = userReply.value.trim();
  userCard.classList.add("hidden");
  userReply.value = "";
  await fetch(`${API_BASE}/api/tasks/${currentTaskId}/resume`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_response: note || null }),
  });
});

clearBtn.addEventListener("click", () => {
  timeline.innerHTML = "";
});

async function refreshTabs() {
  try {
    const res = await fetch(`${API_BASE}/api/browser/tabs`);
    if (!res.ok) return;
    const data = await res.json();
    tabsMode.textContent = data.connected
      ? (data.attached_via_cdp ? "CDP connected" : "Managed browser")
      : "idle";
    tabsList.innerHTML = "";
    for (const tab of data.tabs || []) {
      const li = document.createElement("li");
      const meta = document.createElement("div");
      meta.className = "meta";
      const roleTag = tab.owner.toUpperCase();
      const taskTag = tab.assigned_task_id ? ` · task:${tab.assigned_task_id.slice(0, 6)}` : "";
      meta.textContent = `[${roleTag}] ${tab.active ? "ACTIVE " : ""}${tab.state}${taskTag}`;
      const body = document.createElement("div");
      body.textContent = tab.title || tab.url;
      li.appendChild(meta);
      li.appendChild(body);
      tabsList.appendChild(li);
    }
  } catch {
    tabsMode.textContent = "offline";
  }
}

checkHealth();
refreshTabs();
setInterval(() => {
  checkHealth();
  refreshTabs();
}, 5000);
