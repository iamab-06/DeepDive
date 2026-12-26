from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import secrets
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import WebSocket

from app.browser.actions import (
    ActionExecutionResult,
    BrowserAction,
    PageObservation,
)
from app.browser.tab_manager import ManagedTabInfo

logger = logging.getLogger(__name__)

_DEFAULT_TOKEN_PATH = Path(__file__).resolve().parents[2] / ".extension_token"
_ALLOWED_ORIGIN_PREFIXES = (
    "chrome-extension://",
    "extension://",
)


def is_loopback_host(host: str | None) -> bool:
    """Allow only loopback addresses (and FastAPI TestClient's synthetic host)."""
    if not host:
        return False
    low = host.strip().lower()
    if low in {"localhost", "testclient"}:
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def is_allowed_extension_origin(origin: str | None, *, allow_empty: bool = False) -> bool:
    """Accept only browser-extension origins (reject normal HTTP/HTTPS webpages)."""
    if not origin:
        return allow_empty
    low = origin.strip().lower()
    return any(low.startswith(prefix) for prefix in _ALLOWED_ORIGIN_PREFIXES)


def load_or_create_pairing_token(
    *,
    configured_token: str = "",
    token_path: Path | None = None,
) -> str:
    """Return configured pairing token or lazily create a local per-install secret."""
    if configured_token.strip():
        return configured_token.strip()
    path = token_path or _DEFAULT_TOKEN_PATH
    if path.exists():
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 24:
            return existing
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")
    return token


def compute_screenshot_hash(screenshot_b64: str | None) -> str | None:
    """Compute the same 16-char SHA-256 hex digest used by Playwright PageObserver."""
    if not screenshot_b64:
        return None
    raw_bytes = base64.b64decode(screenshot_b64)
    return hashlib.sha256(raw_bytes).hexdigest()[:16]


