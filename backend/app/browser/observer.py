import asyncio
import base64
import hashlib
import time
import uuid
from playwright.async_api import Error as PlaywrightError, Page

from app.browser.actions import (
    BoundingBox,
    ObservedElement,
    PageObservation,
    RangeMetadata,
    VisualRegion,
)
from app.browser.session import BrowserSession

# Read-only DOM extraction script inspired by Set-of-Mark grounding:
# stamps visible interactive elements with temporary `data-deepdive-id` values
# and `data-deepdive-obs` generation tags so stale IDs are rejected reliably.
_EXTRACT_ELEMENTS_JS = """
({ maxElements, obsId }) => {
  const prev = document.querySelectorAll('[data-deepdive-id]');
  for (const el of prev) {
    el.removeAttribute('data-deepdive-id');
    el.removeAttribute('data-deepdive-obs');
  }

  const selector = [
    'a[href]',
    'button',
    'input',
    'textarea',
    'select',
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
    'summary'
  ].join(',');

  const candidates = Array.from(document.querySelectorAll(selector));
  // If an active modal dialog is open and visible, scope interactive candidates to it
  // so background page links behind the backdrop are not tagged and clicked by mistake.
  const openModal = Array.from(document.querySelectorAll('dialog[open], [aria-modal="true"]')).find((m) => {
    const mr = m.getBoundingClientRect();
    return mr.width > 50 && mr.height > 50 && (typeof m.checkVisibility !== 'function' || m.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }));
  });
  const scopedCandidates = openModal
    ? candidates.filter((el) => openModal.contains(el))
    : candidates;

  // Prioritize elements inside open dialogs/modals and form controls over background
  // table/grid rows so floating composers or filter popups are never truncated at maxElements.
  const priorityScore = (el) => {
    if (el.closest('[role="dialog"], [aria-modal="true"], dialog')) return 0;
    const t = el.tagName.toLowerCase();
    const r = (el.getAttribute('role') || '').toLowerCase();
    if (t === 'input' || t === 'textarea' || t === 'select' || el.getAttribute('contenteditable') === 'true' || r === 'textbox' || r === 'combobox' || r === 'slider') return 1;
    if (t === 'button' || r === 'button' || r === 'option') return 2;
    if (r === 'gridcell') return 4;
    return 3;
  };
  scopedCandidates.sort((a, b) => priorityScore(a) - priorityScore(b));

  const elements = [];
  const vw = window.innerWidth || document.documentElement.clientWidth;
  const vh = window.innerHeight || document.documentElement.clientHeight;
  let counter = 1;

  for (const el of scopedCandidates) {
    if (elements.length >= maxElements) break;
    if (el.getAttribute('type') === 'hidden') continue;
    if (el.closest('[aria-hidden="true"], [inert]')) continue;

    if (typeof el.checkVisibility === 'function') {
      if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
        continue;
      }
    }

    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
      continue;
    }

    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;
    if (rect.bottom <= 0 || rect.top >= vh || rect.right <= 0 || rect.left >= vw) {
      continue;
    }

    const id = `e${counter++}`;
    el.setAttribute('data-deepdive-id', id);
    el.setAttribute('data-deepdive-obs', obsId);

    // Resolve accessible name from aria-label, associated <label>, title, alt, or visible text.
    const ariaLabel = (el.getAttribute('aria-label') || '').trim();
    const titleAttr = (el.getAttribute('title') || '').trim();
    const altAttr = (el.getAttribute('alt') || '').trim();
    let associatedLabel = '';
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) associatedLabel = (lbl.innerText || lbl.textContent || '').replace(/\\s+/g, ' ').trim();
    }
    const innerText = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    const accessibleName = (ariaLabel || associatedLabel || titleAttr || altAttr || innerText).slice(0, 120);

    const tag = el.tagName.toLowerCase();
    const disabled = Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true';
    const readonly = Boolean(el.readOnly) || el.getAttribute('aria-readonly') === 'true';
    let selectedValue = '';
    if (tag === 'select' && el.selectedOptions && el.selectedOptions.length > 0) {
      selectedValue = (el.selectedOptions[0].text || el.value || '').slice(0, 80);
    }

    // Semantic date attributes used by modern calendar/date-picker widgets.
    const dataDate = (
      el.getAttribute('data-iso') ||
      el.getAttribute('data-date') ||
      el.getAttribute('data-day') ||
      (el.closest('[data-iso]') && el.closest('[data-iso]').getAttribute('data-iso')) ||
      (el.closest('[data-date]') && el.closest('[data-date]').getAttribute('data-date')) ||
      ''
    ).slice(0, 32);

    // Enclosing container label (e.g., calendar month/year heading or dialog title).
    let contextLabel = '';
    const monthRe = /(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\\s+20\\d{2}/i;
    const grid = el.closest('[role="grid"], [role="rowgroup"], [data-month], table, section');
    if (grid) {
      const heading = grid.querySelector('caption, h1, h2, h3, h4, [role="heading"]');
      if (heading) {
        const hText = (heading.innerText || heading.textContent || '').replace(/\\s+/g, ' ').trim();
        if (hText && hText.length <= 40) contextLabel = hText;
      }
      if (!contextLabel) {
        const m = (grid.getAttribute('aria-label') || grid.innerText || '').match(monthRe);
        if (m) contextLabel = m[0];
      }
    }

    const ariaSelAttr = el.getAttribute('aria-selected');
    const ariaSelected = ariaSelAttr === 'true' ? true : (ariaSelAttr === 'false' ? false : null);
    const ariaExpAttr = el.getAttribute('aria-expanded');
    const ariaExpanded = ariaExpAttr === 'true' ? true : (ariaExpAttr === 'false' ? false : null);

    // Range / slider control metadata (native <input type="range"> or ARIA role="slider").
    let rangeInfo = null;
    const isRangeInput = tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'range';
    const isAriaSlider = (el.getAttribute('role') || '').toLowerCase() === 'slider';
    if (isRangeInput || isAriaSlider) {
      const parseNum = (v) => {
        if (v === null || v === undefined || v === '') return null;
        const n = Number(v);
        return Number.isFinite(n) ? n : null;
      };
      const minVal = parseNum(el.getAttribute('aria-valuemin') ?? el.getAttribute('min'));
      const maxVal = parseNum(el.getAttribute('aria-valuemax') ?? el.getAttribute('max'));
      const curVal = parseNum(el.getAttribute('aria-valuenow') ?? (typeof el.value === 'string' ? el.value : null));
      const stepVal = parseNum(el.getAttribute('step'));
      const orientAttr = (el.getAttribute('aria-orientation') || '').toLowerCase();
      const orientation = orientAttr === 'vertical' || rect.height > rect.width * 1.5 ? 'vertical' : 'horizontal';
      const valueText = (el.getAttribute('aria-valuetext') || '').slice(0, 40);

      // Detect dual-handle controls inside the same track/container.
      const container = el.closest('[data-range], .range-slider, [role="group"]') || el.parentElement;
      const siblingSliders = container
        ? Array.from(container.querySelectorAll('input[type="range"], [role="slider"]'))
        : [el];
      const isDual = siblingSliders.length >= 2;
      let handleRole = 'single';
      if (isDual) {
        const lowerName = accessibleName.toLowerCase();
        if (/\b(min|start|from|earliest|lower)\b/.test(lowerName)) {
          handleRole = 'min';
        } else if (/\b(max|end|to|latest|upper)\b/.test(lowerName)) {
          handleRole = 'max';
        } else {
          handleRole = siblingSliders.indexOf(el) === 0 ? 'min' : 'max';
        }
      }

      rangeInfo = {
        min_value: minVal,
        max_value: maxVal,
        current_value: curVal,
        value_text: valueText,
        step: stepVal,
        orientation,
        is_dual_handle: isDual,
        handle_role: handleRole,
      };
    }

    elements.push({
      element_id: id,
      tag,
      role: (el.getAttribute('role') || '').slice(0, 40),
      accessible_name: accessibleName,
      text: innerText.slice(0, 120),
      name: (el.getAttribute('name') || '').slice(0, 80),
      placeholder: (el.getAttribute('placeholder') || '').slice(0, 80),
      input_type: (el.getAttribute('type') || '').slice(0, 40),
      href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 200) : '',
      value: (typeof el.value === 'string' ? el.value : '').slice(0, 100),
      selected_value: selectedValue,
      data_date: dataDate,
      context_label: contextLabel.slice(0, 50),
      aria_selected: ariaSelected,
      aria_expanded: ariaExpanded,
      range_info: rangeInfo,
      disabled,
      interactable: !disabled && !readonly && style.pointerEvents !== 'none',
      bbox: {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      },
    });
  }

  const bodyText = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 3500);

  // Detect visual interactive regions (canvas, large SVG, role="application", custom web components).
  const regions = [];
  let vCounter = 1;
  const regionNodes = Array.from(document.querySelectorAll('canvas, svg, [role="application"], *'));
  const seenRects = new Set();
  for (const node of regionNodes) {
    if (regions.length >= 20) break;
    const t = node.tagName.toLowerCase();
    const roleAttr = (node.getAttribute('role') || '').toLowerCase();
    const isCanvas = t === 'canvas';
    const isApp = roleAttr === 'application';
    const isSvg = t === 'svg';
    const isCustom = t.includes('-');
    if (!isCanvas && !isApp && !isSvg && !isCustom) continue;
    if (node.closest('[data-deepdive-ignore="true"], [aria-hidden="true"], [inert]')) continue;
    if (typeof node.checkVisibility === 'function' && !node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) continue;

    const r = node.getBoundingClientRect();
    if (r.width < 60 || r.height < 60) continue;
    if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) continue;
    const rKey = `${Math.round(r.x)},${Math.round(r.y)},${Math.round(r.width)},${Math.round(r.height)}`;
    if (seenRects.has(rKey)) continue;
    seenRects.add(rKey);

    let kind = 'custom';
    if (isCanvas) kind = 'canvas';
    else if (isSvg) kind = 'svg';
    else if (isApp) kind = 'application';

    regions.push({
      region_id: `v${vCounter++}`,
      kind,
      tag: t,
      label: (node.getAttribute('aria-label') || node.getAttribute('title') || node.id || '').slice(0, 60),
      bbox: {
        x: Math.round(r.x),
        y: Math.round(r.y),
        width: Math.round(r.width),
        height: Math.round(r.height),
      },
    });
  }

  return {
    elements,
    regions,
    viewport_width: Math.round(vw),
    viewport_height: Math.round(vh),
    device_pixel_ratio: Number(window.devicePixelRatio || 1),
    text_excerpt: bodyText,
  };
}
"""

