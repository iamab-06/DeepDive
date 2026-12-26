// Read-only DOM observer & scoped element interaction helpers injected via chrome.scripting.
// Never accesses document.cookie, localStorage, sessionStorage, or password input values.

function deepdiveObserveDOM({ maxElements = 80, obsId }) {
  const prev = document.querySelectorAll("[data-deepdive-id]");
  for (const el of prev) {
    el.removeAttribute("data-deepdive-id");
    el.removeAttribute("data-deepdive-obs");
  }

  const selector = [
    "a[href]",
    "button",
    "input",
    "textarea",
    "select",
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="combobox"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="option"]',
    '[role="gridcell"]',
    '[role="slider"]',
    '[role="tab"]',
    '[contenteditable="true"]',
    "summary",
  ].join(",");

  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const candidates = Array.from(document.querySelectorAll(selector));

  const openModal = Array.from(document.querySelectorAll('dialog[open], [aria-modal="true"]')).find((m) => {
    const r = m.getBoundingClientRect();
    return r.width > 50 && r.height > 50;
  });
  const scoped = openModal ? candidates.filter((el) => openModal.contains(el)) : candidates;
  const priorityScore = (el) => {
    if (el.closest('dialog[open], [role="dialog"], [aria-modal="true"]')) return 0;
    const t = el.tagName.toLowerCase();
    const r = (el.getAttribute("role") || "").toLowerCase();
    if (t === "input" || t === "textarea" || t === "select" || el.getAttribute("contenteditable") === "true" || r === "textbox" || r === "combobox" || r === "slider") return 1;
    if (t === "button" || r === "button" || r === "option") return 2;
    return 3;
  };
  scoped.sort((a, b) => priorityScore(a) - priorityScore(b));

  const elements = [];
  let counter = 1;
  for (const el of scoped) {
    if (elements.length >= maxElements) break;
    if (el.getAttribute("type") === "hidden") continue;
    if (el.closest('[aria-hidden="true"], [inert]')) continue;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    if (rect.bottom <= 0 || rect.top >= vh || rect.right <= 0 || rect.left >= vw) continue;

    const id = `e${counter++}`;
    el.setAttribute("data-deepdive-id", id);
    el.setAttribute("data-deepdive-obs", obsId);

    const tag = el.tagName.toLowerCase();
    const inputType = tag === "input" ? String(el.getAttribute("type") || "text").toLowerCase() : "";
    const isPassword = inputType === "password";
    const text = (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 120);
    const accessibleName = (
      el.getAttribute("aria-label") ||
      el.getAttribute("title") ||
      el.getAttribute("alt") ||
      text ||
      ""
    )
      .trim()
      .slice(0, 120);

    elements.push({
      element_id: id,
      tag,
      role: (el.getAttribute("role") || "").toLowerCase(),
      text,
      accessible_name: accessibleName,
      name: String(el.getAttribute("name") || "").slice(0, 80),
      placeholder: String(el.getAttribute("placeholder") || "").slice(0, 80),
      href: tag === "a" ? String(el.getAttribute("href") || "").slice(0, 300) : "",
      input_type: inputType,
      // Never leak password values to backend or LLM.
      value: isPassword ? "" : typeof el.value === "string" ? el.value.slice(0, 120) : "",
      selected_value:
        tag === "select" && el.selectedOptions && el.selectedOptions[0]
          ? String(el.selectedOptions[0].value || "").slice(0, 80)
          : "",
      disabled: Boolean(el.disabled) || el.getAttribute("aria-disabled") === "true",
      bbox: {
        x: Math.round(rect.x * 10) / 10,
        y: Math.round(rect.y * 10) / 10,
        width: Math.round(rect.width * 10) / 10,
        height: Math.round(rect.height * 10) / 10,
      },
    });
  }

  const textExcerpt = (document.body ? document.body.innerText : "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 2000);

  const visualRegions = [];
  const vrCandidates = Array.from(document.querySelectorAll("cg-board, canvas, svg"));
  let vrIdx = 1;
  for (const node of vrCandidates) {
    if (visualRegions.length >= 12) break;
    const r = node.getBoundingClientRect();
    if (r.width < 120 || r.height < 120) continue;
    if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) continue;
    const tag = node.tagName.toLowerCase();
    const kind = tag === "cg-board" ? "board" : tag === "canvas" ? "canvas" : "svg";
    visualRegions.push({
      region_id: `v${vrIdx++}`,
      kind,
      label: node.getAttribute("aria-label") || kind,
      bbox: {
        x: Math.round(r.x * 10) / 10,
        y: Math.round(r.y * 10) / 10,
        width: Math.round(r.width * 10) / 10,
        height: Math.round(r.height * 10) / 10,
      },
    });
  }

  return {
    url: location.href,
    title: document.title || "",
    viewport_width: vw,
    viewport_height: vh,
    text_excerpt: textExcerpt,
    elements,
    visual_regions: visualRegions,
  };
}