def verify_pairing_token(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


class ExtensionBridge:
    """Manages authenticated loopback WebSocket RPC to the DEEPDIVE MV3 extension."""

    def __init__(
        self,
        *,
        pairing_token: str,
        command_timeout_seconds: float = 20.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._pairing_token = pairing_token
        self._command_timeout_seconds = command_timeout_seconds
        self._on_event = on_event

        self._ws: WebSocket | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._browser_info: dict[str, Any] = {}
        self._connected_at: float | None = None
        self._last_seen_at: float | None = None
        self._popup_handlers: list[Callable[[dict[str, Any]], None]] = []

    @property
    def pairing_token(self) -> str:
        return self._pairing_token

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    @property
    def status_snapshot(self) -> dict[str, Any]:
        return {
            "connected": self.is_connected,
            "browser_name": self._browser_info.get("browser", ""),
            "browser_version": self._browser_info.get("browser_version", ""),
            "extension_version": self._browser_info.get("extension_version", ""),
            "connected_at": self._connected_at,
            "last_seen_at": self._last_seen_at,
            "pending_requests": len(self._pending),
        }

    def on_popup(self, handler: Callable[[dict[str, Any]], None]) -> None:
        self._popup_handlers.append(handler)

    def verify_token(self, provided: str | None) -> bool:
        return verify_pairing_token(provided, self._pairing_token)

    async def attach(self, ws: WebSocket) -> None:
        """Bind an already-authenticated extension WebSocket (closing any stale one)."""
        if self._ws is not None and self._ws is not ws:
            try:
                await self._ws.close(code=1000, reason="Replaced by newer extension connection")
            except Exception:
                pass
            self._fail_pending("Extension connection replaced.")
        self._ws = ws
        now = time.time()
        self._connected_at = now
        self._last_seen_at = now
        logger.info("Extension bridge connected.")

    async def detach(self, ws: WebSocket) -> None:
        if self._ws is ws:
            self._ws = None
            self._browser_info = {}
            self._fail_pending("Browser extension disconnected.")
            logger.info("Extension bridge disconnected.")

    def _fail_pending(self, reason: str) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(ConnectionError(reason))

    async def handle_message(self, payload: dict[str, Any]) -> None:
        self._last_seen_at = time.time()
        msg_type = payload.get("type")

        if msg_type == "hello":
            self._browser_info = {
                "browser": str(payload.get("browser", "chromium"))[:40],
                "browser_version": str(payload.get("browser_version", ""))[:40],
                "extension_version": str(payload.get("extension_version", ""))[:40],
            }
            if self._ws is not None:
                await self._ws.send_json({"type": "hello_ack", "ok": True})
            return

        if msg_type == "ping":
            if self._ws is not None:
                await self._ws.send_json({"type": "pong", "ts": time.time()})
            return

        if msg_type == "response":
            req_id = payload.get("request_id")
            if isinstance(req_id, str):
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    if payload.get("ok"):
                        fut.set_result(payload.get("result") or {})
                    else:
                        err = str(payload.get("error") or "Extension command failed.")
                        fut.set_exception(RuntimeError(err))
            return

        if msg_type == "popup_created":
            for handler in list(self._popup_handlers):
                try:
                    handler(payload)
                except Exception as exc:
                    logger.debug("Popup handler error: %s", exc)
            if self._on_event is not None:
                self._on_event(payload)
            return

        if msg_type in {"tab_closed", "tab_updated"} and self._on_event is not None:
            self._on_event(payload)

    async def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        ws = self._ws
        if ws is None:
            raise ConnectionError(
                "Browser extension is not connected. Open Brave/Chrome with the DEEPDIVE extension enabled."
            )
        req_id = f"req_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        envelope = {
            "type": "command",
            "request_id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            await ws.send_json(envelope)
            wait_s = timeout if timeout is not None else self._command_timeout_seconds
            return await asyncio.wait_for(fut, timeout=wait_s)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise TimeoutError(f"Extension command '{method}' timed out after {wait_s:.1f}s.") from exc
        except Exception:
            self._pending.pop(req_id, None)
            raise


class ExtensionBrowserAdapter:
    """BrowserAdapter backed by the authenticated MV3 ExtensionBridge."""

    def __init__(self, bridge: ExtensionBridge) -> None:
        self.bridge = bridge

    @property
    def is_connected(self) -> bool:
        return self.bridge.is_connected

    @property
    def mode(self) -> str:
        return "extension"

    async def get_tabs(self) -> list[ManagedTabInfo]:
        res = await self.bridge.send_command("get_tabs")
        tabs_raw = res.get("tabs") or []
        return [ManagedTabInfo.model_validate(t) for t in tabs_raw]

    async def create_tab(
        self,
        url: str | None = None,
        *,
        task_id: str | None = None,
        focus: bool = False,
    ) -> ManagedTabInfo:
        res = await self.bridge.send_command(
            "create_tab",
            {"url": url, "task_id": task_id, "focus": focus},
        )
        return ManagedTabInfo.model_validate(res["tab"])

    async def navigate(
        self,
        tab_id: str,
        url: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "navigate",
            {"tab_id": tab_id, "url": url, "task_id": task_id},
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def observe(
        self,
        tab_id: str,
        *,
        include_screenshot: bool = False,
        annotate_screenshot: bool = True,
        max_elements: int = 80,
    ) -> PageObservation:
        res = await self.bridge.send_command(
            "observe",
            {
                "tab_id": tab_id,
                "include_screenshot": include_screenshot,
                "annotate_screenshot": annotate_screenshot,
                "max_elements": max_elements,
            },
        )
        obs = PageObservation.model_validate(res["observation"])
        if obs.screenshot_b64 and not obs.screenshot_hash:
            obs.screenshot_hash = compute_screenshot_hash(obs.screenshot_b64)
        return obs

    async def click(
        self,
        tab_id: str,
        element_id: str,
        *,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "click",
            {
                "tab_id": tab_id,
                "element_id": element_id,
                "expected_observation_id": expected_observation_id,
                "task_id": task_id,
            },
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def type(
        self,
        tab_id: str,
        element_id: str,
        text: str,
        *,
        clear_first: bool = True,
        press_enter: bool = False,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "type",
            {
                "tab_id": tab_id,
                "element_id": element_id,
                "text": text,
                "clear_first": clear_first,
                "press_enter": press_enter,
                "expected_observation_id": expected_observation_id,
                "task_id": task_id,
            },
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def scroll(
        self,
        tab_id: str,
        *,
        direction: str = "down",
        amount: int = 600,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "scroll",
            {"tab_id": tab_id, "direction": direction, "amount": amount, "task_id": task_id},
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def press_key(
        self,
        tab_id: str,
        key: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "execute_action",
            {
                "tab_id": tab_id,
                "action": {"action": "press_key", "key": key},
                "task_id": task_id,
            },
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def switch_tab(
        self,
        tab_id: str,
        tab_index: int,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "switch_tab",
            {"tab_id": tab_id, "tab_index": tab_index, "task_id": task_id},
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def close_tab(
        self,
        tab_id: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        res = await self.bridge.send_command(
            "close_tab",
            {"tab_id": tab_id, "task_id": task_id},
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def execute_action(
        self,
        tab_id: str,
        action: BrowserAction,
        *,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        if cancel_event is not None and cancel_event.is_set():
            return ActionExecutionResult(
                action=action.action,
                success=False,
                latency_ms=0.0,
                url_before=current_observation.url if current_observation else "",
                url_after=current_observation.url if current_observation else "",
                error="Cancelled before dispatch.",
            )
        act_name = action.action
        if act_name == "navigate":
            return await self.navigate(tab_id, action.url, task_id=task_id)
        if act_name == "click":
            return await self.click(
                tab_id,
                action.element_id,
                expected_observation_id=expected_observation_id,
                task_id=task_id,
            )
        if act_name == "type":
            return await self.type(
                tab_id,
                action.element_id,
                action.text,
                clear_first=action.clear_first,
                press_enter=action.press_enter,
                expected_observation_id=expected_observation_id,
                task_id=task_id,
            )
        if act_name == "scroll":
            return await self.scroll(
                tab_id,
                direction=action.direction,
                amount=action.amount,
                task_id=task_id,
            )
        if act_name == "press_key":
            return await self.press_key(tab_id, action.key, task_id=task_id)
        if act_name == "switch_tab":
            return await self.switch_tab(tab_id, action.tab_index, task_id=task_id)
        if act_name == "close_tab":
            return await self.close_tab(tab_id, task_id=task_id)
        if act_name == "new_tab":
            tab = await self.create_tab(action.url, task_id=task_id, focus=False)
            return ActionExecutionResult(
                action="new_tab",
                success=True,
                latency_ms=0.0,
                url_before=current_observation.url if current_observation else "",
                url_after=tab.url,
                opened_new_tab=True,
                new_tab_id=tab.tab_id,
                detail=f"Opened new tab {tab.tab_id} ({tab.url})",
            )
        if act_name in {"adjust_slider", "set_range"}:
            url = current_observation.url if current_observation else ""
            return ActionExecutionResult(
                action=act_name,
                success=False,
                latency_ms=0.0,
                url_before=url,
                url_after=url,
                error=f"Unsupported operation '{act_name}' on ExtensionBrowserAdapter (use Playwright mode for slider actions).",
            )
        if act_name == "wait":
            await asyncio.sleep(action.seconds)
            url = current_observation.url if current_observation else ""
            return ActionExecutionResult(
                action="wait",
                success=True,
                latency_ms=round(action.seconds * 1000, 1),
                url_before=url,
                url_after=url,
                detail=f"Waited {action.seconds}s",
            )

        res = await self.bridge.send_command(
            "execute_action",
            {
                "tab_id": tab_id,
                "action": action.model_dump(mode="json"),
                "expected_observation_id": expected_observation_id,
                "task_id": task_id,
            },
        )
        return ActionExecutionResult.model_validate(res["result"])

    async def extract_chess_board(
        self,
        tab_id: str,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Query the extension content script for a structured Lichess <cg-board> snapshot."""
        res = await self.bridge.send_command(
            "extract_chess_board",
            {"tab_id": tab_id, "task_id": task_id},
        )
        board = res.get("board")
        if board is None:
            return None
        if not isinstance(board, dict):
            raise ValueError("Malformed chess board snapshot received from extension.")
        return board

    async def release_task_tabs(self, task_id: str) -> None:
        if not self.bridge.is_connected:
            return
        try:
            await self.bridge.send_command("release_task_tabs", {"task_id": task_id}, timeout=5.0)
        except Exception as exc:
            logger.debug("Ignored release_task_tabs error for %s: %s", task_id, exc)