_DRAW_SOM_OVERLAY_JS = """
({ elements, regions }) => {
  const existing = document.getElementById('deepdive-som-overlay');
  if (existing) existing.remove();

  const overlay = document.createElement('div');
  overlay.id = 'deepdive-som-overlay';
  overlay.setAttribute('data-deepdive-ignore', 'true');
  overlay.style.cssText = [
    'position: fixed',
    'inset: 0',
    'width: 100vw',
    'height: 100vh',
    'pointer-events: none',
    'z-index: 2147483647',
    'overflow: hidden',
  ].join(';');

  for (const el of (elements || [])) {
    const b = el.bbox;
    if (!b || b.width < 2 || b.height < 2) continue;

    const box = document.createElement('div');
    box.style.cssText = [
      'position: fixed',
      `left: ${b.x}px`,
      `top: ${b.y}px`,
      `width: ${b.width}px`,
      `height: ${b.height}px`,
      'border: 2px solid #7c3aed',
      'background: rgba(124, 58, 237, 0.08)',
      'box-sizing: border-box',
      'border-radius: 3px',
      'pointer-events: none',
    ].join(';');

    const badge = document.createElement('span');
    badge.textContent = el.element_id;
    badge.style.cssText = [
      'position: absolute',
      'top: -1px',
      'left: -1px',
      'background: #7c3aed',
      'color: #ffffff',
      'font: 700 10px/1.2 monospace',
      'padding: 1px 4px',
      'border-radius: 2px',
      'white-space: nowrap',
    ].join(';');

    box.appendChild(badge);
    overlay.appendChild(box);
  }

  for (const rg of (regions || [])) {
    const b = rg.bbox;
    if (!b || b.width < 20 || b.height < 20) continue;

    const box = document.createElement('div');
    box.style.cssText = [
      'position: fixed',
      `left: ${b.x}px`,
      `top: ${b.y}px`,
      `width: ${b.width}px`,
      `height: ${b.height}px`,
      'border: 2px dashed #10b981',
      'box-sizing: border-box',
      'pointer-events: none',
    ].join(';');

    const badge = document.createElement('span');
    badge.textContent = `${rg.region_id} (${b.x},${b.y} ${b.width}x${b.height})`;
    badge.style.cssText = [
      'position: absolute',
      'top: 2px',
      'right: 2px',
      'background: #065f46',
      'color: #ecfdf5',
      'font: 700 10px/1.2 monospace',
      'padding: 1px 4px',
      'border-radius: 2px',
      'white-space: nowrap',
    ].join(';');

    box.appendChild(badge);
    overlay.appendChild(box);
  }

  document.documentElement.appendChild(overlay);
  return (elements ? elements.length : 0) + (regions ? regions.length : 0);
}
"""

