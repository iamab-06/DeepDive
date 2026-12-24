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
from app.browser.actions import ClickAction, DoneAction, NavigateAction, PageObservation
from app.permissions import PermissionEngine, PermissionPolicy

INDEX_HTML = """<!doctype html>
<html>
  <head><title>Nav Stability Home</title></head>
  <body>
    <a id="full-nav" href="/target">Play against computer</a>
    <button id="spa-nav" onclick="
      history.pushState({}, '', '/spa-game');
      document.getElementById('status').innerText = 'SPA_READY';
    ">SPA Play</button>
    <button id="dyn-only" onclick="
      document.getElementById('status').innerText = 'DYN_UPDATED';
    ">Update DOM</button>
    <button id="delayed-redirect" onclick="
      setTimeout(() => { window.location.href = '/redirected'; }, 120);
    ">Delayed Redirect</button>
    <div id="status">HOME</div>
  </body>
</html>
"""

TARGET_HTML = """<!doctype html>
<html>
  <head><title>Computer Game</title></head>
  <body><h1>GAME_STARTED</h1><button id="play">Start</button></body>
</html>
"""

REDIRECTED_HTML = """<!doctype html>
<html>
  <head><title>Redirected</title></head>
  <body><h1>REDIRECT_COMPLETE</h1></body>
</html>
"""


class _NavHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/target":
            body = TARGET_HTML
        elif self.path == "/redirected":
            body = REDIRECTED_HTML
        elif self.path == "/slow":
            time.sleep(2.0)
            body = TARGET_HTML
        else:
            body = INDEX_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def nav_url():
    server = HTTPServer(("127.0.0.1", 0), _NavHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_full_nav_spa_nav_dynamic_update_and_stale_id(nav_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()
    await session.start()
    try:
        # 1. Normal navigation
        r_nav = await executor.execute(session, NavigateAction(url=nav_url))
        assert r_nav.success is True
        obs_home = await observer.observe(session, include_screenshot=True)

        # 2. Dynamic DOM update without navigation
        dyn_btn = next(e for e in obs_home.elements if e.text == "Update DOM")
        r_dyn = await executor.execute(
            session, ClickAction(element_id=dyn_btn.element_id), expected_observation_id=obs_home.observation_id
        )
        assert r_dyn.success is True
        obs_dyn = await observer.observe(session)
        assert "DYN_UPDATED" in obs_dyn.text_excerpt

        # 3. SPA pushState navigation
        spa_btn = next(e for e in obs_dyn.elements if e.text == "SPA Play")
        r_spa = await executor.execute(
            session, ClickAction(element_id=spa_btn.element_id), expected_observation_id=obs_dyn.observation_id
        )
        assert r_spa.success is True
        assert r_spa.url_after.endswith("/spa-game")
        obs_spa = await observer.observe(session)
        assert "SPA_READY" in obs_spa.text_excerpt

        # 4. Full-page navigation via link click + stale ID rejection
        await executor.execute(session, NavigateAction(url=nav_url))
        obs_before_full = await observer.observe(session)
        link = next(e for e in obs_before_full.elements if e.text == "Play against computer")
        r_full = await executor.execute(
            session, ClickAction(element_id=link.element_id), expected_observation_id=obs_before_full.observation_id
        )
        assert r_full.success is True
        assert r_full.url_after.endswith("/target")
        obs_target = await observer.observe(session)
        assert obs_target.observation_id != obs_before_full.observation_id
        assert "GAME_STARTED" in obs_target.text_excerpt

        # Old observation ID must be rejected after navigation
        stale = await executor.execute(
            session,
            ClickAction(element_id=link.element_id),
            expected_observation_id=obs_before_full.observation_id,
        )
        assert stale.success is False
        assert "Stale element_id" in (stale.error or "")
    finally:
        await session.close()


async def test_delayed_redirect_and_reload_during_observation(nav_url: str):
    """AgentLoop clicks a delayed-redirect button once and never repeats the click."""
    clicks = 0

    class _RedirectDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            nonlocal clicks
            if observation.url == "about:blank":
                return AgentDecision(thought="Open home", action=NavigateAction(url=nav_url))
            if "REDIRECT_COMPLETE" in observation.text_excerpt:
                return AgentDecision(thought="Done", action=DoneAction(final_answer="Redirected cleanly"))
            btn = next(e for e in observation.elements if e.text == "Delayed Redirect")
            clicks += 1
            return AgentDecision(thought="Click delayed redirect", action=ClickAction(element_id=btn.element_id))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_RedirectDecider(),
        )
        res = await loop.run(TaskState(task_id="t-redir", objective="Follow redirect"))
        assert res.status == TaskStatus.COMPLETED
        assert clicks == 1

        # Explicit reload mid-observation recovers via bounded retry
        page = await session.get_active_page()
        await page.evaluate("() => { setTimeout(() => location.reload(), 10); }")
        await asyncio.sleep(0.05)
        obs = await PageObserver().observe(session, include_screenshot=True)
        assert obs.observation_id.startswith("obs_")
    finally:
        await session.close()


async def test_navigation_timeout_and_disconnect_distinguished(nav_url: str):
    session = BrowserSession(headless=True)
    await session.start()
    try:
        # Short timeout triggers clean failure without crashing
        short_exec = ActionExecutor(action_timeout_ms=200)
        res_to = await short_exec.execute(session, NavigateAction(url=f"{nav_url}/slow"))
        assert res_to.success is False
        assert res_to.error is not None

        # Disconnected browser raises RuntimeError immediately (not retried as navigation)
        await session.close()
        with pytest.raises(RuntimeError, match="disconnected"):
            await PageObserver().observe(session)
    finally:
        await session.close()


async def test_navigation_stability_over_cdp(nav_url: str):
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
            await ex.execute(session, NavigateAction(url=nav_url))
            obs = await ob.observe(session)
            link = next(e for e in obs.elements if e.text == "Play against computer")
            r = await ex.execute(session, ClickAction(element_id=link.element_id), expected_observation_id=obs.observation_id)
            assert r.success is True
            assert r.url_after.endswith("/target")
            obs2 = await ob.observe(session)
            assert "GAME_STARTED" in obs2.text_excerpt
            await session.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
