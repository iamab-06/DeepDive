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
    '[contenteditable=""]',
    '[contenteditable="plaintext-only"]',
    '[role="dialog"] [aria-label*="recipient" i]',
    '[role="dialog"] [aria-label="To"]',
    '[role="dialog"] [aria-label^="To " i]',
    '[role="dialog"] [placeholder*="recipient" i]',
    '[role="dialog"] [aria-placeholder*="recipient" i]',
    '[role="dialog"] [name="to"]',
    "summary",
  ].join(",");

  const isEditableEl = (el) => {
    const t = el.tagName.toLowerCase();
    const r = (el.getAttribute("role") || "").toLowerCase();
    const ce = el.getAttribute("contenteditable");
    const al = (el.getAttribute("aria-label") || "").toLowerCase();
    const nm = (el.getAttribute("name") || "").toLowerCase();
    const txt = (el.textContent || "").trim().toLowerCase();
    return (
      t === "input" ||
      t === "textarea" ||
      t === "select" ||
      ce === "true" ||
      ce === "" ||
      ce === "plaintext-only" ||
      Boolean(el.isContentEditable) ||
      r === "textbox" ||
      r === "combobox" ||
      r === "slider" ||
      nm === "to" ||
      al === "to" ||
      al.startsWith("to ") ||
      al.includes("recipient") ||
      (Boolean(el.closest && el.closest('[role="dialog"], dialog[open]')) && /^(recipients|to|subject|cc|bcc)$/.test(txt))
    );
  };

  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const candidates = Array.from(document.querySelectorAll(selector));
  // General fallback for SPA compose dialogs (e.g. Gmail) where a field like "Recipients"
  // renders as a plain clickable <div>/<span> label until clicked.
  const dialogLabels = Array.from(document.querySelectorAll('[role="dialog"] div, [role="dialog"] span, dialog[open] div, dialog[open] span'));
  for (const node of dialogLabels) {
    if (candidates.includes(node)) continue;
    const rawText = (node.textContent || "").trim();
    if (!/^(recipients|to|subject|cc|bcc)$/i.test(rawText)) continue;
    if (node.children && node.children.length > 1) continue;
    const hasChildInput = Boolean(node.querySelector && node.querySelector("input, textarea, [contenteditable]"));
    if (hasChildInput) continue;
    candidates.push(node);
  }
  const activeEl = document.activeElement;
  if (
    activeEl &&
    activeEl !== document.body &&
    activeEl !== document.documentElement &&
    typeof activeEl.getAttribute === "function" &&
    isEditableEl(activeEl) &&
    !candidates.includes(activeEl)
  ) {
    candidates.push(activeEl);
  }

  const openModal = Array.from(document.querySelectorAll('dialog[open], [aria-modal="true"]')).find((m) => {
    const r = m.getBoundingClientRect();
    return r.width > 50 && r.height > 50;
  });
  const scoped = openModal ? candidates.filter((el) => openModal.contains(el)) : candidates;
  const priorityScore = (el) => {
    const editable = isEditableEl(el);
    if (activeEl === el && editable) return -2;
    if (el.closest('dialog[open], [role="dialog"], [aria-modal="true"]')) return editable ? -1 : 0;
    const t = el.tagName.toLowerCase();
    const r = (el.getAttribute("role") || "").toLowerCase();
    if (editable) return 1;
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
    if (style.display === "none" || style.visibility === "hidden") continue;
    const isDialogEditable =
      isEditableEl(el) && Boolean(el.closest && el.closest('dialog[open], [role="dialog"], [aria-modal="true"]'));
    if (Number(style.opacity) === 0 && !isDialogEditable) continue;
    let rect = el.getBoundingClientRect();
    if ((rect.width < 2 || rect.height < 2) && isDialogEditable && el.parentElement) {
      // Collapsed SPA compose fields (e.g. Gmail "To recipients") sit inside a visible row container.
      const parentRect = el.parentElement.getBoundingClientRect();
      if (parentRect.width >= 20 && parentRect.height >= 16) {
        rect = parentRect;
      }
    }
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
      role: (el.getAttribute("role") || (el.isContentEditable ? "textbox" : "")).toLowerCase(),
      text,
      accessible_name: accessibleName,
      name: String(el.getAttribute("name") || "").slice(0, 80),
      placeholder: String(el.getAttribute("placeholder") || "").slice(0, 80),
      href: tag === "a" ? String(el.getAttribute("href") || "").slice(0, 300) : "",
      input_type: inputType,
      // Never leak password values to backend or LLM.
      value: isPassword
        ? ""
        : el.isContentEditable
          ? (el.innerText || el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 500)
          : typeof el.value === "string"
            ? el.value.slice(0, 120)
            : "",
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

  const dialogParts = Array.from(
    document.querySelectorAll('dialog[open], [role="dialog"], [aria-modal="true"]')
  )
    .filter((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 50 && r.height > 50;
    })
    .map((d) => (d.innerText || "").replace(/\s+/g, " ").trim())
    .filter(Boolean);
  const bodyExcerpt = (document.body ? document.body.innerText : "").replace(/\s+/g, " ").trim();
  const textExcerpt = (dialogParts.length > 0 ? `[DIALOG] ${dialogParts.join(" | ")} [PAGE] ${bodyExcerpt}` : bodyExcerpt)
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
    const kind = tag === "cg-board" ? "custom" : tag === "canvas" ? "canvas" : "svg";
    visualRegions.push({
      region_id: `v${vrIdx++}`,
      kind,
      tag,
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
    const style = typeof window.getComputedStyle === "function" ? window.getComputedStyle(el) : {};
    const allowCollapsedDialogType =
      kind === "type" && Boolean(el.closest && el.closest('dialog[open], [role="dialog"], [aria-modal="true"]'));
    if (
      style.display === "none" ||
      style.visibility === "hidden" ||
      (Number(style.opacity) === 0 && !allowCollapsedDialogType)
    ) {
      return {
        action: kind,
        success: false,
        latency_ms: Math.round((performance.now() - start) * 10) / 10,
        url_before: urlBefore,
        url_after: location.href,
        error: `Element '${elementId}' is hidden and cannot be interacted with.`,
      };
    }
    if (Boolean(el.disabled) || el.getAttribute("aria-disabled") === "true") {
      return {
        action: kind,
        success: false,
        latency_ms: Math.round((performance.now() - start) * 10) / 10,
        url_before: urlBefore,
        url_after: location.href,
        error: `Element '${elementId}' is disabled.`,
      };
    }

    el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    if (kind === "click") {
      const rect = el.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) {
        return {
          action: "click",
          success: false,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: urlBefore,
          url_after: location.href,
          error: `Element '${elementId}' has zero size and cannot be clicked.`,
        };
      }
      const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
      const vh = window.innerHeight || document.documentElement.clientHeight || 800;
      const centerX = Math.round((rect.left + rect.width / 2) * 10) / 10;
      const centerY = Math.round((rect.top + rect.height / 2) * 10) / 10;
      if (centerX < 0 || centerY < 0 || centerX > vw || centerY > vh) {
        return {
          action: "click",
          success: false,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: urlBefore,
          url_after: location.href,
          error: `Element '${elementId}' center (${centerX}, ${centerY}) is outside viewport (${vw}x${vh}).`,
        };
      }
      if (typeof document.elementFromPoint === "function") {
        const topEl = document.elementFromPoint(centerX, centerY);
        const topTag = String(topEl?.tagName || "").toLowerCase();
        const isInlineOverlay = topTag === "b" || topTag === "span" || topTag === "label";
        const isNativeField = el.tagName.toLowerCase() === "input" || el.tagName.toLowerCase() === "textarea";
        if (topEl && topEl !== el && !el.contains(topEl) && !topEl.contains(el) && !(isNativeField && isInlineOverlay)) {
          return {
            action: "click",
            success: false,
            latency_ms: Math.round((performance.now() - start) * 10) / 10,
            url_before: urlBefore,
            url_after: location.href,
            error: `Element '${elementId}' is obscured at (${centerX}, ${centerY}) by <${topTag}>.`,
          };
        }
      }

      const role = String(el.getAttribute("role") || "").toLowerCase();
      const dynamicRoles = new Set(["gridcell", "option", "listitem", "row"]);
      if (dynamicRoles.has(role)) {
        // Escalate dynamic list/grid rows to a single trusted CDP pointer sequence
        // in background.js so we never dispatch both synthetic and trusted clicks.
        return {
          action: "click",
          success: false,
          needs_cdp_click: true,
          x: centerX,
          y: centerY,
          role,
          latency_ms: Math.round((performance.now() - start) * 10) / 10,
          url_before: urlBefore,
          url_after: location.href,
          detail: `Escalating role="${role}" click on ${elementId} to trusted CDP pointer event at (${centerX}, ${centerY}).`,
        };
      }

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
      let targetEl = el;
      const lowerTag = String(targetEl.tagName || "").toLowerCase();
      if (!targetEl.isContentEditable && lowerTag !== "input" && lowerTag !== "textarea") {
        const nestedEditable =
          typeof targetEl.querySelector === "function"
            ? targetEl.querySelector("input, textarea, [contenteditable='true'], [contenteditable=''], [contenteditable='plaintext-only']")
            : null;
        if (nestedEditable) {
          targetEl = nestedEditable;
        } else {
          return {
            action: "type",
            success: false,
            latency_ms: Math.round((performance.now() - start) * 10) / 10,
            url_before: urlBefore,
            url_after: location.href,
            error: `Element '${elementId}' (<${lowerTag}>) is not directly editable. Click it first to reveal the input field, then re-observe.`,
          };
        }
      }

      const targetTag = String(targetEl.tagName || "").toLowerCase();
      targetEl.focus();
      let valueAfter = "";
      if (targetEl.isContentEditable) {
        const nextText = clearFirst ? String(text || "") : String(targetEl.textContent || "") + String(text || "");
        targetEl.textContent = nextText;
        targetEl.dispatchEvent(new InputEvent("input", { bubbles: true, data: String(text || "") }));
        valueAfter = String(targetEl.innerText || targetEl.textContent || "").trim().slice(0, 500);
      } else {
        const nextVal = clearFirst ? String(text || "") : String(targetEl.value || "") + String(text || "");
        const proto = targetTag === "textarea"
          ? HTMLTextAreaElement.prototype
          : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
        if (setter) setter.call(targetEl, nextVal);
        else targetEl.value = nextVal;
        targetEl.dispatchEvent(new Event("input", { bubbles: true }));
        targetEl.dispatchEvent(new Event("change", { bubbles: true }));
        valueAfter = String(targetEl.value || "").slice(0, 500);
      }
      // pressEnter is handled exclusively via trusted CDP dispatchCdpKeyPress in background.js
      // to avoid dispatching untrusted synthetic KeyboardEvents alongside CDP input.
      return {
        action: "type",
        success: true,
        focused: document.activeElement === targetEl,
        value_after: valueAfter,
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
