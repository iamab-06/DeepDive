from pathlib import Path

from playwright.async_api import async_playwright

from app.agent.delta import compute_observation_delta
from app.agent.recovery import FailureKind, diagnose_failure
from app.browser.actions import PageObservation

OBS_JS_PATH = Path(__file__).resolve().parents[2] / "extension" / "content_observer.js"

DYNAMIC_MATRIX_HTML = """<!doctype html>
<html><body>
  <button id="open-modal">Open Modal</button>
  <input id="combo" role="combobox" aria-label="Search item" placeholder="Search..." />
  <div id="picker" style="display:none;margin-top:8px;">
    <button id="item-a">Option Alpha</button>
  </div>
  <div id="modal-root"></div>
  <div id="status">IDLE</div>
  <script>
    document.getElementById("open-modal").addEventListener("click", () => {
      document.getElementById("modal-root").innerHTML = `
        <div role="dialog" aria-label="Editor Modal" style="position:fixed;left:40px;top:40px;width:420px;height:280px;background:#fff;border:1px solid #888;">
          <input id="title-inp" aria-label="Title" style="width:300px;height:28px;" />
          <div id="rich-editor" contenteditable="true" style="width:360px;height:140px;border:1px solid #ccc;"></div>
          <button id="save-btn">Submit</button>
        </div>`;
    });
    document.getElementById("combo").addEventListener("input", (e) => {
      const picker = document.getElementById("picker");
      if (e.target.value.trim().length > 0) {
        picker.style.display = "block";
        picker.innerHTML = `<div role="option" id="opt-1" style="padding:8px;width:160px;height:32px;background:#eee;">Result: ${e.target.value}</div>`;
        document.getElementById("opt-1").addEventListener("pointerdown", (ev) => {
          if (ev.isTrusted) document.getElementById("status").textContent = "SELECTED_TRUSTED";
        });
      }
    });
  </script>
</body></html>"""


def _to_obs(raw: dict, obs_id: str) -> PageObservation:
    return PageObservation.model_validate(
        {
            "observation_id": obs_id,
            "url": raw["url"],
            "title": raw["title"],
            "active_tab_index": 0,
            "tabs": [],
            "elements": raw["elements"],
            "element_count": len(raw["elements"]),
            "visual_regions": raw.get("visual_regions", []),
            "text_excerpt": raw["text_excerpt"],
            "viewport_width": raw["viewport_width"],
            "viewport_height": raw["viewport_height"],
            "observation_latency_ms": 1.0,
        }
    )


async def test_chromium_matrix_modal_contenteditable_delta_and_stale_picker():
    obs_js = OBS_JS_PATH.read_text(encoding="utf-8")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.set_content(DYNAMIC_MATRIX_HTML)
        await page.add_script_tag(content=obs_js)

        # 1. Baseline observation -> open modal -> verify ObservationDelta detects dialog + fields.
        raw_before = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'm1' })")
        obs_before = _to_obs(raw_before, "m1")
        open_btn = next(e for e in obs_before.elements if e.text == "Open Modal")
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "click", "elementId": open_btn.element_id},
        )
        raw_modal = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'm2' })")
        obs_modal = _to_obs(raw_modal, "m2")
        delta_modal = compute_observation_delta(obs_before, obs_modal)
        assert delta_modal.dialog_appeared is True
        assert delta_modal.meaningful_change is True
        assert len(delta_modal.fields_added) >= 2

        # 2. Contenteditable editor without explicit role="textbox" gets role="textbox" & exact delta.
        editor = next(e for e in obs_modal.elements if e.role == "textbox")
        title_inp = next(e for e in obs_modal.elements if e.accessible_name == "Title")
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": title_inp.element_id, "text": "Phase 3A", "clearFirst": True},
        )
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": editor.element_id, "text": "Verified body", "clearFirst": True},
        )
        raw_filled = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'm3' })")
        obs_filled = _to_obs(raw_filled, "m3")
        delta_filled = compute_observation_delta(obs_modal, obs_filled)
        assert len(delta_filled.fields_changed) == 2
        assert "Phase 3A" in delta_filled.summary
        assert "Verified body" in delta_filled.summary

        # 3. Dynamic re-render invalidating old element_id classifies as STALE_ELEMENT.
        await page.evaluate("document.getElementById('modal-root').innerHTML = ''")
        stale_res = await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "click", "elementId": editor.element_id},
        )
        assert stale_res["success"] is False
        diag = diagnose_failure(error=stale_res["error"], observation_id="m3")
        assert diag.kind == FailureKind.STALE_ELEMENT
        assert diag.needs_screenshot is True

        # 4. Combobox reveals role="option" which escalates to trusted CDP pointer click.
        raw_combo = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'm4' })")
        obs_combo = _to_obs(raw_combo, "m4")
        combo_el = next(e for e in obs_combo.elements if e.accessible_name == "Search item")
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": combo_el.element_id, "text": "deepdive", "clearFirst": True},
        )
        raw_opts = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'm5' })")
        opt_el = next(e for e in raw_opts["elements"] if e["role"] == "option")
        esc_res = await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "click", "elementId": opt_el["element_id"]},
        )
        assert esc_res["needs_cdp_click"] is True
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": esc_res["x"], "y": esc_res["y"]})
        await cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": esc_res["x"], "y": esc_res["y"], "button": "left", "clickCount": 1})
        await cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": esc_res["x"], "y": esc_res["y"], "button": "left", "clickCount": 1})
        assert await page.text_content("#status") == "SELECTED_TRUSTED"

        await browser.close()
