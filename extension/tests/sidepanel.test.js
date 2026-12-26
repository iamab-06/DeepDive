const assert = require("assert");
const path = require("path");
const fs = require("fs");
const vm = require("vm");

const SIDEPANEL_PATH = path.resolve(__dirname, "..", "sidepanel.js");
const sidepanelSource = fs.readFileSync(SIDEPANEL_PATH, "utf8");
const {
  createTaskStore,
  summarizeTasks,
  formatStatusLabel,
  colorForTaskId,
  shortTaskId,
} = require(SIDEPANEL_PATH);

function testStoreIsolationAndLifecycle() {
  const store = createTaskStore();

  const a = store.upsertFromApi({
    task_id: "task_aaa111",
    objective: "Find internships",
    status: "running",
    current_url: "https://example.com/a",
    assigned_tab_id: "tab_1",
  });
  const b = store.upsertFromApi({
    task_id: "task_bbb222",
    objective: "Research startups",
    status: "running",
    current_url: "https://example.com/b",
    assigned_tab_id: "tab_2",
  });
  const c = store.upsertFromApi({
    task_id: "task_ccc333",
    objective: "Compare courses",
    status: "queued",
    current_url: "",
    assigned_tab_id: null,
  });

  assert.strictEqual(store.listSorted().length, 3);
  assert.strictEqual(summarizeTasks(store.listSorted()), "2 active · 1 queued");
  assert.strictEqual(shortTaskId(a.task_id), "task_a");
  assert.strictEqual(formatStatusLabel("awaiting_approval"), "Paused · Approval");
  assert.strictEqual(formatStatusLabel("interrupted"), "Interrupted");
  assert.ok(colorForTaskId(a.task_id).startsWith("#"));

  // Update A independently; B and C must remain untouched.
  store.applyEvent(a.task_id, {
    event: "step_completed",
    status: "running",
    step: 2,
    current_url: "https://example.com/a/2",
    step_record: { action: { action: "click" }, verification_note: "Loaded page 2" },
  });
  assert.strictEqual(store.tasks.get(a.task_id).current_url, "https://example.com/a/2");
  assert.strictEqual(store.tasks.get(a.task_id).step_count, 2);
  assert.strictEqual(store.tasks.get(b.task_id).current_url, "https://example.com/b");
  assert.strictEqual(store.tasks.get(b.task_id).step_count, 0);
  assert.strictEqual(store.tasks.get(c.task_id).status, "queued");

  // Tab ownership mapping per task.
  store.updateTabs([
    { tab_id: "tab_1", index: 0, title: "Jobs", url: "https://example.com/a/2", assigned_task_id: a.task_id },
    { tab_id: "tab_2", index: 1, title: "Startups", url: "https://example.com/b", assigned_task_id: b.task_id },
  ]);
  assert.strictEqual(store.getTabsForTask(a)[0].title, "Jobs");
  assert.strictEqual(store.getTabsForTask(b)[0].title, "Startups");
  assert.strictEqual(store.getTabsForTask(c).length, 0);

  // Completing A sets show_result=true and preserves final_answer.
  store.applyEvent(a.task_id, {
    event: "task_completed",
    status: "completed",
    final_answer: "Found 5 paid internships.",
  });
  assert.strictEqual(store.tasks.get(a.task_id).final_answer, "Found 5 paid internships.");
  assert.strictEqual(store.tasks.get(a.task_id).show_result, true);
  assert.strictEqual(store.tasks.get(b.task_id).status, "running");

  // clearFinished removes only terminal tasks.
  const removed = store.clearFinished();
  assert.strictEqual(removed.length, 1);
  assert.strictEqual(removed[0].task_id, a.task_id);
  assert.strictEqual(store.tasks.has(b.task_id), true);
  assert.strictEqual(store.tasks.has(c.task_id), true);
}

