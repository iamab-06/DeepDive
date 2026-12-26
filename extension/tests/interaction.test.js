const assert = require("assert");
const path = require("path");
const fs = require("fs");
const vm = require("vm");

const OBS_PATH = path.resolve(__dirname, "..", "content_observer.js");
const BG_PATH = path.resolve(__dirname, "..", "background.js");
const obsSource = fs.readFileSync(OBS_PATH, "utf8");
const bgSource = fs.readFileSync(BG_PATH, "utf8");

const normalize = (v) => JSON.parse(JSON.stringify(v));

function makeElement(opts = {}) {
  let clicks = 0;
  let focused = false;
  const dispatched = [];
  const attrs = opts.attrs || {};
  const el = {
    tagName: (opts.tagName || "BUTTON").toUpperCase(),
    value: opts.value !== undefined ? opts.value : "",
    textContent: opts.textContent || "",
    isContentEditable: Boolean(opts.isContentEditable),
    disabled: Boolean(opts.disabled),
    scrollIntoView: () => {},
    getBoundingClientRect: () =>
      opts.rect || { left: 100, top: 200, width: 120, height: 40, x: 100, y: 200, right: 220, bottom: 240 },
    getAttribute: (name) => (Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null),
    click: () => {
      clicks += 1;
    },
    focus: () => {
      focused = true;
      if (opts.doc) opts.doc.activeElement = el;
    },
    contains: (other) => other === el,
    dispatchEvent: (ev) => {
      dispatched.push(ev);
      return true;
    },
    get _clicks() {
      return clicks;
    },
    get _focused() {
      return focused;
    },
    get _dispatched() {
      return dispatched;
    },
  };
  return el;
}

function loadObserver({ elementsById = {}, styleByEl = new Map(), topElement = null } = {}) {
  const doc = {
    activeElement: null,
    documentElement: { clientWidth: 1280, clientHeight: 800 },
    querySelector: (selector) => {
      const m = /^\[data-deepdive-id="(e\d+)"\]$/.exec(selector);
      if (m && elementsById[m[1]]) return elementsById[m[1]];
      return null;
    },
    elementFromPoint: () => topElement,
  };
  for (const el of Object.values(elementsById)) {
    // Wire activeElement tracking for focus()
    const origFocus = el.focus;
    el.focus = () => {
      origFocus();
      doc.activeElement = el;
    };
  }
  const sandbox = {
    document: doc,
    window: {
      innerWidth: 1280,
      innerHeight: 800,
      getComputedStyle: (el) => styleByEl.get(el) || { display: "block", visibility: "visible", opacity: "1" },
    },
    location: { href: "https://example.test/page" },
    performance: { now: () => 0 },
    HTMLInputElement: { prototype: {} },
    HTMLTextAreaElement: { prototype: {} },
    Event: function (type, init) {
      this.type = type;
      Object.assign(this, init);
    },
    InputEvent: function (type, init) {
      this.type = type;
      Object.assign(this, init);
    },
    KeyboardEvent: function (type, init) {
      this.type = type;
      Object.assign(this, init);
    },
    Math,
    Set,
    String,
    Number,
    Boolean,
    Object,
  };
  vm.createContext(sandbox);
  vm.runInContext(obsSource, sandbox);
  return { perform: sandbox.deepdivePerformElementAction, doc };
}

function loadBackground({ domResult, sendError = null, attachError = null } = {}) {
  const attached = [];
  const detached = [];
  const commands = [];
  const scriptArgs = [];

  const mockChrome = {
    sidePanel: null,
    alarms: null,
    runtime: null,
    tabs: {
      get: async (id) => ({ id, url: "https://example.test/page" }),
    },
    scripting: {
      executeScript: async (details) => {
        if (!details.args) return [{ result: true }];
        scriptArgs.push(details.args[0]);
        return [{ result: domResult }];
      },
    },
    debugger: {
      attach: async (target, version) => {
        if (attachError) throw attachError;
        attached.push({ target, version });
      },
      detach: async (target) => {
        detached.push(target);
      },
      sendCommand: async (target, method, payload) => {
        if (sendError) throw sendError;
        commands.push({ target, method, payload });
        return {};
      },
    },
  };

  const sandbox = {
    chrome: mockChrome,
    module: { exports: {} },
    exports: {},
    console,
    Date,
    Map,
    Set,
    Math,
    JSON,
    String,
    Number,
    Boolean,
    Array,
    Object,
    Error,
    Promise,
    setTimeout,
    clearTimeout,
    performance: { now: () => 0 },
    URL,
  };
  vm.createContext(sandbox);
  vm.runInContext(bgSource, sandbox);
  return { exports: sandbox.module.exports, attached, detached, commands, scriptArgs };
}

