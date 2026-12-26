const assert = require("assert");
const path = require("path");
const fs = require("fs");
const vm = require("vm");

const OBS_PATH = path.resolve(__dirname, "..", "content_observer.js");
const obsSource = fs.readFileSync(OBS_PATH, "utf8");

function makeRegionNode(tagName, rect, attrs = {}) {
  return {
    tagName: tagName.toUpperCase(),
    getBoundingClientRect: () => rect,
    getAttribute: (name) => (Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null),
  };
}

function loadObserverWithMockDOM(regionNodes) {
  const mockDocument = {
    title: "WhatsApp",
    body: { innerText: "WhatsApp Web" },
    documentElement: { clientWidth: 1280, clientHeight: 800 },
    querySelectorAll: (selector) => {
      if (selector === "cg-board, canvas, svg") return regionNodes;
      return [];
    },
  };
  const sandbox = {
    window: { innerWidth: 1280, innerHeight: 800, getComputedStyle: () => ({}) },
    document: mockDocument,
    location: { href: "https://web.whatsapp.com/" },
    Math,
    Array,
    String,
    Number,
    Boolean,
    Object,
  };
  vm.createContext(sandbox);
  vm.runInContext(obsSource, sandbox);
  return sandbox;
}

const normalize = (v) => JSON.parse(JSON.stringify(v));

function runTests() {
  const nodes = [
    makeRegionNode("svg", { x: 10, y: 20, width: 120, height: 120, top: 20, left: 10, bottom: 140, right: 130 }),
    makeRegionNode(
      "canvas",
      { x: 200, y: 50, width: 300, height: 200, top: 50, left: 200, bottom: 250, right: 500 },
      { "aria-label": "Chart" }
    ),
    makeRegionNode(
      "cg-board",
      { x: 400, y: 100, width: 480, height: 480, top: 100, left: 400, bottom: 580, right: 880 },
      { "aria-label": "Chess board" }
    ),
    // Too small (< 120x120) - should be skipped.
    makeRegionNode("svg", { x: 0, y: 0, width: 48, height: 48, top: 0, left: 0, bottom: 48, right: 48 }),
  ];

  const sandbox = loadObserverWithMockDOM(nodes);
  const result = normalize(sandbox.deepdiveObserveDOM({ maxElements: 80, obsId: "obs_test" }));

  assert.strictEqual(result.visual_regions.length, 3);

  assert.deepStrictEqual(result.visual_regions[0], {
    region_id: "v1",
    kind: "svg",
    tag: "svg",
    label: "svg",
    bbox: { x: 10, y: 20, width: 120, height: 120 },
  });

  assert.deepStrictEqual(result.visual_regions[1], {
    region_id: "v2",
    kind: "canvas",
    tag: "canvas",
    label: "Chart",
    bbox: { x: 200, y: 50, width: 300, height: 200 },
  });

  assert.deepStrictEqual(result.visual_regions[2], {
    region_id: "v3",
    kind: "custom",
    tag: "cg-board",
    label: "Chess board",
    bbox: { x: 400, y: 100, width: 480, height: 480 },
  });

  // Verify dialog editable inputs and activeElement (e.g. Gmail compose / post-click_at focus)
  // rank ahead of generic buttons and support contenteditable="plaintext-only".
  {
    const makeInteractive = (tagName, attrs, inDialog = false, isContentEditable = false) => ({
      tagName: tagName.toUpperCase(),
      innerText: attrs.text || "",
      textContent: attrs.text || "",
      value: "",
      disabled: false,
      isContentEditable,
      setAttribute: () => {},
      removeAttribute: () => {},
      getAttribute: (n) => (Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null),
      closest: (sel) => (inDialog && sel.includes('role="dialog"') ? {} : null),
      getBoundingClientRect: () => ({ x: 10, y: 10, width: 200, height: 30, top: 10, left: 10, right: 210, bottom: 40 }),
    });
    const dialogBtn = makeInteractive("button", { text: "Format" }, true);
    const dialogTo = makeInteractive("input", { "aria-label": "To recipients", role: "combobox" }, true);
    dialogTo.getBoundingClientRect = () => ({ x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 });
    dialogTo.parentElement = {
      getBoundingClientRect: () => ({ x: 400, y: 380, width: 420, height: 32, top: 380, left: 400, right: 820, bottom: 412 }),
    };
    const recipientsLabel = makeInteractive("div", { text: "Recipients" }, true);
    const focusedEditable = makeInteractive("div", { "aria-label": "Focused compose", contenteditable: "plaintext-only" }, false, true);

    const sandbox2 = {
      window: {
        innerWidth: 1280,
        innerHeight: 800,
        getComputedStyle: (el) => ({
          display: "block",
          visibility: "visible",
          opacity: el === dialogTo ? "0" : "1",
        }),
      },
      document: {
        title: "Gmail",
        activeElement: focusedEditable,
        body: { innerText: "Gmail" },
        documentElement: { clientWidth: 1280, clientHeight: 800 },
        querySelectorAll: (sel) => {
          if (sel === "[data-deepdive-id]" || sel === "cg-board, canvas, svg") return [];
          if (sel.includes('dialog[open] div')) return [recipientsLabel];
          if (sel.includes('dialog[open]')) return [];
          return [dialogBtn, dialogTo];
        },
      },
      location: { href: "https://mail.google.com/mail/u/0/#inbox?compose=new" },
      Math,
      Array,
      String,
      Number,
      Boolean,
      Object,
    };
    vm.createContext(sandbox2);
    vm.runInContext(obsSource, sandbox2);
    const out2 = normalize(sandbox2.deepdiveObserveDOM({ maxElements: 10, obsId: "obs_gmail" }));
    assert.strictEqual(out2.elements.length, 4);
    assert.strictEqual(out2.elements[0].accessible_name, "Focused compose");
    assert.strictEqual(out2.elements[1].accessible_name, "To recipients");
    assert.deepStrictEqual(out2.elements[1].bbox, { x: 400, y: 380, width: 420, height: 32 });
    assert.strictEqual(out2.elements[2].text, "Recipients");
    assert.strictEqual(out2.elements[3].text, "Format");
    // contenteditable element exposes its text in `value` so loop.py verifies body edits.
    focusedEditable.innerText = "Hello round 2";
    const out3 = normalize(sandbox2.deepdiveObserveDOM({ maxElements: 10, obsId: "obs_gmail_2" }));
    assert.strictEqual(out3.elements[0].value, "Hello round 2");
  }

  console.log("PASS: observer.test.js");
}

try {
  runTests();
} catch (err) {
  console.error("FAIL: observer.test.js", err);
  process.exit(1);
}
