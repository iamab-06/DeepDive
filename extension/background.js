// DEEPDIVE MV3 Service Worker — Hybrid Browser Extension Bridge
// Connects securely to local FastAPI backend (127.0.0.1:8000) using a per-install pairing token.
// Never reads/exports cookies, passwords, or browser storage to the backend.

const API_BASE = "http://127.0.0.1:8000";
const WS_BASE = "ws://127.0.0.1:8000";
const TOKEN_STORAGE_KEY = "deepdive_pairing_token";
const KEEPALIVE_ALARM = "deepdive_bridge_keepalive";

// Open side panel on action icon click
if (typeof chrome !== "undefined" && chrome?.sidePanel?.setPanelBehavior) {
  chrome.sidePanel
    .setPanelBehavior({ openPanelOnActionClick: true })
    .catch((err) => console.error("DEEPDIVE sidePanel setup failed:", err));
}

// Per-tab ownership state: tabId (number) -> { owner, assigned_task_id, last_task_id, state }
const tabOwnership = new Map();
const attachedDebuggers = new Set();
const debuggerRefCounts = new Map();

let bridgeWs = null;
let reconnectTimer = null;
let reconnectAttempts = 0;

function toNumericTabId(tabId) {
  if (typeof tabId === "number") return tabId;
  const s = String(tabId || "");
  if (s.startsWith("ext_tab_")) return Number(s.slice("ext_tab_".length));
  return Number(s);
}

function toExternalTabId(numId) {
  return `ext_tab_${numId}`;
}