// Lightweight mock DOM for full end-to-end sidepanel.js execution
class MockElement {
  constructor(tagName = "div") {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.listeners = {};
    this.classList = {
      _set: new Set(),
      add: (c) => this.classList._set.add(c),
      remove: (c) => this.classList._set.delete(c),
      contains: (c) => this.classList._set.has(c),
    };
    this.dataset = {};
    this.style = {};
    this.textContent = "";
    this.value = "";
    this.disabled = false;
    this.title = "";
    this._innerHTML = "";
  }
  get innerHTML() {
    return this._innerHTML;
  }
  set innerHTML(val) {
    this._innerHTML = val;
    if (val === "") this.children = [];
  }
  get lastChild() {
    return this.children[this.children.length - 1] || null;
  }
  appendChild(child) {
    if (child && child._isFragment) {
      this.children.push(...child.children);
      child.children = [];
    } else {
      this.children.push(child);
    }
    return child;
  }
  prepend(child) {
    this.children.unshift(child);
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  async dispatch(type, ev = {}) {
    for (const fn of this.listeners[type] || []) {
      await fn({ preventDefault() {}, ...ev });
    }
  }
  findAll(predicate, out = []) {
    if (predicate(this)) out.push(this);
    for (const ch of this.children) {
      if (ch && typeof ch.findAll === "function") ch.findAll(predicate, out);
    }
    return out;
  }
}

async function testSidepanelIntegrationFlows() {
  const elements = new Map();
  const ids = [
    "backend-dot",
    "backend-status",
    "task-summary",
    "task-form",
    "objective",
    "start-btn",
    "submit-error",
    "tasks-count",
    "tasks-empty",
    "tasks-list",
    "clear-completed-btn",
    "tabs-mode",
    "tabs-list",
    "timeline",
    "clear-btn",
  ];
  for (const id of ids) elements.set(id, new MockElement(id === "task-form" ? "form" : "div"));

  const createdSockets = [];
  const timeouts = [];
  const intervals = [];
  let taskCounter = 0;
  let failNextPost = false;

  class MockWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.closed = false;
      createdSockets.push(this);
    }
    close() {
      this.closed = true;
      this.readyState = 3;
    }
    emitOpen() {
      this.readyState = 1;
      if (this.onopen) this.onopen();
    }
    emitMessage(obj) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) });
    }
    emitClose() {
      this.readyState = 3;
      if (this.onclose) this.onclose();
    }
  }

  const fetchMock = async (url, opts = {}) => {
    if (url.endsWith("/health")) {
      return { ok: true, json: async () => ({ gemini_model: "gemini-test" }) };
    }
    if (url.endsWith("/api/browser/tabs")) {
      return { ok: true, json: async () => ({ connected: true, attached_via_cdp: false, tabs: [] }) };
    }
    if (url.endsWith("/api/tasks") && (!opts.method || opts.method === "GET")) {
      return { ok: true, json: async () => [] };
    }
    if (url.endsWith("/api/tasks") && opts.method === "POST") {
      if (failNextPost) {
        failNextPost = false;
        return { ok: false, status: 500, json: async () => ({ detail: "Backend busy" }) };
      }
      taskCounter += 1;
      const body = JSON.parse(opts.body);
      const status = taskCounter <= 2 ? "running" : "queued";
      return {
        ok: true,
        json: async () => ({
          task_id: `tid00000000${taskCounter}`,
          objective: body.objective,
          status,
          current_url: status === "running" ? `https://example.com/${taskCounter}` : "",
          created_at: `2026-12-25T15:00:0${taskCounter}Z`,
        }),
      };
    }
    if (url.includes("/cancel") && opts.method === "POST") {
      const m = url.match(/\/api\/tasks\/([^/]+)\/cancel/);
      return {
        ok: true,
        json: async () => ({
          task_id: m[1],
          status: "cancelled",
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({ detail: "not found" }) };
  };

  const sandbox = {
    document: {
      getElementById: (id) => elements.get(id) || null,
      createElement: (tag) => new MockElement(tag),
      createDocumentFragment: () => Object.assign(new MockElement("fragment"), { _isFragment: true }),
    },
    window: { addEventListener: () => {} },
    fetch: fetchMock,
    WebSocket: MockWebSocket,
    setTimeout: (fn, ms) => {
      const handle = { fn, ms, cleared: false };
      timeouts.push(handle);
      return handle;
    },
    clearTimeout: (h) => {
      if (h) h.cleared = true;
    },
    setInterval: (fn) => {
      intervals.push(fn);
      return intervals.length;
    },
    clearInterval: () => {},
    console,
    Date,
    JSON,
    Map,
    Set,
    Math,
    String,
    Array,
    encodeURIComponent,
  };
  vm.createContext(sandbox);
  vm.runInContext(sidepanelSource, sandbox);

  const form = elements.get("task-form");
  const input = elements.get("objective");
  const startBtn = elements.get("start-btn");
  const submitError = elements.get("submit-error");
  const summary = elements.get("task-summary");
  const tasksList = elements.get("tasks-list");

  // 1. Submit 3 tasks without waiting (2 running + 1 queued); Start Task stays enabled & input clears.
  input.value = "Task One";
  await form.dispatch("submit");
  assert.strictEqual(input.value, "");
  assert.strictEqual(startBtn.disabled, false);

  input.value = "Task Two";
  await form.dispatch("submit");
  assert.strictEqual(input.value, "");
  assert.strictEqual(startBtn.disabled, false);

  input.value = "Task Three";
  await form.dispatch("submit");
  assert.strictEqual(input.value, "");
  assert.strictEqual(summary.textContent, "2 active · 1 queued");
  assert.strictEqual(tasksList.children.length, 3);
  assert.strictEqual(createdSockets.length, 3);

  // 2. Failed submission displays error clearly and does NOT clear input.
  failNextPost = true;
  input.value = "Will fail";
  await form.dispatch("submit");
  assert.strictEqual(submitError.classList.contains("hidden"), false);
  assert.strictEqual(submitError.textContent, "Backend busy");
  assert.strictEqual(input.value, "Will fail");

  // 3. Independent WS update on Task 1 does not affect Task 2.
  const ws1 = createdSockets.find((s) => s.url.includes("tid000000001"));
  const ws2 = createdSockets.find((s) => s.url.includes("tid000000002"));
  ws1.emitOpen();
  ws2.emitOpen();
  ws1.emitMessage({ event: "observed", status: "running", step: 1, url: "https://one.test", element_count: 12 });

  const card1 = tasksList.children.find((c) => c.dataset.taskId === "tid000000001");
  const card2 = tasksList.children.find((c) => c.dataset.taskId === "tid000000002");
  assert.ok(card1.findAll((el) => el.textContent.includes("https://one.test")).length > 0);
  assert.strictEqual(card2.findAll((el) => el.textContent.includes("https://one.test")).length, 0);

  // 4. WebSocket disconnect on running Task 2 schedules exponential reconnect.
  const socketsBefore = createdSockets.length;
  ws2.emitClose();
  const pendingReconnect = timeouts.find((t) => !t.cleared);
  assert.ok(pendingReconnect, "Expected reconnect timer for disconnected running task");
  pendingReconnect.fn();
  assert.strictEqual(createdSockets.length, socketsBefore + 1);
  assert.ok(createdSockets[createdSockets.length - 1].url.includes("tid000000002"));

  // 5. Cancel Task 1 via its own button; Task 2 remains running and open.
  const cancelBtn1 = card1.findAll((el) => el.tagName === "BUTTON" && el.textContent === "Cancel")[0];
  assert.ok(cancelBtn1);
  await cancelBtn1.dispatch("click");
  assert.strictEqual(ws1.closed, true);
  assert.strictEqual(summary.textContent, "1 active · 1 queued");

  // 6. Task 2 completes and renders result.
  const ws2New = createdSockets[createdSockets.length - 1];
  ws2New.emitOpen();
  ws2New.emitMessage({ event: "task_completed", status: "completed", final_answer: "Top 10 AI startups found" });
  const card2Done = tasksList.children.find((c) => c.dataset.taskId === "tid000000002");
  assert.ok(card2Done.findAll((el) => el.textContent === "Top 10 AI startups found").length > 0);
  assert.strictEqual(ws2New.closed, true);
}

(async () => {
  testStoreIsolationAndLifecycle();
  await testSidepanelIntegrationFlows();
  console.log("PASS: All extension multi-task unit & integration tests passed.");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
