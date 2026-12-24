import functools
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest

from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    ClickAction,
    CloseTabAction,
    NavigateAction,
    NewTabAction,
    PressKeyAction,
    ScrollAction,
    SelectOptionAction,
    SwitchTabAction,
    TypeAction,
)

TEST_HTML = """<!doctype html>
<html>
  <head><title>DEEPDIVE Test Fixture</title></head>
  <body style="min-height: 2000px; font-family: sans-serif; padding: 20px;">
    <h1>Flight Search Fixture</h1>
    <input id="origin" name="origin" placeholder="From city" />
    <input id="dest" name="dest" placeholder="To city" />
    <select id="cabin" name="cabin">
      <option value="economy">Economy</option>
      <option value="business">Business</option>
    </select>
    <button id="search-btn" onclick="
      document.getElementById('result').innerText =
        'Results: ' +
        document.getElementById('origin').value + ' -> ' +
        document.getElementById('dest').value + ' (' +
        document.getElementById('cabin').value + ')';
    ">Search Flights</button>
    <div id="result">No search yet</div>
    <input type="hidden" name="secret" value="ignore-me" />
    <div aria-hidden="true">
      <input type="text" placeholder="Hidden duplicate" />
      <li role="option">Hidden option</li>
    </div>
    <div style="display:none;">
      <button>Hidden ancestor button</button>
    </div>
    <a href="/second">Go to second page</a>
  </body>
</html>
"""

SECOND_HTML = """<!doctype html>
<html>
  <head><title>Second Page</title></head>
  <body><h1>Second Fixture Page</h1></body>
</html>
"""


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = SECOND_HTML if self.path == "/second" else TEST_HTML
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def local_server_url():
    server = HTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_browser_observe_interact_and_tabs(local_server_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()

    await session.start()
    try:
        # 1. Navigate
        nav = await executor.execute(session, NavigateAction(url=local_server_url))
        assert nav.success is True
        assert nav.navigation_latency_ms is not None
        assert nav.url_after.startswith(local_server_url)

        # 2. Observe DOM without screenshot (fast path)
        obs = await observer.observe(session, include_screenshot=False)
        assert obs.title == "DEEPDIVE Test Fixture"
        assert obs.screenshot_b64 is None
        assert obs.observation_latency_ms >= 0
        # Hidden inputs, aria-hidden duplicates, and display:none ancestors must NOT be included
        assert all(el.input_type != "hidden" for el in obs.elements)
        assert all(el.placeholder != "Hidden duplicate" for el in obs.elements)
        assert all(el.text != "Hidden option" for el in obs.elements)
        assert all(el.text != "Hidden ancestor button" for el in obs.elements)

        # Map elements dynamically by placeholder/text (no hardcoded selectors!)
        origin = next(el for el in obs.elements if el.placeholder == "From city")
        dest = next(el for el in obs.elements if el.placeholder == "To city")
        cabin = next(el for el in obs.elements if el.tag == "select")
        search_btn = next(el for el in obs.elements if el.text == "Search Flights")

        # 3. Type, Select, Click
        assert (await executor.execute(session, TypeAction(element_id=origin.element_id, text="BLR"))).success
        assert (await executor.execute(session, TypeAction(element_id=dest.element_id, text="IXJ"))).success
        assert (await executor.execute(session, SelectOptionAction(element_id=cabin.element_id, value="business"))).success
        assert (await executor.execute(session, ClickAction(element_id=search_btn.element_id))).success

        # 4. Verify result via re-observation with screenshot
        obs_after = await observer.observe(session, include_screenshot=True)
        assert "Results: BLR -> IXJ (business)" in obs_after.text_excerpt
        assert obs_after.screenshot_b64 is not None
        assert obs_after.screenshot_latency_ms is not None
        assert "[e1]" in obs_after.to_compact_prompt_text()

        # 5. Scroll & PressKey
        assert (await executor.execute(session, ScrollAction(direction="down", amount=300))).success
        assert (await executor.execute(session, PressKeyAction(key="Tab"))).success

        # 6. Multi-tab: New tab -> switch back -> close
        new_tab = await executor.execute(session, NewTabAction(url=f"{local_server_url}/second"))
        assert new_tab.success
        assert len(session.pages) == 2
        assert session.get_active_tab_index() == 1

        switch = await executor.execute(session, SwitchTabAction(tab_index=0))
        assert switch.success
        assert session.get_active_tab_index() == 0

        close = await executor.execute(session, CloseTabAction(tab_index=1))
        assert close.success
        assert len(session.pages) == 1
    finally:
        await session.close()


async def test_executor_blocks_dangerous_schemes_and_bad_ids(local_server_url: str):
    session = BrowserSession(headless=True)
    executor = ActionExecutor()

    await session.start()
    try:
        res_js = await executor.execute(session, NavigateAction(url="javascript:alert(1)"))
        assert res_js.success is False
        assert "Blocked URL scheme" in (res_js.error or "")

        res_file = await executor.execute(session, NavigateAction(url="file:///C:/Windows/win.ini"))
        assert res_file.success is False
        assert "Blocked URL scheme" in (res_file.error or "")

        await executor.execute(session, NavigateAction(url=local_server_url))
        bad_id = await executor.execute(session, ClickAction(element_id='e1"][onclick="evil'))
        assert bad_id.success is False
        assert "Invalid element_id" in (bad_id.error or "")
    finally:
        await session.close()