async function runTests() {
  // --- FIX A: Pointer interaction (content_observer.js) ---
  {
    const btn = makeElement({ tagName: "BUTTON", attrs: { "data-deepdive-obs": "obs1" } });
    const { perform } = loadObserver({ elementsById: { e1: btn }, topElement: btn });
    const res = normalize(perform({ kind: "click", elementId: "e1", expectedObsId: "obs1" }));
    assert.strictEqual(res.success, true);
    assert.strictEqual(btn._clicks, 1, "Ordinary button must receive exactly one DOM click");
    assert.strictEqual(res.needs_cdp_click, undefined);
  }

  {
    const row = makeElement({
      tagName: "DIV",
      attrs: { role: "gridcell", "data-deepdive-obs": "obs1" },
      rect: { left: 100, top: 200, width: 200, height: 60 },
    });
    const { perform } = loadObserver({ elementsById: { e2: row }, topElement: row });
    const res = normalize(perform({ kind: "click", elementId: "e2", expectedObsId: "obs1" }));
    assert.strictEqual(res.success, false);
    assert.strictEqual(res.needs_cdp_click, true);
    assert.strictEqual(res.role, "gridcell");
    assert.strictEqual(res.x, 200);
    assert.strictEqual(res.y, 230);
    assert.strictEqual(row._clicks, 0, "Dynamic gridcell must NOT receive bare el.click()");
  }

  {
    const hidden = makeElement({ tagName: "BUTTON" });
    const styleByEl = new Map([[hidden, { display: "none", visibility: "visible", opacity: "1" }]]);
    const { perform } = loadObserver({ elementsById: { e3: hidden }, styleByEl });
    const res = normalize(perform({ kind: "click", elementId: "e3" }));
    assert.strictEqual(res.success, false);
    assert.match(res.error, /hidden/i);
    assert.strictEqual(hidden._clicks, 0);
  }

  {
    const disabled = makeElement({ tagName: "BUTTON", disabled: true });
    const { perform } = loadObserver({ elementsById: { e4: disabled } });
    const res = normalize(perform({ kind: "click", elementId: "e4" }));
    assert.strictEqual(res.success, false);
    assert.match(res.error, /disabled/i);
    assert.strictEqual(disabled._clicks, 0);
  }

  {
    const { perform } = loadObserver({ elementsById: {} });
    const res = normalize(perform({ kind: "click", elementId: "e99" }));
    assert.strictEqual(res.success, false);
    assert.match(res.error, /Stale element_id/i);
  }

  {
    const target = makeElement({ tagName: "BUTTON" });
    const overlay = makeElement({ tagName: "DIV" });
    const { perform } = loadObserver({ elementsById: { e5: target }, topElement: overlay });
    const res = normalize(perform({ kind: "click", elementId: "e5" }));
    assert.strictEqual(res.success, false);
    assert.match(res.error, /obscured/i);
    assert.strictEqual(target._clicks, 0);
  }

  // --- FIX A: CDP escalation in background.js ---
  {
    const bg = loadBackground({
      domResult: {
        action: "click",
        success: false,
        needs_cdp_click: true,
        role: "gridcell",
        x: 200,
        y: 230,
        url_before: "https://example.test/page",
        url_after: "https://example.test/page",
      },
    });
    const out = normalize(await bg.exports.handleElementAction("click", { tab_id: "ext_tab_7", element_id: "e2" }));
    assert.strictEqual(out.result.success, true);
    assert.strictEqual(bg.attached.length, 1);
    assert.strictEqual(bg.detached.length, 1);
    assert.deepStrictEqual(
      bg.commands.map((c) => [c.method, c.payload.type, c.payload.x, c.payload.y]),
      [
        ["Input.dispatchMouseEvent", "mouseMoved", 200, 230],
        ["Input.dispatchMouseEvent", "mousePressed", 200, 230],
        ["Input.dispatchMouseEvent", "mouseReleased", 200, 230],
      ]
    );
  }

  {
    const bg = loadBackground({
      domResult: {
        action: "click",
        success: false,
        needs_cdp_click: true,
        role: "row",
        x: 150,
        y: 250,
        url_before: "https://example.test/page",
        url_after: "https://example.test/page",
      },
      sendError: new Error("CDP click failed"),
    });
    const out = normalize(await bg.exports.handleElementAction("click", { tab_id: "ext_tab_7", element_id: "e2" }));
    assert.strictEqual(out.result.success, false);
    assert.match(out.result.error, /CDP click failed/);
    assert.strictEqual(bg.attached.length, 1);
    assert.strictEqual(bg.detached.length, 1);
  }

  // --- FIX B: Trusted Enter integration ---
  {
    // clear_first=true
    const inp = makeElement({ tagName: "INPUT", value: "old" });
    const { perform } = loadObserver({ elementsById: { e1: inp } });
    const res = normalize(perform({ kind: "type", elementId: "e1", text: "water", clearFirst: true, pressEnter: true }));
    assert.strictEqual(res.success, true);
    assert.strictEqual(res.focused, true);
    assert.strictEqual(inp.value, "water");
    assert.strictEqual(
      inp._dispatched.filter((ev) => ev.type === "keydown" || ev.type === "keyup").length,
      0,
      "content_observer.js must NOT emit synthetic KeyboardEvent"
    );
  }

  {
    // clear_first=false appends cleanly without duplicating
    const inp = makeElement({ tagName: "INPUT", value: "pre-" });
    const { perform } = loadObserver({ elementsById: { e1: inp } });
    const res = normalize(perform({ kind: "type", elementId: "e1", text: "water", clearFirst: false, pressEnter: false }));
    assert.strictEqual(res.success, true);
    assert.strictEqual(inp.value, "pre-water");
  }

  {
    // background.js type + press_enter=true dispatches exactly one CDP Enter sequence
    const bg = loadBackground({
      domResult: {
        action: "type",
        success: true,
        focused: true,
        url_before: "https://example.test/page",
        url_after: "https://example.test/page",
      },
    });
    const out = normalize(
      await bg.exports.handleElementAction("type", {
        tab_id: "ext_tab_8",
        element_id: "e1",
        text: "water",
        clear_first: true,
        press_enter: true,
      })
    );
    assert.strictEqual(out.result.success, true);
    assert.strictEqual(bg.scriptArgs[0].pressEnter, false, "Must disable synthetic Enter inside content script");
    assert.strictEqual(bg.attached.length, 1);
    assert.strictEqual(bg.detached.length, 1);
    assert.deepStrictEqual(
      bg.commands.map((c) => [c.method, c.payload.type, c.payload.key]),
      [
        ["Input.dispatchKeyEvent", "rawKeyDown", "Enter"],
        ["Input.dispatchKeyEvent", "char", "Enter"],
        ["Input.dispatchKeyEvent", "keyUp", "Enter"],
      ]
    );
  }

  {
    // background.js type + press_enter=false NEVER attaches debugger
    const bg = loadBackground({
      domResult: {
        action: "type",
        success: true,
        focused: true,
        url_before: "https://example.test/page",
        url_after: "https://example.test/page",
      },
    });
    const out = normalize(
      await bg.exports.handleElementAction("type", {
        tab_id: "ext_tab_8",
        element_id: "e1",
        text: "water",
        clear_first: true,
        press_enter: false,
      })
    );
    assert.strictEqual(out.result.success, true);
    assert.strictEqual(bg.attached.length, 0);
    assert.strictEqual(bg.commands.length, 0);
  }

  {
    // CDP Enter failure propagated cleanly
    const bg = loadBackground({
      domResult: {
        action: "type",
        success: true,
        focused: true,
        url_before: "https://example.test/page",
        url_after: "https://example.test/page",
      },
      sendError: new Error("Debugger detached"),
    });
    const out = normalize(
      await bg.exports.handleElementAction("type", {
        tab_id: "ext_tab_8",
        element_id: "e1",
        text: "water",
        press_enter: true,
      })
    );
    assert.strictEqual(out.result.success, false);
    assert.match(out.result.error, /CDP Enter failed: Debugger detached/);
    assert.strictEqual(bg.detached.length, 1);
  }

  {
    // Typing into a non-editable wrapper <div> must return a clean error (never Illegal invocation).
    const wrapper = makeElement({ tagName: "DIV", textContent: "Recipients" });
    const { perform } = loadObserver({ elementsById: { e3: wrapper } });
    const res = normalize(perform({ kind: "type", elementId: "e3", text: "a@b.com", clearFirst: true, pressEnter: true }));
    assert.strictEqual(res.success, false);
    assert.match(res.error, /not directly editable/i);
  }

  {
    // Typing into a wrapper <div> with a nested <input> targets the inner <input>.
    const inner = makeElement({ tagName: "INPUT", value: "" });
    const wrapper = makeElement({ tagName: "DIV", textContent: "To" });
    wrapper.querySelector = () => inner;
    const { perform } = loadObserver({ elementsById: { e3: wrapper } });
    const res = normalize(perform({ kind: "type", elementId: "e3", text: "vikas@example.com", clearFirst: true, pressEnter: false }));
    assert.strictEqual(res.success, true);
    assert.strictEqual(inner.value, "vikas@example.com");
    assert.strictEqual(res.value_after, "vikas@example.com");
  }

  {
    // contenteditable replacement with clearFirst=true never duplicates existing text.
    const editor = makeElement({ tagName: "DIV", isContentEditable: true, textContent: "old draft" });
    const { perform } = loadObserver({ elementsById: { e2: editor } });
    const res = normalize(perform({ kind: "type", elementId: "e2", text: "congratulation you have qualified.", clearFirst: true, pressEnter: false }));
    assert.strictEqual(res.success, true);
    assert.strictEqual(editor.textContent, "congratulation you have qualified.");
    assert.strictEqual(res.value_after, "congratulation you have qualified.");
  }

  console.log("PASS: interaction.test.js");
}

runTests().catch((err) => {
  console.error("FAIL: interaction.test.js", err);
  process.exit(1);
});