function isSafeHttpUrl(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function getOwnership(numId) {
  if (!tabOwnership.has(numId)) {
    tabOwnership.set(numId, {
      owner: "user",
      assigned_task_id: null,
      last_task_id: null,
      state: "idle",
    });
  }
  return tabOwnership.get(numId);
}

function serializeTab(tab) {
  const own = getOwnership(tab.id);
  return {
    tab_id: toExternalTabId(tab.id),
    index: tab.index,
    url: tab.url || tab.pendingUrl || "",
    title: tab.title || "",
    owner: own.owner,
    active: Boolean(tab.active),
    state: own.state,
    assigned_task_id: own.assigned_task_id,
    last_task_id: own.last_task_id,
  };
}

function detectBrowserName() {
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  if (ua.includes("Edg/")) return "edge";
  if (typeof navigator !== "undefined" && navigator.brave) return "brave";
  return "chrome";
}

function assertTaskCanUseTab(numId, taskId) {
  const own = getOwnership(numId);
  if (taskId && own.assigned_task_id && own.assigned_task_id !== taskId) {
    throw new Error(`Tab ${toExternalTabId(numId)} is owned by active task '${own.assigned_task_id}'.`);
  }
  return own;
}

async function ensureDebuggerAttached(numId) {
  if (attachedDebuggers.has(numId)) return;
  await chrome.debugger.attach({ tabId: numId }, "1.3");
  attachedDebuggers.add(numId);
}

async function detachDebuggerIfAttached(numId) {
  debuggerRefCounts.delete(numId);
  if (!attachedDebuggers.has(numId)) return;
  attachedDebuggers.delete(numId);
  try {
    await chrome.debugger.detach({ tabId: numId });
  } catch {
    // Tab may already be closed or detached by user.
  }
}

// Scoped debugger lease: attaches ONLY for genuine CDP operations, shares the
// attachment across overlapping CDP ops on the same tab, and detaches immediately
// in finally once no CDP op is active on that tab.
async function withDebugger(numId, fn) {
  const count = debuggerRefCounts.get(numId) || 0;
  debuggerRefCounts.set(numId, count + 1);
  try {
    await ensureDebuggerAttached(numId);
    return await fn();
  } finally {
    const remaining = (debuggerRefCounts.get(numId) || 1) - 1;
    if (remaining <= 0) {
      debuggerRefCounts.delete(numId);
      if (attachedDebuggers.has(numId)) {
        attachedDebuggers.delete(numId);
        try {
          await chrome.debugger.detach({ tabId: numId });
        } catch {
          // Tab may already be closed or detached by user.
        }
      }
    } else {
      debuggerRefCounts.set(numId, remaining);
    }
  }
}

async function waitForTabComplete(numId, timeoutMs = 10000) {
  const current = await chrome.tabs.get(numId);
  if (current.status === "complete") return current;
  return await new Promise((resolve) => {
    const timer = setTimeout(async () => {
      chrome.tabs.onUpdated.removeListener(listener);
      try {
        resolve(await chrome.tabs.get(numId));
      } catch {
        resolve(current);
      }
    }, timeoutMs);

    function listener(updatedId, info, updatedTab) {
      if (updatedId === numId && info.status === "complete") {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(listener);
        resolve(updatedTab);
      }
    }
    chrome.tabs.onUpdated.addListener(listener);
  });
}

async function ensureContentHelpers(numId) {
  await chrome.scripting.executeScript({
    target: { tabId: numId },
    files: ["content_observer.js"],
  });
}

async function handleGetTabs() {
  const allTabs = await chrome.tabs.query({});
  return { tabs: allTabs.map(serializeTab) };
}

async function handleCreateTab(params) {
  const url = params.url || "about:blank";
  if (url !== "about:blank" && !isSafeHttpUrl(url)) {
    throw new Error(`Blocked non-HTTP URL: ${url}`);
  }
  const tab = await chrome.tabs.create({
    url,
    active: Boolean(params.focus),
  });
  const own = getOwnership(tab.id);
  own.owner = "agent";
  own.assigned_task_id = params.task_id || null;
  own.last_task_id = params.task_id || null;
  own.state = params.task_id ? "active" : "idle";
  if (url !== "about:blank") {
    const loaded = await waitForTabComplete(tab.id, 12000);
    return { tab: serializeTab(loaded) };
  }
  return { tab: serializeTab(tab) };
}

async function handleNavigate(params) {
  const start = performance.now();
  const numId = toNumericTabId(params.tab_id);
  const url = String(params.url || "");
  if (!isSafeHttpUrl(url)) {
    throw new Error(`Blocked non-HTTP URL: ${url}`);
  }
  assertTaskCanUseTab(numId, params.task_id);
  const before = await chrome.tabs.get(numId);
  const urlBefore = before.url || "";
  await chrome.tabs.update(numId, { url });
  const after = await waitForTabComplete(numId, 15000);
  return {
    result: {
      action: "navigate",
      success: true,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: after.url || url,
      detail: `Navigated to ${after.url || url}`,
    },
  };
}

async function handleObserve(params) {
  const start = performance.now();
  const numId = toNumericTabId(params.tab_id);
  const tab = await chrome.tabs.get(numId);
  const allTabs = await chrome.tabs.query({});
  const obsId = `obs_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;

  let domData;
  if (!isSafeHttpUrl(tab.url || "")) {
    domData = {
      url: tab.url || "about:blank",
      title: tab.title || "",
      viewport_width: 1280,
      viewport_height: 800,
      text_excerpt: "",
      elements: [],
    };
  } else {
    await ensureContentHelpers(numId);
    const exec = await chrome.scripting.executeScript({
      target: { tabId: numId },
      func: (opts) => window.deepdiveObserveDOM(opts),
      args: [{ maxElements: params.max_elements || 80, obsId }],
    });
    domData = exec[0]?.result || {
      url: tab.url || "",
      title: tab.title || "",
      viewport_width: 1280,
      viewport_height: 800,
      text_excerpt: "",
      elements: [],
    };
  }

  let screenshotB64 = null;
  let screenshotLatencyMs = null;
  if (params.include_screenshot && isSafeHttpUrl(tab.url || "")) {
    const ssStart = performance.now();
    try {
      // Capture at CSS viewport scale (scale: 1) so screenshot coordinates match
      // Input.dispatchMouseEvent coordinates 1:1 on HiDPI/Windows displays.
      const shot = await withDebugger(numId, () =>
        chrome.debugger.sendCommand({ tabId: numId }, "Page.captureScreenshot", {
          format: "png",
          captureBeyondViewport: false,
          clip: {
            x: 0,
            y: 0,
            width: domData.viewport_width || 1280,
            height: domData.viewport_height || 800,
            scale: 1,
          },
        })
      );
      screenshotB64 = shot?.data || null;
      screenshotLatencyMs = Math.round((performance.now() - ssStart) * 10) / 10;
    } catch (err) {
      console.warn("DEEPDIVE screenshot skipped:", err);
    }
  }

  return {
    observation: {
      observation_id: obsId,
      url: domData.url,
      title: domData.title,
      active_tab_index: tab.index,
      tabs: allTabs.map((t) => ({
        index: t.index,
        url: t.url || "",
        title: t.title || "",
        active: Boolean(t.active),
      })),
      elements: domData.elements || [],
      element_count: (domData.elements || []).length,
      visual_regions: domData.visual_regions || [],
      text_excerpt: domData.text_excerpt || "",
      viewport_width: domData.viewport_width || 1280,
      viewport_height: domData.viewport_height || 800,
      screenshot_b64: screenshotB64,
      screenshot_latency_ms: screenshotLatencyMs,
      observation_latency_ms: Math.round((performance.now() - start) * 10) / 10,
    },
  };
}

async function dispatchCdpPointerClick(numId, x, y, sendCommand = chrome.debugger.sendCommand) {
  await sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
    type: "mouseMoved",
    x,
    y,
  });
  await sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
    type: "mousePressed",
    x,
    y,
    button: "left",
    clickCount: 1,
  });
  await sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
    type: "mouseReleased",
    x,
    y,
    button: "left",
    clickCount: 1,
  });
}

async function handleElementAction(kind, params) {
  const start = performance.now();
  const numId = toNumericTabId(params.tab_id);
  assertTaskCanUseTab(numId, params.task_id);
  await ensureContentHelpers(numId);
  const exec = await chrome.scripting.executeScript({
    target: { tabId: numId },
    func: (opts) => window.deepdivePerformElementAction(opts),
    args: [
      {
        kind,
        elementId: params.element_id,
        text: params.text,
        clearFirst: params.clear_first !== false,
        // Never dispatch synthetic Enter in content_observer.js; trusted CDP Enter runs below.
        pressEnter: false,
        expectedObsId: params.expected_observation_id || null,
        direction: params.direction || "down",
        amount: params.amount || 600,
      },
    ],
  });
  const domResult = exec[0]?.result;
  if (!domResult) {
    throw new Error(`Element action '${kind}' returned no result.`);
  }

  // Fix A: Escalate dynamic roles (gridcell/option/listitem/row) to a single trusted CDP click.
  if (kind === "click" && domResult.needs_cdp_click) {
    try {
      await withDebugger(numId, () => dispatchCdpPointerClick(numId, domResult.x, domResult.y));
      const after = await chrome.tabs.get(numId);
      return {
        result: {
          action: "click",
          success: true,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: domResult.url_before,
          url_after: after?.url || domResult.url_after,
          detail: `Clicked ${params.element_id} (role="${domResult.role}") via chrome.debugger at (${domResult.x}, ${domResult.y})`,
        },
      };
    } catch (err) {
      return {
        result: {
          action: "click",
          success: false,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: domResult.url_before,
          url_after: domResult.url_after,
          error: `CDP pointer click failed for '${params.element_id}': ${err && err.message ? err.message : err}`,
        },
      };
    }
  }

  // Fix B: When type(..., press_enter=true) succeeded, dispatch exactly one trusted CDP Enter.
  if (kind === "type" && domResult.success && params.press_enter) {
    try {
      await withDebugger(numId, () => dispatchCdpKeyPress(numId, "Enter"));
      // Allow SPA autocomplete/chip handlers (e.g. Gmail recipient chips) to settle
      // before post-action observation so the agent does not re-type the same value.
      await new Promise((r) => setTimeout(r, 150));
      const after = await chrome.tabs.get(numId);
      return {
        result: {
          action: "type",
          success: true,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: domResult.url_before,
          url_after: after?.url || domResult.url_after,
          detail: `Typed into ${params.element_id} and pressed Enter via chrome.debugger`,
        },
      };
    } catch (err) {
      return {
        result: {
          action: "type",
          success: false,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: domResult.url_before,
          url_after: domResult.url_after,
          error: `Typed into '${params.element_id}', but CDP Enter failed: ${err && err.message ? err.message : err}`,
        },
      };
    }
  }

  return { result: domResult };
}

async function handleSwitchTab(params) {
  const allTabs = await chrome.tabs.query({});
  const target = allTabs.find((t) => t.index === params.tab_index);
  if (!target) {
    throw new Error(`Tab index ${params.tab_index} out of range.`);
  }
  const own = getOwnership(target.id);
  if (params.task_id && own.assigned_task_id !== params.task_id) {
    throw new Error(
      `Task '${params.task_id}' cannot switch to tab ${params.tab_index} (owner='${own.owner}').`
    );
  }
  return {
    result: {
      action: "switch_tab",
      success: true,
      latency_ms: 0.1,
      url_before: target.url || "",
      url_after: target.url || "",
      detail: `Verified task-owned tab ${params.tab_index}`,
    },
  };
}

async function handleCloseTab(params) {
  const numId = toNumericTabId(params.tab_id);
  const own = getOwnership(numId);
  if (own.owner === "user") {
    throw new Error(`Refusing to close user-owned tab ${params.tab_id}.`);
  }
  if (params.task_id && own.assigned_task_id && own.assigned_task_id !== params.task_id) {
    throw new Error(`Refusing to close tab owned by task '${own.assigned_task_id}'.`);
  }
  const tab = await chrome.tabs.get(numId);
  await detachDebuggerIfAttached(numId);
  await chrome.tabs.remove(numId);
  tabOwnership.delete(numId);
  return {
    result: {
      action: "close_tab",
      success: true,
      latency_ms: 1.0,
      url_before: tab.url || "",
      url_after: "",
      detail: "Closed agent-owned tab",
    },
  };
}

// Reusable CDP key metadata map for reliable Chromium/Brave keyboard dispatch.
// `text` / `char` events are ONLY emitted for keys that produce character/submit input.
const CDP_KEY_MAP = Object.freeze({
  Enter: Object.freeze({
    key: "Enter",
    code: "Enter",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
    text: "\r",
    emitChar: true,
  }),
  Tab: Object.freeze({
    key: "Tab",
    code: "Tab",
    windowsVirtualKeyCode: 9,
    nativeVirtualKeyCode: 9,
    emitChar: false,
  }),
  Escape: Object.freeze({
    key: "Escape",
    code: "Escape",
    windowsVirtualKeyCode: 27,
    nativeVirtualKeyCode: 27,
    emitChar: false,
  }),
  Backspace: Object.freeze({
    key: "Backspace",
    code: "Backspace",
    windowsVirtualKeyCode: 8,
    nativeVirtualKeyCode: 8,
    emitChar: false,
  }),
  ArrowUp: Object.freeze({
    key: "ArrowUp",
    code: "ArrowUp",
    windowsVirtualKeyCode: 38,
    nativeVirtualKeyCode: 38,
    emitChar: false,
  }),
  ArrowDown: Object.freeze({
    key: "ArrowDown",
    code: "ArrowDown",
    windowsVirtualKeyCode: 40,
    nativeVirtualKeyCode: 40,
    emitChar: false,
  }),
  ArrowLeft: Object.freeze({
    key: "ArrowLeft",
    code: "ArrowLeft",
    windowsVirtualKeyCode: 37,
    nativeVirtualKeyCode: 37,
    emitChar: false,
  }),
  ArrowRight: Object.freeze({
    key: "ArrowRight",
    code: "ArrowRight",
    windowsVirtualKeyCode: 39,
    nativeVirtualKeyCode: 39,
    emitChar: false,
  }),
  Space: Object.freeze({
    key: " ",
    code: "Space",
    windowsVirtualKeyCode: 32,
    nativeVirtualKeyCode: 32,
    text: " ",
    emitChar: true,
  }),
});

const CDP_KEY_ALIASES = Object.freeze({
  enter: "Enter",
  return: "Enter",
  tab: "Tab",
  escape: "Escape",
  esc: "Escape",
  backspace: "Backspace",
  arrowup: "ArrowUp",
  arrowdown: "ArrowDown",
  arrowleft: "ArrowLeft",
  arrowright: "ArrowRight",
  space: "Space",
  " ": "Space",
});

function resolveCdpKeySpec(rawKey) {
  if (typeof rawKey !== "string" || rawKey.length === 0) {
    throw new Error("Invalid key: expected a non-empty string.");
  }
  const canonical = CDP_KEY_ALIASES[rawKey.toLowerCase()];
  if (!canonical || !CDP_KEY_MAP[canonical]) {
    throw new Error(
      `Unsupported key '${rawKey}' for CDP dispatch. Supported: ${Object.keys(CDP_KEY_MAP).join(", ")}.`
    );
  }
  return CDP_KEY_MAP[canonical];
}

function buildCdpKeyEvents(rawKey) {
  const spec = resolveCdpKeySpec(rawKey);
  const base = {
    key: spec.key,
    code: spec.code,
    windowsVirtualKeyCode: spec.windowsVirtualKeyCode,
    nativeVirtualKeyCode: spec.nativeVirtualKeyCode,
  };

  if (spec.emitChar && typeof spec.text === "string") {
    // rawKeyDown -> char -> keyUp fires keydown, keypress, and keyup once each
    // without risking duplicate Enter/Space events in Chromium.
    return [
      { ...base, type: "rawKeyDown" },
      { ...base, type: "char", text: spec.text, unmodifiedText: spec.text },
      { ...base, type: "keyUp" },
    ];
  }

  return [
    { ...base, type: "keyDown" },
    { ...base, type: "keyUp" },
  ];
}

async function dispatchCdpKeyPress(numId, rawKey, sendCommand = chrome.debugger.sendCommand) {
  const events = buildCdpKeyEvents(rawKey);
  for (const payload of events) {
    await sendCommand({ tabId: numId }, "Input.dispatchKeyEvent", payload);
  }
  return events;
}

async function handleExecuteAction(params) {
  const start = performance.now();
  const numId = toNumericTabId(params.tab_id);
  assertTaskCanUseTab(numId, params.task_id);
  const action = params.action || {};
  const tab = await chrome.tabs.get(numId);
  const urlBefore = tab.url || "";

  await withDebugger(numId, async () => {
    if (action.action === "click_at") {
      await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
        type: "mousePressed",
        x: action.x,
        y: action.y,
        button: action.button || "left",
        clickCount: action.click_count || 1,
      });
      await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
        type: "mouseReleased",
        x: action.x,
        y: action.y,
        button: action.button || "left",
        clickCount: action.click_count || 1,
      });
    } else if (action.action === "move_mouse") {
      await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
        type: "mouseMoved",
        x: action.x,
        y: action.y,
      });
    } else if (action.action === "drag_between") {
      const steps = Math.max(6, Math.min(24, Math.round((action.duration_ms || 300) / 25)));
      const delayMs = Math.max(8, Math.round((action.duration_ms || 300) / steps));
      let mouseDown = false;
      await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
        type: "mouseMoved",
        x: action.start_x,
        y: action.start_y,
      });
      try {
        await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
          type: "mousePressed",
          x: action.start_x,
          y: action.start_y,
          button: "left",
          clickCount: 1,
        });
        mouseDown = true;
        for (let i = 1; i <= steps; i += 1) {
          const t = i / steps;
          const ix = action.start_x + (action.end_x - action.start_x) * t;
          const iy = action.start_y + (action.end_y - action.start_y) * t;
          await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
            type: "mouseMoved",
            x: ix,
            y: iy,
            button: "left",
          });
          await new Promise((r) => setTimeout(r, delayMs));
        }
      } finally {
        if (mouseDown) {
          await chrome.debugger.sendCommand({ tabId: numId }, "Input.dispatchMouseEvent", {
            type: "mouseReleased",
            x: action.end_x,
            y: action.end_y,
            button: "left",
            clickCount: 1,
          });
        }
      }
    } else if (action.action === "press_key") {
      await dispatchCdpKeyPress(numId, action.key);
    } else {
      throw new Error(`Unsupported extension debugger action: ${action.action}`);
    }
  });

  const after = await chrome.tabs.get(numId);
  return {
    result: {
      action: action.action,
      success: true,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: after.url || urlBefore,
      detail: `Executed ${action.action} via chrome.debugger`,
    },
  };
}

async function handleExtractChessBoard(params) {
  const numId = toNumericTabId(params.tab_id);
  if (!Number.isFinite(numId) || numId < 0) {
    throw new Error(`Invalid tab_id '${params.tab_id}'.`);
  }
  assertTaskCanUseTab(numId, params.task_id);
  const tab = await chrome.tabs.get(numId);
  if (!isSafeHttpUrl(tab.url || "")) {
    return { board: null };
  }
  await ensureContentHelpers(numId);
  const exec = await chrome.scripting.executeScript({
    target: { tabId: numId },
    func: () => (typeof window.deepdiveExtractLichessBoard === "function" ? window.deepdiveExtractLichessBoard() : null),
  });
  return { board: exec[0]?.result || null };
}

async function handleReleaseTaskTabs(params) {
  const taskId = params.task_id;
  for (const [numId, own] of tabOwnership.entries()) {
    if (own.assigned_task_id === taskId) {
      own.assigned_task_id = null;
      own.state = "completed";
      await detachDebuggerIfAttached(numId);
    }
  }
  return { released: true };
}

async function dispatchCommand(method, params) {
  switch (method) {
    case "get_tabs":
      return await handleGetTabs();
    case "create_tab":
      return await handleCreateTab(params);
    case "navigate":
      return await handleNavigate(params);
    case "observe":
      return await handleObserve(params);
    case "click":
      return await handleElementAction("click", params);
    case "type":
      return await handleElementAction("type", params);
    case "scroll":
      return await handleElementAction("scroll", params);
    case "switch_tab":
      return await handleSwitchTab(params);
    case "close_tab":
      return await handleCloseTab(params);
    case "execute_action":
      return await handleExecuteAction(params);
    case "extract_chess_board":
      return await handleExtractChessBoard(params);
    case "release_task_tabs":
      return await handleReleaseTaskTabs(params);
    default:
      throw new Error(`Unknown extension command '${method}'.`);
  }
}

async function getOrPairToken(forceRefresh = false) {
  if (!forceRefresh) {
    const stored = await chrome.storage.local.get([TOKEN_STORAGE_KEY]);
    if (stored[TOKEN_STORAGE_KEY]) return stored[TOKEN_STORAGE_KEY];
  }
  const res = await fetch(`${API_BASE}/api/extension/pair`, { method: "POST" });
  if (!res.ok) {
    throw new Error(`Pairing failed (HTTP ${res.status})`);
  }
  const data = await res.json();
  const token = data.pairing_token;
  if (!token) throw new Error("Pairing response missing token.");
  await chrome.storage.local.set({ [TOKEN_STORAGE_KEY]: token });
  return token;
}

function sendBridgeMessage(payload) {
  if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
    bridgeWs.send(JSON.stringify(payload));
  }
}

function scheduleBridgeReconnect() {
  if (reconnectTimer !== null) return;
  reconnectAttempts += 1;
  const delayMs = Math.min(1000 * 2 ** (reconnectAttempts - 1), 15000);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectBridge();
  }, delayMs);
}

async function connectBridge(forceRepair = false) {
  if (bridgeWs && (bridgeWs.readyState === WebSocket.OPEN || bridgeWs.readyState === WebSocket.CONNECTING)) {
    return;
  }
  let token;
  try {
    token = await getOrPairToken(forceRepair);
  } catch {
    scheduleBridgeReconnect();
    return;
  }

  const ws = new WebSocket(`${WS_BASE}/ws/extension?token=${encodeURIComponent(token)}`);
  bridgeWs = ws;

  ws.onopen = () => {
    if (bridgeWs !== ws) return;
    reconnectAttempts = 0;
    const manifest = chrome.runtime.getManifest();
    sendBridgeMessage({
      type: "hello",
      browser: detectBrowserName(),
      extension_version: manifest.version,
    });
  };

  ws.onmessage = async (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (msg.type === "command" && msg.request_id) {
      try {
        const result = await dispatchCommand(msg.method, msg.params || {});
        sendBridgeMessage({ type: "response", request_id: msg.request_id, ok: true, result });
      } catch (err) {
        sendBridgeMessage({
          type: "response",
          request_id: msg.request_id,
          ok: false,
          error: String(err && err.message ? err.message : err),
        });
      }
    }
  };

  ws.onclose = (event) => {
    if (bridgeWs !== ws) return;
    bridgeWs = null;
    if (event.code === 4401 && !forceRepair) {
      // Token rotated on backend; re-pair once.
      connectBridge(true);
      return;
    }
    scheduleBridgeReconnect();
  };

  ws.onerror = () => {
    // onclose handles reconnect
  };
}

// Track popups opened by agent-owned tabs (never adopt user-owned tabs).
if (typeof chrome !== "undefined" && chrome?.tabs?.onCreated) {
  chrome.tabs.onCreated.addListener((tab) => {
    if (typeof tab.openerTabId === "number") {
      const openerOwn = tabOwnership.get(tab.openerTabId);
      if (openerOwn && openerOwn.assigned_task_id) {
        tabOwnership.set(tab.id, {
          owner: "agent",
          assigned_task_id: openerOwn.assigned_task_id,
          last_task_id: openerOwn.assigned_task_id,
          state: "active",
        });
        sendBridgeMessage({
          type: "popup_created",
          task_id: openerOwn.assigned_task_id,
          opener_tab_id: toExternalTabId(tab.openerTabId),
          tab_id: toExternalTabId(tab.id),
          url: tab.pendingUrl || tab.url || "",
        });
      }
    }
  });
}

if (typeof chrome !== "undefined" && chrome?.tabs?.onRemoved) {
  chrome.tabs.onRemoved.addListener((tabId) => {
    const own = tabOwnership.get(tabId);
    attachedDebuggers.delete(tabId);
    if (own) {
      tabOwnership.delete(tabId);
      sendBridgeMessage({
        type: "tab_closed",
        tab_id: toExternalTabId(tabId),
        task_id: own.assigned_task_id,
      });
    }
  });
}

if (typeof chrome !== "undefined" && chrome?.debugger?.onDetach) {
  chrome.debugger.onDetach.addListener((source) => {
    if (typeof source?.tabId === "number") {
      attachedDebuggers.delete(source.tabId);
    }
  });
}

// Keep MV3 service worker bridge alive cleanly.
if (typeof chrome !== "undefined" && chrome?.alarms) {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === KEEPALIVE_ALARM) {
      if (bridgeWs && bridgeWs.readyState === WebSocket.OPEN) {
        sendBridgeMessage({ type: "ping" });
      } else {
        connectBridge();
      }
    }
  });
}

if (typeof chrome !== "undefined" && chrome?.runtime?.getManifest) {
  connectBridge();
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    CDP_KEY_MAP,
    resolveCdpKeySpec,
    buildCdpKeyEvents,
    dispatchCdpKeyPress,
    dispatchCdpPointerClick,
    handleElementAction,
    withDebugger,
  };
}