_REMOVE_SOM_OVERLAY_JS = """
() => {
  const existing = document.getElementById('deepdive-som-overlay');
  if (existing) existing.remove();
}
"""


class PageObserver:
    """Observes the active page via DOM/ARIA extraction and optional Set-of-Mark screenshots."""

    def __init__(self, max_elements: int = 160, max_nav_retries: int = 4) -> None:
        self.max_elements = max_elements
        self.max_nav_retries = max_nav_retries
        self.latest_observation_id: str | None = None

    @staticmethod
    def _is_disconnect_error(session: BrowserSession, page: Page, exc: Exception) -> bool:
        if not session.is_connected or page.is_closed():
            return True
        msg = str(exc).lower()
        return any(
            k in msg
            for k in (
                "target page, context or browser has been closed",
                "target closed",
                "connection closed",
                "browser has been closed",
            )
        )

    @staticmethod
    def _is_navigation_context_error(exc: Exception) -> bool:
        msg = str(exc)
        return any(
            k in msg
            for k in (
                "Execution context was destroyed",
                "Cannot find context with specified id",
                "most likely because of a navigation",
            )
        )

    async def observe(
        self,
        session: BrowserSession,
        *,
        target_page: Page | None = None,
        include_screenshot: bool = False,
        annotate_screenshot: bool = True,
    ) -> PageObservation:
        start = time.perf_counter()
        if not session.is_connected:
            raise RuntimeError("Browser disconnected before observation.")

        if target_page is not None:
            if target_page.is_closed():
                raise RuntimeError("Assigned browser tab was closed before observation.")
            page = target_page
        else:
            page = await session.get_active_page()

        obs_id = ""
        raw = None
        elements: list[ObservedElement] = []
        visual_regions: list[VisualRegion] = []
        screenshot_b64: str | None = None
        screenshot_hash: str | None = None
        overlay_latency_ms: float | None = None
        screenshot_latency_ms: float | None = None
        is_annotated = False
        last_err: Exception | None = None

        for attempt in range(self.max_nav_retries):
            obs_id = f"obs_{uuid.uuid4().hex[:8]}"
            screenshot_b64 = None
            screenshot_hash = None
            overlay_latency_ms = None
            screenshot_latency_ms = None
            is_annotated = False

            try:
                if not session.is_connected:
                    raise RuntimeError("Browser disconnected during observation.")
                if target_page is not None:
                    if target_page.is_closed():
                        raise RuntimeError("Assigned browser tab was closed during observation.")
                    page = target_page
                else:
                    page = await session.get_active_page()

                raw = await page.evaluate(
                    _EXTRACT_ELEMENTS_JS,
                    {"maxElements": self.max_elements, "obsId": obs_id},
                )
                raw_elements = raw.get("elements", [])
                raw_regions = raw.get("regions", [])
                elements = [
                    ObservedElement(
                        element_id=item["element_id"],
                        tag=item["tag"],
                        role=item["role"],
                        accessible_name=item["accessible_name"],
                        text=item["text"],
                        name=item["name"],
                        placeholder=item["placeholder"],
                        input_type=item["input_type"],
                        href=item["href"],
                        value=item["value"],
                        selected_value=item["selected_value"],
                        data_date=item.get("data_date", ""),
                        context_label=item.get("context_label", ""),
                        aria_selected=item.get("aria_selected"),
                        aria_expanded=item.get("aria_expanded"),
                        range_info=RangeMetadata(**item["range_info"]) if item.get("range_info") else None,
                        disabled=item["disabled"],
                        interactable=item["interactable"],
                        bbox=BoundingBox(**item["bbox"]),
                    )
                    for item in raw_elements
                ]
                visual_regions = [
                    VisualRegion(
                        region_id=rg["region_id"],
                        kind=rg["kind"],
                        tag=rg["tag"],
                        label=rg.get("label", ""),
                        bbox=BoundingBox(**rg["bbox"]),
                    )
                    for rg in raw_regions
                ]

                if include_screenshot:
                    try:
                        if annotate_screenshot and (raw_elements or raw_regions):
                            ov_start = time.perf_counter()
                            await page.evaluate(
                                _DRAW_SOM_OVERLAY_JS,
                                {"elements": raw_elements, "regions": raw_regions},
                            )
                            overlay_latency_ms = round((time.perf_counter() - ov_start) * 1000, 1)
                            is_annotated = True

                        shot_start = time.perf_counter()
                        png_bytes = await page.screenshot(type="png", full_page=False)
                        screenshot_hash = hashlib.sha256(png_bytes).hexdigest()[:16]
                        screenshot_b64 = base64.b64encode(png_bytes).decode("ascii")
                        screenshot_latency_ms = round((time.perf_counter() - shot_start) * 1000, 1)
                    finally:
                        if is_annotated:
                            try:
                                await page.evaluate(_REMOVE_SOM_OVERLAY_JS)
                            except PlaywrightError:
                                pass

                break
            except PlaywrightError as exc:
                if self._is_disconnect_error(session, page, exc):
                    raise RuntimeError(f"Browser disconnected or tab closed during observation: {exc}") from exc
                if self._is_navigation_context_error(exc) and attempt + 1 < self.max_nav_retries:
                    last_err = exc
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=5_000)
                    except PlaywrightError:
                        pass
                    await asyncio.sleep(0.25 * (attempt + 1))
                    continue
                raise

        if raw is None:
            raise last_err or RuntimeError("Failed to observe page due to repeated navigations.")

        try:
            title = await page.title()
        except Exception:
            title = ""

        tabs = await session.list_tabs()
        open_pages = session.pages
        active_tab_idx = open_pages.index(page) if page in open_pages else session.get_active_tab_index()
        obs_latency_ms = round((time.perf_counter() - start) * 1000, 1)
        self.latest_observation_id = obs_id

        return PageObservation(
            observation_id=obs_id,
            url=page.url,
            title=title,
            active_tab_index=active_tab_idx,
            tabs=tabs,
            elements=elements,
            visual_regions=visual_regions,
            viewport_width=int(raw.get("viewport_width") or 1280),
            viewport_height=int(raw.get("viewport_height") or 800),
            device_pixel_ratio=float(raw.get("device_pixel_ratio") or 1.0),
            text_excerpt=raw.get("text_excerpt", ""),
            screenshot_b64=screenshot_b64,
            screenshot_hash=screenshot_hash,
            is_annotated=is_annotated,
            observation_latency_ms=obs_latency_ms,
            overlay_latency_ms=overlay_latency_ms,
            screenshot_latency_ms=screenshot_latency_ms,
            element_count=len(elements),
        )
