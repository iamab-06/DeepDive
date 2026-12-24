import asyncio
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import pytest
from playwright.async_api import async_playwright

from app.agent.loop import AgentLoop
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import (
    ActionExecutor,
    BrowserSession,
    PageObserver,
    validate_cdp_url,
)
from app.browser.actions import DoneAction, NavigateAction, NewTabAction, PageObservation
from app.permissions import PermissionEngine, PermissionPolicy

SESSION_HTML = """<!doctype html>
<html>
  <head><title>CDP Fixture</title></head>
  <body>
    <h1>CDP Authorized Session</h1>
    <button id="ok">Continue</button>
    <div id="cookie"></div>
    <script>
      document.getElementById('cookie').innerText = 'COOKIE=' + document.cookie;
    </script>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(SESSION_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_cdp(port: int, timeout_s: float = 10.0) -> None:
    deadline = time.time() + timeout_s
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"CDP endpoint did not come up on port {port}")


@pytest.fixture(scope="module")
def local_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_validate_cdp_url_enforces_loopback_only():
    assert validate_cdp_url("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert validate_cdp_url("http://localhost:9222") == "http://localhost:9222"
    assert validate_cdp_url("ws://127.0.0.1:9222/devtools/browser/abc") == "ws://127.0.0.1:9222/devtools/browser/abc"

    for bad in [
        "",
        "file:///etc/passwd",
        "http://192.168.1.50:9222",
        "http://evil.example:9222",
        "http://user:pass@127.0.0.1:9222",
        "http://10.0.0.5:9222",
    ]:
        with pytest.raises(ValueError):
            validate_cdp_url(bad)


async def test_cdp_attach_tabs_cookies_disconnect_and_reconnect(local_url: str):
    """Launch a real external Chromium with a dedicated profile, then attach over CDP."""
    port = _free_port()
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
            _wait_for_cdp(port)
            cdp_url = f"http://127.0.0.1:{port}"

            # 1. Attach over CDP and verify existing tab discovery
            session = BrowserSession(cdp_url=cdp_url)
            await session.start()
            assert session.attached_via_cdp is True
            assert session.is_connected is True
            tabs = await session.list_tabs()
            assert len(tabs) >= 1

            # Navigate existing tab to fixture & set an authorized session cookie
            await ActionExecutor().execute(session, NavigateAction(url=local_url))
            page = await session.get_active_page()
            await page.evaluate("() => { document.cookie = 'deepdive_auth=authorized; path=/'; }")
            await page.reload(wait_until="domcontentloaded")
            await ActionExecutor().execute(session, NewTabAction(url=local_url))
            obs = await PageObserver().observe(session, include_screenshot=True, annotate_screenshot=True)
            assert obs.is_annotated is True
            assert "deepdive_auth=authorized" in obs.text_excerpt

            # 3. Disconnect DEEPDIVE — MUST NOT terminate external browser!
            await session.close()
            assert proc.poll() is None, "Closing CDP session must NOT kill the user's browser!"

            # 4. Reconnect cleanly and run an AgentLoop task with PermissionEngine
            await session.reconnect()
            assert session.is_connected is True

            class _FinishDecider:
                async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
                    return AgentDecision(thought="Verified cookie", action=DoneAction(final_answer=observation.text_excerpt[:80]))

            loop = AgentLoop(
                session=session,
                observer=PageObserver(),
                executor=ActionExecutor(),
                permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
                decider=_FinishDecider(),
            )
            res = await loop.run(TaskState(task_id="t-cdp", objective="Verify CDP session"))
            assert res.status == TaskStatus.COMPLETED
            assert "deepdive_auth=authorized" in (res.final_answer or "")

            # 5. Simulate external browser closure mid-session -> is_connected becomes False
            proc.terminate()
            proc.wait(timeout=5)
            await asyncio.sleep(0.3)
            assert session.is_connected is False
            await session.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
