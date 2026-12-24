import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest
from playwright.async_api import async_playwright

from app.agent.loop import AgentLoop
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    AdjustSliderAction,
    DoneAction,
    NavigateAction,
    PageObservation,
    SetRangeAction,
)
from app.permissions import PermissionDecisionStatus, PermissionEngine, PermissionPolicy

RANGE_HTML = """<!doctype html>
<html>
  <head><title>Range Controls Fixture</title></head>
  <body style="font-family: sans-serif; padding: 24px;">
    <h2>Native Range</h2>
    <input id="native-price" type="range" min="1000" max="10000" step="500" value="5000"
           aria-label="Max Price"
           oninput="document.getElementById('native-out').innerText = 'PRICE=' + this.value" />
    <div id="native-out">PRICE=5000</div>

    <h2>Custom Horizontal ARIA Slider (keyboard)</h2>
    <div style="width: 240px; height: 24px; background: #eee; position: relative;">
      <div id="h-slider" role="slider" tabindex="0" aria-label="Departure Hour"
           aria-valuemin="0" aria-valuemax="24" aria-valuenow="6"
           style="width: 16px; height: 24px; background: #7c3aed; position: absolute; left: 60px;"
           onkeydown="
             let v = Number(this.getAttribute('aria-valuenow'));
             if (event.key === 'ArrowRight') v = Math.min(24, v + 1);
             if (event.key === 'ArrowLeft') v = Math.max(0, v - 1);
             if (event.key === 'Home') v = 0;
             if (event.key === 'End') v = 24;
             this.setAttribute('aria-valuenow', String(v));
             document.getElementById('h-out').innerText = 'HOUR=' + v;
           "></div>
    </div>
    <div id="h-out">HOUR=6</div>

    <h2>Custom Vertical Slider (pointer drag only)</h2>
    <div id="v-track" class="range-slider" style="width: 24px; height: 200px; background: #eee; position: relative;"
         onmouseup="
           const r = this.getBoundingClientRect();
           const ratio = 1 - Math.max(0, Math.min(1, (event.clientY - r.top) / r.height));
           const v = Math.round(ratio * 100);
           const thumb = document.getElementById('v-slider');
           thumb.setAttribute('aria-valuenow', String(v));
           document.getElementById('v-out').innerText = 'VERT=' + v;
         ">
      <div id="v-slider" role="slider" tabindex="0" aria-label="Vertical Filter"
           aria-orientation="vertical" aria-valuemin="0" aria-valuemax="100" aria-valuenow="20"
           style="width: 24px; height: 16px; background: #7c3aed; position: absolute; bottom: 40px;"></div>
    </div>
    <div id="v-out">VERT=20</div>

    <h2>Dual-Handle Time Range</h2>
    <div data-range="true" style="width: 260px; padding: 8px; background: #f4f4f5;">
      <input id="min-hr" type="range" min="0" max="24" step="1" value="0" aria-label="Earliest departure"
             oninput="updateDual()" />
      <input id="max-hr" type="range" min="0" max="24" step="1" value="24" aria-label="Latest departure"
             oninput="updateDual()" />
    </div>
    <div id="dual-out">RANGE=0..24</div>
    <script>
      function updateDual() {
        document.getElementById('dual-out').innerText =
          'RANGE=' + document.getElementById('min-hr').value + '..' + document.getElementById('max-hr').value;
      }
    </script>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(RANGE_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def range_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_native_range_step_and_bounds(range_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=range_url))
        obs = await observer.observe(session)

        native = next(e for e in obs.elements if e.accessible_name == "Max Price")
        assert native.range_info is not None
        assert native.range_info.min_value == 1000
        assert native.range_info.max_value == 10000
        assert native.range_info.step == 500
        assert "range=[1000..10000" in obs.to_compact_prompt_text()

        # Respects step increment (7200 snaps to 7000)
        res = await executor.execute(
            session,
            AdjustSliderAction(element_id=native.element_id, target_value=7200),
            expected_observation_id=obs.observation_id,
        )
        assert res.success is True
        assert "7000" in res.detail

        # Out-of-range rejected
        bad = await executor.execute(
            session,
            AdjustSliderAction(element_id=native.element_id, target_value=50000),
            expected_observation_id=obs.observation_id,
        )
        assert bad.success is False
        assert "above slider maximum" in (bad.error or "")

        # Stale observation ID rejected
        stale = await executor.execute(
            session,
            AdjustSliderAction(element_id=native.element_id, target_value=6000),
            expected_observation_id="obs_stale123",
        )
        assert stale.success is False
        assert "Stale element_id" in (stale.error or "")
    finally:
        await session.close()


async def test_custom_horizontal_vertical_and_dual_handle_sliders(range_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=range_url))
        obs = await observer.observe(session)

        # Horizontal ARIA slider via keyboard
        h_slider = next(e for e in obs.elements if e.accessible_name == "Departure Hour")
        h_res = await executor.execute(
            session,
            AdjustSliderAction(element_id=h_slider.element_id, target_value=16),
            expected_observation_id=obs.observation_id,
        )
        assert h_res.success is True
        assert "16" in h_res.detail

        # Vertical custom slider via pointer drag fallback
        v_slider = next(e for e in obs.elements if e.accessible_name == "Vertical Filter")
        assert v_slider.range_info is not None
        assert v_slider.range_info.orientation == "vertical"
        v_res = await executor.execute(
            session,
            AdjustSliderAction(element_id=v_slider.element_id, target_value=75),
            expected_observation_id=obs.observation_id,
        )
        assert v_res.success is True
        assert "Dragged" in v_res.detail

        # Dual-handle range control
        min_hr = next(e for e in obs.elements if e.accessible_name == "Earliest departure")
        assert min_hr.range_info is not None
        assert min_hr.range_info.is_dual_handle is True
        assert min_hr.range_info.handle_role == "min"
        dual_res = await executor.execute(
            session,
            SetRangeAction(element_id=min_hr.element_id, min_value=16, max_value=22),
            expected_observation_id=obs.observation_id,
        )
        assert dual_res.success is True
        obs_after = await observer.observe(session)
        assert "RANGE=16..22" in obs_after.text_excerpt
    finally:
        await session.close()


def test_permission_engine_checks_range_actions():
    engine = PermissionEngine()
    assert engine.evaluate(AdjustSliderAction(element_id="e12", target_value=16)).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(SetRangeAction(element_id="e12", min_value=16, max_value=22)).status == PermissionDecisionStatus.ALLOW

    # Malformed element ID blocked
    bad_id = engine.evaluate(AdjustSliderAction(element_id='e1"][evil', target_value=16))
    assert bad_id.status == PermissionDecisionStatus.BLOCK
    assert bad_id.rule_id == "invalid_element_id"

    # Impossible range (min > max) blocked
    bad_range = engine.evaluate(SetRangeAction(element_id="e12", min_value=22, max_value=16))
    assert bad_range.status == PermissionDecisionStatus.BLOCK
    assert bad_range.rule_id == "invalid_range_bounds"
    assert len(engine.audit_log) == 4


async def test_agent_loop_verifies_slider_change(range_url: str):
    class _SliderDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if observation.url == "about:blank":
                return AgentDecision(thought="Open page", action=NavigateAction(url=range_url))
            h = next(e for e in observation.elements if e.accessible_name == "Departure Hour")
            if h.range_info and h.range_info.current_value != 16:
                return AgentDecision(
                    thought="Set departure after 4 PM",
                    action=AdjustSliderAction(element_id=h.element_id, target_value=16),
                )
            return AgentDecision(thought="Done", action=DoneAction(final_answer="Set departure hour to 16:00"))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_SliderDecider(),
        )
        res = await loop.run(TaskState(task_id="t-slider", objective="Set departure slider to 16"))
        assert res.status == TaskStatus.COMPLETED
        slider_steps = [s for s in res.history if s.action.get("action") == "adjust_slider"]
        assert len(slider_steps) == 1
        assert slider_steps[0].verified is True
        assert slider_steps[0].transition_occurred is True
    finally:
        await session.close()


async def test_range_controls_work_over_cdp(range_url: str):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    async with async_playwright() as p:
        exe = p.chromium.executable_path

    with tempfile.TemporaryDirectory() as profile_dir:
        proc = subprocess.Popen(
            [
                exe,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 10.0
            while time.time() < deadline:
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0)
                    break
                except Exception:
                    time.sleep(0.2)

            session = BrowserSession(cdp_url=f"http://127.0.0.1:{port}")
            await session.start()
            executor = ActionExecutor()
            observer = PageObserver()
            await executor.execute(session, NavigateAction(url=range_url))
            obs = await observer.observe(session)
            native = next(e for e in obs.elements if e.accessible_name == "Max Price")
            res = await executor.execute(
                session,
                AdjustSliderAction(element_id=native.element_id, target_value=8000),
                expected_observation_id=obs.observation_id,
            )
            assert res.success is True
            assert "8000" in res.detail
            await session.close()
            assert proc.poll() is None
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
