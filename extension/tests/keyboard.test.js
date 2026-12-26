const assert = require("assert");
const path = require("path");
const fs = require("fs");
const vm = require("vm");

const BG_PATH = path.resolve(__dirname, "..", "background.js");
const bgSource = fs.readFileSync(BG_PATH, "utf8");

function loadBackgroundWithMockChrome(overrides = {}) {
  const attached = [];
  const detached = [];
  const commands = [];

  const mockChrome = {
    sidePanel: null,
    tabs: null,
    alarms: null,
    runtime: null,
    debugger: {
      attach: async (target, version) => {
        if (overrides.attachError) throw overrides.attachError;
        attached.push({ target, version });
      },
      detach: async (target) => {
        detached.push(target);
      },
      sendCommand: async (target, method, payload) => {
        if (overrides.sendError) throw overrides.sendError;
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

  return {
    exports: sandbox.module.exports,
    attached,
    detached,
    commands,
    mockChrome,
  };
}

const normalize = (v) => JSON.parse(JSON.stringify(v));

async function runTests() {
  const { exports: bg, attached, detached, commands } = loadBackgroundWithMockChrome();

  // 1 & 2. Enter generates complete CDP metadata and exact rawKeyDown -> char -> keyUp sequence.
  const enterEvents = normalize(bg.buildCdpKeyEvents("Enter"));
  assert.strictEqual(enterEvents.length, 3);
  assert.deepStrictEqual(enterEvents[0], {
    type: "rawKeyDown",
    key: "Enter",
    code: "Enter",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  });
  assert.deepStrictEqual(enterEvents[1], {
    type: "char",
    key: "Enter",
    code: "Enter",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
    text: "\r",
    unmodifiedText: "\r",
  });
  assert.deepStrictEqual(enterEvents[2], {
    type: "keyUp",
    key: "Enter",
    code: "Enter",
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  });

  // Case-insensitive alias "enter" matches canonical Enter.
  assert.deepStrictEqual(normalize(bg.buildCdpKeyEvents("enter")), enterEvents);

  // 3. Tab metadata (no char, no text).
  const tabEvents = normalize(bg.buildCdpKeyEvents("Tab"));
  assert.strictEqual(tabEvents.length, 2);
  assert.deepStrictEqual(tabEvents[0], {
    type: "keyDown",
    key: "Tab",
    code: "Tab",
    windowsVirtualKeyCode: 9,
    nativeVirtualKeyCode: 9,
  });
  assert.deepStrictEqual(tabEvents[1], {
    type: "keyUp",
    key: "Tab",
    code: "Tab",
    windowsVirtualKeyCode: 9,
    nativeVirtualKeyCode: 9,
  });
  assert.ok(tabEvents.every((e) => e.type !== "char" && e.text === undefined));

  // 4. Escape metadata (no char, no text).
  const escEvents = normalize(bg.buildCdpKeyEvents("Escape"));
  assert.strictEqual(escEvents.length, 2);
  assert.strictEqual(escEvents[0].windowsVirtualKeyCode, 27);
  assert.strictEqual(escEvents[0].nativeVirtualKeyCode, 27);
  assert.strictEqual(escEvents[0].code, "Escape");
  assert.ok(escEvents.every((e) => e.type !== "char" && e.text === undefined));

  // Backspace metadata (no char, no text).
  const bsEvents = bg.buildCdpKeyEvents("Backspace");
  assert.strictEqual(bsEvents.length, 2);
  assert.strictEqual(bsEvents[0].windowsVirtualKeyCode, 8);
  assert.ok(bsEvents.every((e) => e.type !== "char" && e.text === undefined));

  // Space emits char with " ".
  const spaceEvents = bg.buildCdpKeyEvents("Space");
  assert.strictEqual(spaceEvents.length, 3);
  assert.strictEqual(spaceEvents[1].type, "char");
  assert.strictEqual(spaceEvents[1].text, " ");
  assert.strictEqual(spaceEvents[0].windowsVirtualKeyCode, 32);

  // 5. Arrow keys do NOT generate char events or text.
  const arrows = [
    ["ArrowUp", 38],
    ["ArrowDown", 40],
    ["ArrowLeft", 37],
    ["ArrowRight", 39],
  ];
  for (const [name, vk] of arrows) {
    const evs = bg.buildCdpKeyEvents(name);
    assert.strictEqual(evs.length, 2, `${name} should emit exactly 2 events`);
    assert.strictEqual(evs[0].type, "keyDown");
    assert.strictEqual(evs[1].type, "keyUp");
    assert.strictEqual(evs[0].code, name);
    assert.strictEqual(evs[0].windowsVirtualKeyCode, vk);
    assert.ok(evs.every((e) => e.type !== "char" && e.text === undefined));
  }

  // 6. Unsupported / invalid keys throw meaningful errors.
  assert.throws(() => bg.buildCdpKeyEvents("Control+Shift+I"), /Unsupported key/);
  assert.throws(() => bg.buildCdpKeyEvents("F12"), /Unsupported key/);
  assert.throws(() => bg.buildCdpKeyEvents(""), /Invalid key/);
  assert.throws(() => bg.buildCdpKeyEvents(null), /Invalid key/);

  // 7. dispatchCdpKeyPress sends exact sequence through sendCommand & propagates failures.
  await bg.dispatchCdpKeyPress(42, "Enter");
  assert.strictEqual(commands.length, 3);
  assert.ok(commands.every((c) => c.target.tabId === 42 && c.method === "Input.dispatchKeyEvent"));
  assert.deepStrictEqual(commands.map((c) => c.payload.type), ["rawKeyDown", "char", "keyUp"]);

  // Debugger send failure propagates cleanly.
  const failSend = loadBackgroundWithMockChrome({
    sendError: new Error("CDP disconnected"),
  });
  await assert.rejects(() => failSend.exports.dispatchCdpKeyPress(42, "Enter"), /CDP disconnected/);

  // withDebugger attaches once, detaches once on error, and reuses attachment when overlapping.
  const failAttach = loadBackgroundWithMockChrome({
    attachError: new Error("Debugger attach denied"),
  });
  await assert.rejects(() => failAttach.exports.withDebugger(7, async () => {}), /Debugger attach denied/);
  assert.strictEqual(failAttach.detached.length, 0);

  await assert.rejects(
    () =>
      bg.withDebugger(99, async () => {
        throw new Error("boom inside lease");
      }),
    /boom inside lease/
  );
  assert.strictEqual(attached.length, 1);
  assert.strictEqual(detached.length, 1);

  console.log("PASS: All CDP keyboard event unit tests passed.");
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