function deepdiveExtractLichessBoard() {
  const board = document.querySelector("cg-board");
  if (!board) return null;
  const br = board.getBoundingClientRect();
  if (br.width < 80 || br.height < 80) return null;

  const wrap = board.closest(".cg-wrap");
  const orientation = wrap && wrap.classList.contains("orientation-black") ? "black" : "white";
  const pieceTypes = new Set(["pawn", "knight", "bishop", "rook", "queen", "king"]);
  const pieces = [];

  for (const el of Array.from(board.querySelectorAll("piece"))) {
    if (el.classList.contains("ghost") || el.classList.contains("dragging")) continue;
    const color = el.classList.contains("white") ? "white" : el.classList.contains("black") ? "black" : null;
    const ptype = Array.from(el.classList).find((c) => pieceTypes.has(c)) || null;
    if (!color || !ptype) continue;
    const pr = el.getBoundingClientRect();
    pieces.push({
      color,
      piece_type: ptype,
      center_x: Math.round((pr.left + pr.width / 2) * 10) / 10,
      center_y: Math.round((pr.top + pr.height / 2) * 10) / 10,
    });
  }

  const resultEl = document.querySelector(".result-wrap .result, .status");
  const resultText = resultEl ? (resultEl.textContent || "").trim().slice(0, 120) : "";
  const isGameOver = /checkmate|stalemate|draw|resigned|time out|victory|defeat|1-0|0-1|½/i.test(resultText);

  return {
    bounds: {
      x: Math.round(br.x * 10) / 10,
      y: Math.round(br.y * 10) / 10,
      width: Math.round(br.width * 10) / 10,
      height: Math.round(br.height * 10) / 10,
      device_pixel_ratio: window.devicePixelRatio || 1,
    },
    orientation,
    pieces,
    result_text: resultText,
    is_game_over: isGameOver,
  };
}

function deepdivePerformElementAction({ kind, elementId, text, clearFirst, pressEnter, expectedObsId, direction, amount }) {
  const start = performance.now();
  const urlBefore = location.href;

  if (kind === "scroll") {
    const delta = direction === "up" ? -(amount || 600) : amount || 600;
    window.scrollBy({ top: delta, behavior: "instant" });
    return {
      action: "scroll",
      success: true,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      detail: `Scrolled ${direction || "down"} by ${amount || 600}px`,
    };
  }

  if (!/^e\d+$/.test(String(elementId || ""))) {
    return {
      action: kind,
      success: false,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      error: `Invalid element_id '${elementId}'.`,
    };
  }

  const el = document.querySelector(`[data-deepdive-id="${elementId}"]`);
  if (!el) {
    return {
      action: kind,
      success: false,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      error: `Stale element_id '${elementId}' (not found in DOM). Re-observe the page.`,
    };
  }
  if (expectedObsId && el.getAttribute("data-deepdive-obs") !== expectedObsId) {
    return {
      action: kind,
      success: false,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      error: `Stale element_id '${elementId}' (observation mismatch). Re-observe the page.`,
    };
  }

  try {
    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    if (kind === "click") {
      el.click();
      return {
        action: "click",
        success: true,
        latency_ms: Math.round((performance.now() - start) * 10) / 10,
        url_before: urlBefore,
        url_after: location.href,
        detail: `Clicked ${elementId}`,
      };
    }

    if (kind === "type") {
      el.focus();
      if (el.isContentEditable) {
        if (clearFirst) el.textContent = "";
        el.textContent = (el.textContent || "") + (text || "");
        el.dispatchEvent(new InputEvent("input", { bubbles: true, data: text || "" }));
      } else {
        const nextVal = clearFirst ? String(text || "") : String(el.value || "") + String(text || "");
        const proto = el.tagName.toLowerCase() === "textarea"
          ? HTMLTextAreaElement.prototype
          : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(el, nextVal);
        else el.value = nextVal;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }
      if (pressEnter) {
        el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true }));
        el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", code: "Enter", bubbles: true }));
      }
      return {
        action: "type",
        success: true,
        latency_ms: Math.round((performance.now() - start) * 10) / 10,
        url_before: urlBefore,
        url_after: location.href,
        detail: `Typed into ${elementId}`,
      };
    }

    return {
      action: kind,
      success: false,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      error: `Unsupported element action '${kind}'.`,
    };
  } catch (err) {
    return {
      action: kind,
      success: false,
      latency_ms: Math.round((performance.now() - start) * 10) / 10,
      url_before: urlBefore,
      url_after: location.href,
      error: String(err && err.message ? err.message : err),
    };
  }
}
