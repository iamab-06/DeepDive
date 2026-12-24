import asyncio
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
    ClickAtAction,
    DoneAction,
    DragBetweenAction,
    MoveMouseAction,
    NavigateAction,
    PageObservation,
)
from app.permissions import PermissionDecisionStatus, PermissionEngine, PermissionPolicy

VISUAL_HTML = """<!doctype html>
<html>
  <head><title>CBVI Fixture</title></head>
  <body style="font-family: sans-serif; padding: 16px;">
    <button id="send-btn" style="width: 100px; height: 36px;">Send Email</button>
    <button id="nav-btn" onclick="window.location.href='/next'">Next Page</button>
    <div id="click-out">NONE</div>

    <h3>Canvas Drawing</h3>
    <canvas id="draw" width="300" height="180" style="border: 1px solid #333; display: block;"></canvas>
    <div id="draw-out">STROKES=0</div>

    <h3>Custom Grid Board</h3>
    <cg-board id="board" style="display: block; width: 160px; height: 160px; background: #ddd; position: relative;">
      <div id="piece" style="width: 40px; height: 40px; background: #7c3aed; position: absolute; left: 20px; top: 100px;"></div>
    </cg-board>
    <div id="board-out">MOVED=0</div>

    <script>
      const canvas = document.getElementById('draw');
      const ctx = canvas.getContext('2d');
      let drawing = false;
      let strokes = 0;
      canvas.addEventListener('mousedown', (e) => {
        drawing = true;
        const r = canvas.getBoundingClientRect();
        ctx.beginPath();
        ctx.moveTo(e.clientX - r.left, e.clientY - r.top);
      });
      canvas.addEventListener('mousemove', (e) => {
        if (!drawing) return;
        const r = canvas.getBoundingClientRect();
        ctx.lineTo(e.clientX - r.left, e.clientY - r.top);
        ctx.strokeStyle = '#7c3aed';
        ctx.lineWidth = 4;
        ctx.stroke();
      });
      window.addEventListener('mouseup', () => {
        if (drawing) {
          drawing = false;
          strokes++;
          document.getElementById('draw-out').innerText = 'STROKES=' + strokes;
        }
      });

      const board = document.getElementById('board');
      let dragging = false;
      board.addEventListener('mousedown', () => { dragging = true; });
      board.addEventListener('mouseup', (e) => {
        if (dragging) {
          dragging = false;
          const r = board.getBoundingClientRect();
          document.getElementById('piece').style.left = (e.clientX - r.left - 20) + 'px';
          document.getElementById('piece').style.top = (e.clientY - r.top - 20) + 'px';
          document.getElementById('board-out').innerText = 'MOVED=1';
        }
      });

      document.body.addEventListener('click', (e) => {
        if (e.target.id === 'draw') {
          document.getElementById('click-out').innerText = 'CLICKED_CANVAS';
        }
      });
    </script>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = "<!doctype html><html><body><h1>NEXT</h1></body></html>" if self.path == "/next" else VISUAL_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def visual_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_cbvi_canvas_drag_board_drag_click_at_and_dpr(visual_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=visual_url))
        obs = await observer.observe(session, include_screenshot=True, annotate_screenshot=True)

        assert obs.viewport_width > 0 and obs.viewport_height > 0
        assert obs.device_pixel_ratio >= 1.0
        assert obs.screenshot_hash is not None
        assert len(obs.visual_regions) >= 2
        assert any(r.kind == "canvas" for r in obs.visual_regions)
        assert any(r.tag == "cg-board" for r in obs.visual_regions)
        assert "Viewport:" in obs.to_compact_prompt_text()

        canvas_reg = next(r for r in obs.visual_regions if r.kind == "canvas")
        board_reg = next(r for r in obs.visual_regions if r.tag == "cg-board")

        # 1. Valid click_at & move_mouse on canvas
        cx = canvas_reg.bbox.x + 20
        cy = canvas_reg.bbox.y + 20
        r_mv = await executor.execute(
            session,
            MoveMouseAction(x=cx, y=cy, observation_id=obs.observation_id),
            current_observation=obs,
        )
        assert r_mv.success is True
        r_click = await executor.execute(
            session,
            ClickAtAction(x=cx, y=cy, observation_id=obs.observation_id),
            current_observation=obs,
        )
        assert r_click.success is True

        # 2. Continuous mouse stroke drag on <canvas>
        r_draw = await executor.execute(
            session,
            DragBetweenAction(
                start_x=canvas_reg.bbox.x + 30,
                start_y=canvas_reg.bbox.y + 30,
                end_x=canvas_reg.bbox.x + 200,
                end_y=canvas_reg.bbox.y + 120,
                observation_id=obs.observation_id,
                duration_ms=200,
            ),
            current_observation=obs,
        )
        assert r_draw.success is True

        obs_after_draw = await observer.observe(session, include_screenshot=True)
        assert "STROKES=2" in obs_after_draw.text_excerpt
        assert obs_after_draw.screenshot_hash != obs.screenshot_hash

        # 3. Custom board drag (<cg-board>)
        r_board = await executor.execute(
            session,
            DragBetweenAction(
                start_x=board_reg.bbox.x + 40,
                start_y=board_reg.bbox.y + 120,
                end_x=board_reg.bbox.x + 40,
                end_y=board_reg.bbox.y + 40,
                observation_id=obs_after_draw.observation_id,
                duration_ms=180,
            ),
            current_observation=obs_after_draw,
        )
        assert r_board.success is True
        obs_after_board = await observer.observe(session)
        assert "MOVED=1" in obs_after_board.text_excerpt
    finally:
        await session.close()


async def test_cbvi_rejects_stale_out_of_bounds_resize_and_navigation(visual_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=visual_url))
        obs = await observer.observe(session, include_screenshot=True)

        # Out-of-viewport rejected
        oob = await executor.execute(
            session,
            ClickAtAction(x=9999, y=9999, observation_id=obs.observation_id),
            current_observation=obs,
        )
        assert oob.success is False
        assert "outside visible viewport" in (oob.error or "")

        # Stale observation ID rejected
        stale = await executor.execute(
            session,
            ClickAtAction(x=50, y=50, observation_id="obs_old123"),
            current_observation=obs,
        )
        assert stale.success is False
        assert "Stale observation_id" in (stale.error or "")

        # Viewport resize invalidates old observation coordinates
        page = await session.get_active_page()
        await page.set_viewport_size({"width": 900, "height": 600})
        resized = await executor.execute(
            session,
            ClickAtAction(x=50, y=50, observation_id=obs.observation_id),
            current_observation=obs,
        )
        assert resized.success is False
        assert "Viewport resized" in (resized.error or "")

        # Navigation invalidates old observation coordinates
        obs2 = await observer.observe(session)
        await executor.execute(session, NavigateAction(url=f"{visual_url}/next"))
        nav_stale = await executor.execute(
            session,
            ClickAtAction(x=50, y=50, observation_id=obs2.observation_id),
            current_observation=obs2,
        )
        assert nav_stale.success is False
        assert "navigated" in (nav_stale.error or "").lower()
    finally:
        await session.close()


async def test_cbvi_drag_releases_mouse_on_cancellation(visual_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=visual_url))
        obs = await observer.observe(session)
        canvas_reg = next(r for r in obs.visual_regions if r.kind == "canvas")

        cancel = asyncio.Event()
        cancel.set()
        res = await executor.execute(
            session,
            DragBetweenAction(
                start_x=canvas_reg.bbox.x + 20,
                start_y=canvas_reg.bbox.y + 20,
                end_x=canvas_reg.bbox.x + 150,
                end_y=canvas_reg.bbox.y + 100,
                observation_id=obs.observation_id,
                duration_ms=200,
            ),
            current_observation=obs,
            cancel_event=cancel,
        )
        assert res.success is False
        assert "cancelled" in (res.error or "").lower()

        # Verify mouse button was released cleanly in the finally block (STROKES=1 fired on mouseup)
        obs_after = await observer.observe(session)
        assert "STROKES=1" in obs_after.text_excerpt
    finally:
        await session.close()


async def test_cbvi_permission_engine_checks_and_agent_loop_canvas(visual_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    await session.start()
    try:
        await ActionExecutor().execute(session, NavigateAction(url=visual_url))
        obs = await observer.observe(session)

        engine = PermissionEngine(policy=PermissionPolicy(allow_localhost=True))

        # Coordinate click landing on "Send Email" button triggers Category B approval!
        send_el = next(e for e in obs.elements if e.text == "Send Email")
        hit_send = engine.evaluate(
            ClickAtAction(
                x=send_el.bbox.x + send_el.bbox.width / 2,
                y=send_el.bbox.y + send_el.bbox.height / 2,
                observation_id=obs.observation_id,
            ),
            observation=obs,
            task_id="t-perm",
        )
        assert hit_send.status == PermissionDecisionStatus.REQUIRE_APPROVAL
        assert hit_send.rule_id == "coordinate_sensitive_target"

        # Out-of-viewport blocked
        oob = engine.evaluate(
            ClickAtAction(x=-5, y=20, observation_id=obs.observation_id),
            observation=obs,
        )
        assert oob.status == PermissionDecisionStatus.BLOCK
        assert oob.rule_id == "out_of_viewport_coordinates"

        # AgentLoop completes a canvas stroke and verifies via screenshot_hash diff
        class _DrawDecider:
            async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
                if "STROKES=1" in observation.text_excerpt:
                    return AgentDecision(thought="Done drawing", action=DoneAction(final_answer="Canvas stroke verified"))
                c = next(r for r in observation.visual_regions if r.kind == "canvas")
                return AgentDecision(
                    thought="Draw line on canvas",
                    action=DragBetweenAction(
                        start_x=c.bbox.x + 30,
                        start_y=c.bbox.y + 30,
                        end_x=c.bbox.x + 180,
                        end_y=c.bbox.y + 90,
                        observation_id=observation.observation_id,
                    ),
                )

        loop = AgentLoop(
            session=session,
            observer=observer,
            executor=ActionExecutor(),
            permissions=engine,
            decider=_DrawDecider(),
        )
        res = await loop.run(TaskState(task_id="t-draw", objective="Draw a line on canvas"))
        assert res.status == TaskStatus.COMPLETED
        drag_steps = [s for s in res.history if s.action.get("action") == "drag_between"]
        assert len(drag_steps) == 1
        assert drag_steps[0].verified is True
    finally:
        await session.close()


async def test_cbvi_works_over_cdp(visual_url: str):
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
            ex = ActionExecutor()
            ob = PageObserver()
            await ex.execute(session, NavigateAction(url=visual_url))
            obs = await ob.observe(session, include_screenshot=True)
            c = next(r for r in obs.visual_regions if r.kind == "canvas")
            r = await ex.execute(
                session,
                DragBetweenAction(
                    start_x=c.bbox.x + 25,
                    start_y=c.bbox.y + 25,
                    end_x=c.bbox.x + 160,
                    end_y=c.bbox.y + 110,
                    observation_id=obs.observation_id,
                ),
                current_observation=obs,
            )
            assert r.success is True
            obs2 = await ob.observe(session)
            assert "STROKES=1" in obs2.text_excerpt
            await session.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
