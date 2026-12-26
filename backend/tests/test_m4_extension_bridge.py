import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.browser import (
    BrowserAdapter,
    BrowserSession,
    ExtensionBridge,
    ExtensionBrowserAdapter,
    PlaywrightBrowserAdapter,
)
from app.browser.actions import (
    ActionExecutionResult,
    ClickAction,
    PageObservation,
)
from app.browser.extension_bridge import (
    is_allowed_extension_origin,
    is_loopback_host,
    load_or_create_pairing_token,
    verify_pairing_token,
)
from app.main import create_app


class _M4Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        html = """<!doctype html>
        <html>
          <head><title>M4 Test</title></head>
          <body>
            <h1>M4_PAGE</h1>
            <input id="q" type="text" placeholder="Query" />
            <button id="go" onclick="document.getElementById('out').innerText='OK:'+document.getElementById('q').value">Go</button>
            <div id="out">IDLE</div>
          </body>
        </html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def m4_url():
    server = HTTPServer(("127.0.0.1", 0), _M4Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_security_helpers_and_pairing_token(tmp_path: Path):
    token_file = tmp_path / ".extension_token"
    t1 = load_or_create_pairing_token(token_path=token_file)
    t2 = load_or_create_pairing_token(token_path=token_file)
    assert t1 == t2 and len(t1) >= 24
    assert verify_pairing_token(t1, t2) is True
    assert verify_pairing_token("wrong", t2) is False
    assert verify_pairing_token(None, t2) is False

    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("192.168.1.5") is False
    assert is_loopback_host("8.8.8.8") is False

    assert is_allowed_extension_origin("chrome-extension://abcdefghijklmnop") is True
    assert is_allowed_extension_origin("https://evil.example.com") is False
    assert is_allowed_extension_origin("http://localhost:5173") is False
    assert is_allowed_extension_origin(None) is False


def test_browser_adapter_protocol_conformance():
    bridge = ExtensionBridge(pairing_token="x" * 32)
    ext_adapter = ExtensionBrowserAdapter(bridge)
    pw_adapter = PlaywrightBrowserAdapter(BrowserSession(headless=True))
    assert isinstance(ext_adapter, BrowserAdapter)
    assert isinstance(pw_adapter, BrowserAdapter)
    assert ext_adapter.mode == "extension"
    assert pw_adapter.mode == "managed"


def test_extension_pair_and_ws_auth_enforcement(tmp_path: Path):
    token = load_or_create_pairing_token(token_path=tmp_path / ".token")
    bridge = ExtensionBridge(pairing_token=token)
    app = create_app()
    app.state.extension_bridge = bridge

    with TestClient(app) as client:
        # Pair endpoint rejects non-extension origins.
        bad_pair = client.post("/api/extension/pair", headers={"origin": "https://evil.example.com"})
        assert bad_pair.status_code == 403

        # Pair endpoint succeeds for chrome-extension origin.
        ok_pair = client.post("/api/extension/pair", headers={"origin": "chrome-extension://deepdiveext"})
        assert ok_pair.status_code == 200
        assert ok_pair.json()["pairing_token"] == token

        # Status never leaks pairing token.
        st = client.get("/api/extension/status")
        assert st.status_code == 200
        assert "pairing_token" not in st.json()
        assert st.json()["connected"] is False

        # WS rejects non-extension origin.
        with pytest.raises(WebSocketDisconnect) as exc_origin:
            with client.websocket_connect(
                f"/ws/extension?token={token}",
                headers={"origin": "https://evil.example.com"},
            ):
                pass
        assert exc_origin.value.code == 4403

        # WS rejects invalid token.
        with pytest.raises(WebSocketDisconnect) as exc_tok:
            with client.websocket_connect(
                "/ws/extension?token=bad-token",
                headers={"origin": "chrome-extension://deepdiveext"},
            ):
                pass
        assert exc_tok.value.code == 4401

        # WS accepts valid origin + token and completes hello/ping handshake.
        with client.websocket_connect(
            f"/ws/extension?token={token}",
            headers={"origin": "chrome-extension://deepdiveext"},
        ) as ws:
            ws.send_json({"type": "hello", "browser": "brave", "extension_version": "0.2.0"})
            ack = ws.receive_json()
            assert ack == {"type": "hello_ack", "ok": True}

            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

            live = client.get("/api/extension/status").json()
            assert live["connected"] is True
            assert live["browser_name"] == "brave"


async def test_extension_adapter_rpc_roundtrip_and_disconnect_handling():
    class _FakeWS:
        def __init__(self, handler):
            self._handler = handler
            self.closed = False

        async def send_json(self, payload):
            if self.closed:
                raise ConnectionError("closed")
            if payload.get("type") == "command":
                asyncio.create_task(self._handler(payload))

        async def close(self, code=1000, reason=""):
            self.closed = True

    bridge = ExtensionBridge(pairing_token="a" * 32, command_timeout_seconds=2.0)
    popups = []
    bridge.on_popup(popups.append)

    async def _responder(cmd):
        method = cmd["method"]
        params = cmd["params"]
        req_id = cmd["request_id"]
        if method == "get_tabs":
            result = {
                "tabs": [
                    {
                        "tab_id": "ext_tab_1",
                        "index": 0,
                        "url": "https://github.com",
                        "title": "GitHub",
                        "owner": "user",
                        "active": True,
                        "state": "idle",
                    }
                ]
            }
        elif method == "create_tab":
            result = {
                "tab": {
                    "tab_id": "ext_tab_2",
                    "index": 1,
                    "url": params.get("url") or "about:blank",
                    "title": "New",
                    "owner": "agent",
                    "active": False,
                    "state": "active",
                    "assigned_task_id": params.get("task_id"),
                }
            }
        elif method == "observe":
            result = {
                "observation": {
                    "observation_id": "obs_1",
                    "url": "https://github.com/repos",
                    "title": "Repos",
                    "active_tab_index": 1,
                    "tabs": [],
                    "elements": [],
                    "element_count": 0,
                    "observation_latency_ms": 5.0,
                }
            }
        else:
            result = {
                "result": {
                    "action": method if method != "execute_action" else params["action"]["action"],
                    "success": True,
                    "latency_ms": 4.0,
                    "url_before": "https://github.com",
                    "url_after": params.get("url") or "https://github.com/repos",
                    "detail": f"mock {method}",
                }
            }
        await asyncio.sleep(0.01)
        await bridge.handle_message({"type": "response", "request_id": req_id, "ok": True, "result": result})

    fake_ws = _FakeWS(_responder)
    await bridge.attach(fake_ws)  # type: ignore[arg-type]
    adapter = ExtensionBrowserAdapter(bridge)

    tabs = await adapter.get_tabs()
    assert len(tabs) == 1 and tabs[0].tab_id == "ext_tab_1"

    new_tab = await adapter.create_tab("https://github.com", task_id="task-1", focus=False)
    assert new_tab.tab_id == "ext_tab_2" and new_tab.assigned_task_id == "task-1"

    # Concurrent RPC correlation
    nav_res, obs_res, clk_res = await asyncio.gather(
        adapter.navigate("ext_tab_2", "https://github.com/repos", task_id="task-1"),
        adapter.observe("ext_tab_2"),
        adapter.execute_action("ext_tab_2", ClickAction(element_id="e1"), task_id="task-1"),
    )
    assert isinstance(nav_res, ActionExecutionResult) and nav_res.success is True
    assert isinstance(obs_res, PageObservation) and obs_res.url == "https://github.com/repos"
    assert isinstance(clk_res, ActionExecutionResult) and clk_res.success is True

    # Popup event forwarded to registered handler
    await bridge.handle_message(
        {"type": "popup_created", "task_id": "task-1", "tab_id": "ext_tab_3", "opener_tab_id": "ext_tab_2"}
    )
    assert len(popups) == 1 and popups[0]["tab_id"] == "ext_tab_3"

    # Disconnect cleanly fails subsequent calls instead of hanging
    await bridge.detach(fake_ws)  # type: ignore[arg-type]
    with pytest.raises(ConnectionError, match="not connected"):
        await adapter.get_tabs()


def test_extension_visual_regions_validate_with_page_observation():
    obs = PageObservation.model_validate(
        {
            "observation_id": "obs_vr_1",
            "url": "https://web.whatsapp.com/",
            "title": "WhatsApp",
            "active_tab_index": 0,
            "tabs": [],
            "elements": [],
            "visual_regions": [
                {
                    "region_id": "v1",
                    "kind": "svg",
                    "tag": "svg",
                    "label": "svg",
                    "bbox": {"x": 10, "y": 20, "width": 120, "height": 120},
                },
                {
                    "region_id": "v2",
                    "kind": "canvas",
                    "tag": "canvas",
                    "label": "Chart",
                    "bbox": {"x": 200, "y": 50, "width": 300, "height": 200},
                },
                {
                    "region_id": "v3",
                    "kind": "custom",
                    "tag": "cg-board",
                    "label": "Chess board",
                    "bbox": {"x": 400, "y": 100, "width": 480, "height": 480},
                },
            ],
            "observation_latency_ms": 2.0,
        }
    )
    assert len(obs.visual_regions) == 3
    assert [(r.region_id, r.kind, r.tag) for r in obs.visual_regions] == [
        ("v1", "svg", "svg"),
        ("v2", "canvas", "canvas"),
        ("v3", "custom", "cg-board"),
    ]
    prompt_text = obs.to_compact_prompt_text()
    assert "[v1] <svg kind=svg>" in prompt_text
    assert "[v3] <cg-board kind=custom>" in prompt_text


async def test_playwright_browser_adapter_end_to_end(m4_url: str):
    session = BrowserSession(headless=True)
    await session.start()
    try:
        adapter = PlaywrightBrowserAdapter(session)
        tab = await adapter.create_tab(m4_url, task_id="pw-1", focus=False)
        assert tab.owner == "agent" and tab.assigned_task_id == "pw-1"

        obs = await adapter.observe(tab.tab_id)
        assert "M4_PAGE" in obs.text_excerpt
        inp = next(e for e in obs.elements if e.tag == "input")
        btn = next(e for e in obs.elements if e.tag == "button")

        t_res = await adapter.type(
            tab.tab_id,
            inp.element_id,
            "brave",
            expected_observation_id=obs.observation_id,
            task_id="pw-1",
        )
        assert t_res.success is True

        c_res = await adapter.click(
            tab.tab_id,
            btn.element_id,
            expected_observation_id=obs.observation_id,
            task_id="pw-1",
        )
        assert c_res.success is True

        obs2 = await adapter.observe(tab.tab_id)
        assert "OK:brave" in obs2.text_excerpt

        await adapter.release_task_tabs("pw-1")
        tabs_after = await adapter.get_tabs()
        t_after = next(t for t in tabs_after if t.tab_id == tab.tab_id)
        assert t_after.assigned_task_id is None
    finally:
        await session.close()


async def test_api_browser_tabs_extension_discovery_and_fallback(tmp_path: Path):
    """GET /api/browser/tabs queries connected ExtensionBridge and falls back cleanly."""
    from unittest.mock import AsyncMock

    from app.agent.manager import TaskManager
    from app.browser.tab_manager import ManagedTabInfo

    token = load_or_create_pairing_token(token_path=tmp_path / ".tabs_token")
    bridge = ExtensionBridge(pairing_token=token)
    app = create_app()
    app.state.extension_bridge = bridge

    pw_tabs = {
        "connected": True,
        "attached_via_cdp": False,
        "tabs": [
            {
                "tab_id": "pw_tab_1",
                "index": 0,
                "url": "https://pw.example",
                "title": "Playwright Tab",
                "owner": "agent",
                "active": True,
                "state": "idle",
                "assigned_task_id": None,
                "last_task_id": None,
            }
        ],
    }
    tm = TaskManager(keep_tabs_open=True)
    tm.list_shared_tabs = AsyncMock(return_value=dict(pw_tabs))  # type: ignore[method-assign]
    app.state.task_manager = tm

    with TestClient(app) as client:
        # 1. Disconnected extension falls back to Playwright without launching a browser.
        res_disc = client.get("/api/browser/tabs")
        assert res_disc.status_code == 200
        body_disc = res_disc.json()
        assert body_disc["attached_via_extension"] is False
        assert body_disc["tabs"][0]["tab_id"] == "pw_tab_1"

    # 2. Connected extension returns Brave user-owned + task-assigned tabs.
    class _FakeWS:
        async def send_json(self, payload):
            if payload.get("type") == "command" and payload.get("method") == "get_tabs":
                await bridge.handle_message(
                    {
                        "type": "response",
                        "request_id": payload["request_id"],
                        "ok": True,
                        "result": {
                            "tabs": [
                                {
                                    "tab_id": "ext_tab_10",
                                    "index": 0,
                                    "url": "https://github.com",
                                    "title": "GitHub",
                                    "owner": "user",
                                    "active": True,
                                    "state": "idle",
                                    "assigned_task_id": None,
                                },
                                {
                                    "tab_id": "ext_tab_11",
                                    "index": 1,
                                    "url": "https://docs.python.org",
                                    "title": "Python Docs",
                                    "owner": "agent",
                                    "active": False,
                                    "state": "active",
                                    "assigned_task_id": "task_xyz",
                                },
                            ]
                        },
                    }
                )

        async def close(self, code=1000, reason=""):
            return None

    fake_ws = _FakeWS()
    await bridge.attach(fake_ws)  # type: ignore[arg-type]
    with TestClient(app) as client:
        res_conn = client.get("/api/browser/tabs")
        assert res_conn.status_code == 200
        body_conn = res_conn.json()
        assert body_conn["connected"] is True
        assert body_conn["attached_via_extension"] is True
        assert len(body_conn["tabs"]) == 2
        assert body_conn["tabs"][0]["owner"] == "user"
        assert body_conn["tabs"][0]["assigned_task_id"] is None
        assert body_conn["tabs"][1]["owner"] == "agent"
        assert body_conn["tabs"][1]["assigned_task_id"] == "task_xyz"

    # 3. Empty Brave window returns an empty tab list (not an error).
    class _EmptyWS:
        async def send_json(self, payload):
            if payload.get("type") == "command" and payload.get("method") == "get_tabs":
                await bridge.handle_message(
                    {
                        "type": "response",
                        "request_id": payload["request_id"],
                        "ok": True,
                        "result": {"tabs": []},
                    }
                )

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_EmptyWS())  # type: ignore[arg-type]
    with TestClient(app) as client:
        res_empty = client.get("/api/browser/tabs")
        assert res_empty.status_code == 200
        assert res_empty.json()["connected"] is True
        assert res_empty.json()["tabs"] == []

    # 4. Extension RPC failure falls back safely to Playwright.
    class _ErrorWS:
        async def send_json(self, payload):
            if payload.get("type") == "command" and payload.get("method") == "get_tabs":
                await bridge.handle_message(
                    {
                        "type": "response",
                        "request_id": payload["request_id"],
                        "ok": False,
                        "error": "Extension crashed",
                    }
                )

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_ErrorWS())  # type: ignore[arg-type]
    with TestClient(app) as client:
        res_err = client.get("/api/browser/tabs")
        assert res_err.status_code == 200
        body_err = res_err.json()
        assert body_err["attached_via_extension"] is False
        assert body_err["tabs"][0]["tab_id"] == "pw_tab_1"

