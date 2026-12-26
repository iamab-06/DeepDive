import asyncio
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agent.loop import AgentLoop
from app.agent.manager import TaskManager, _select_reusable_extension_tab
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ExtensionBridge, ExtensionBrowserAdapter
from app.browser.tab_manager import ManagedTabInfo
from app.browser.actions import (
    AdjustSliderAction,
    BoundingBox,
    ClickAction,
    DoneAction,
    NavigateAction,
    ObservedElement,
    PageObservation,
    PressKeyAction,
    TypeAction,
)
from app.main import create_app
from app.permissions import PermissionEngine, PermissionPolicy


class _MockExtensionWS:
    """Simulates the Brave MV3 extension service worker over ExtensionBridge."""

    def __init__(self, bridge: ExtensionBridge) -> None:
        self.bridge = bridge
        self.next_tab_id = 100
        self.tabs: dict[str, dict[str, Any]] = {}
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.released_tasks: list[str] = []
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("closed")
        if payload.get("type") == "command":
            asyncio.create_task(self._handle(payload))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True

    async def _handle(self, cmd: dict[str, Any]) -> None:
        method = cmd["method"]
        params = cmd["params"]
        req_id = cmd["request_id"]
        self.commands.append((method, params))

        if method == "get_tabs":
            await self.bridge.handle_message(
                {
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {"tabs": list(self.tabs.values())},
                }
            )
            return

        if method == "create_tab":
            self.next_tab_id += 1
            tid = f"ext_tab_{self.next_tab_id}"
            tab = {
                "tab_id": tid,
                "index": len(self.tabs),
                "url": params.get("url") or "about:blank",
                "title": "Agent Tab",
                "owner": "agent",
                "active": False,
                "state": "active",
                "assigned_task_id": params.get("task_id"),
            }
            self.tabs[tid] = tab
            await self.bridge.handle_message(
                {"type": "response", "request_id": req_id, "ok": True, "result": {"tab": tab}}
            )
            return

        if method == "navigate":
            tid = params["tab_id"]
            before = self.tabs[tid]["url"]
            self.tabs[tid]["url"] = params["url"]
            await self.bridge.handle_message(
                {
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "result": {
                            "action": "navigate",
                            "success": True,
                            "latency_ms": 2.0,
                            "url_before": before,
                            "url_after": params["url"],
                            "detail": f"Navigated to {params['url']}",
                        }
                    },
                }
            )
            return

        if method == "observe":
            tid = params["tab_id"]
            url = self.tabs[tid]["url"]
            state_text = self.tabs[tid].get("state_text", "READY")
            obs = {
                "observation_id": f"obs_{tid}_{len(self.commands)}",
                "url": url,
                "title": f"Mock {url}",
                "active_tab_index": self.tabs[tid]["index"],
                "tabs": [],
                "elements": [
                    {
                        "element_id": "e1",
                        "tag": "input",
                        "text": "",
                        "name": "q",
                        "placeholder": "Search",
                        "bbox": {"x": 10, "y": 10, "width": 120, "height": 30},
                    },
                    {
                        "element_id": "e2",
                        "tag": "button",
                        "text": "Send",
                        "name": "send",
                        "bbox": {"x": 150, "y": 10, "width": 80, "height": 30},
                    },
                ],
                "element_count": 2,
                "text_excerpt": f"URL={url} STATE={state_text}",
                "observation_latency_ms": 1.0,
            }
            await self.bridge.handle_message(
                {"type": "response", "request_id": req_id, "ok": True, "result": {"observation": obs}}
            )
            return

        if method in {"type", "click", "scroll", "execute_action"}:
            tid = params["tab_id"]
            url = self.tabs[tid]["url"]
            act_name = params["action"]["action"] if method == "execute_action" else method
            if method == "type":
                self.tabs[tid]["state_text"] = f"TYPED={params.get('text')}"
            elif method == "click":
                self.tabs[tid]["state_text"] = "CLICKED_SEND"
            elif act_name == "press_key":
                self.tabs[tid]["state_text"] = f"KEY={params['action']['key']}"
            await self.bridge.handle_message(
                {
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "result": {
                            "action": act_name,
                            "success": True,
                            "latency_ms": 1.5,
                            "url_before": url,
                            "url_after": url,
                            "detail": f"Executed {act_name}",
                        }
                    },
                }
            )
            return

        if method == "release_task_tabs":
            task_id = params["task_id"]
            self.released_tasks.append(task_id)
            for t in self.tabs.values():
                if t.get("assigned_task_id") == task_id:
                    t["assigned_task_id"] = None
                    t["state"] = "completed"
            await self.bridge.handle_message(
                {"type": "response", "request_id": req_id, "ok": True, "result": {"released": True}}
            )
            return


async def _wait_for_status(state: TaskState, targets: set[TaskStatus], timeout: float = 10.0) -> TaskStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if state.status in targets:
            return state.status
        await asyncio.sleep(0.03)
    return state.status


async def test_extension_mode_missing_bridge_returns_503_without_launching_playwright():
    pw_launched = False

    def _fail_session_factory():
        nonlocal pw_launched
        pw_launched = True
        raise AssertionError("Playwright must NOT be launched in extension mode!")

    bridge = ExtensionBridge(pairing_token="s" * 32)
    tm = TaskManager(
        browser_mode="extension",
        extension_bridge_getter=lambda: bridge,
        session_factory=_fail_session_factory,
    )
    with pytest.raises(ConnectionError, match="no browser extension is connected"):
        await tm.create_and_start_task(objective="Open GitHub")
    assert pw_launched is False

    app = create_app()
    app.state.task_manager = tm
    with TestClient(app) as client:
        res = client.post("/api/tasks", json={"objective": "Open GitHub"})
        assert res.status_code == 503
        assert "extension" in res.json()["detail"].lower()
    assert pw_launched is False


def test_invalid_browser_mode_rejected():
    tm = TaskManager(browser_mode="invalid_driver")
    with pytest.raises(ValueError, match="Unsupported BROWSER_MODE"):
        tm.resolved_browser_mode()


async def test_agent_loop_runs_directly_with_extension_adapter_no_playwright():
    bridge = ExtensionBridge(pairing_token="k" * 32)
    ws = _MockExtensionWS(bridge)
    await bridge.attach(ws)  # type: ignore[arg-type]
    adapter = ExtensionBrowserAdapter(bridge)
    tab = await adapter.create_tab("https://github.com", task_id="ext-1", focus=False)

    step_idx = {"n": 0}

    class _SeqDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            step_idx["n"] += 1
            if step_idx["n"] == 1:
                return AgentDecision(thought="Nav", action=NavigateAction(url="https://github.com/iamab-06"))
            if step_idx["n"] == 2:
                return AgentDecision(thought="Type", action=TypeAction(element_id="e1", text="deepdive"))
            if step_idx["n"] == 3:
                return AgentDecision(thought="Key", action=PressKeyAction(key="Enter"))
            if step_idx["n"] == 4:
                return AgentDecision(
                    thought="Try unsupported slider",
                    action=AdjustSliderAction(element_id="e1", target_value=50.0),
                )
            return AgentDecision(thought="Done", action=DoneAction(final_answer="Repos checked"))

    loop = AgentLoop(
        adapter=adapter,
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_SeqDecider(),
    )
    state = TaskState(task_id="ext-1", objective="Check GitHub repos", assigned_tab_id=tab.tab_id)
    final = await loop.run(state)

    assert final.status == TaskStatus.COMPLETED
    assert final.final_answer == "Repos checked"
    # Unsupported operation recorded cleanly as failed step (no crash, no silent success).
    slider_step = next(s for s in final.history if s.action.get("action") == "adjust_slider")
    assert slider_step.execution_success is False
    assert "Unsupported operation" in (slider_step.error or "")


async def test_task_manager_extension_mode_concurrent_isolation_and_approval():
    bridge = ExtensionBridge(pairing_token="m" * 32)
    ws = _MockExtensionWS(bridge)
    await bridge.attach(ws)  # type: ignore[arg-type]

    pw_launched = False

    def _no_pw():
        nonlocal pw_launched
        pw_launched = True
        raise AssertionError("Playwright must not be launched in extension mode")

    class _TaskDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if "approve" in state.objective.lower():
                if "CLICKED_SEND" in observation.text_excerpt:
                    return AgentDecision(thought="Done", action=DoneAction(final_answer="APPROVED_SENT"))
                return AgentDecision(thought="Send", action=ClickAction(element_id="e2"))
            if "cancel" in state.objective.lower():
                await asyncio.sleep(0.15)
                return AgentDecision(thought="Wait", action=NavigateAction(url="https://example.com/slow"))
            return AgentDecision(thought="Done", action=DoneAction(final_answer=f"DONE:{state.task_id}"))

    tm = TaskManager(
        browser_mode="extension",
        extension_bridge_getter=lambda: bridge,
        decider_factory=_TaskDecider,
        session_factory=_no_pw,
        policy_factory=lambda: PermissionPolicy(),
        max_concurrent_tasks=3,
    )
    try:
        t_ok = await tm.create_and_start_task(objective="Quick research", start_url="https://example.com/ok")
        t_app = await tm.create_and_start_task(objective="Approve send", start_url="https://example.com/send")
        t_can = await tm.create_and_start_task(objective="Cancel me", start_url="https://example.com/cancel")

        assert await _wait_for_status(t_ok, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert await _wait_for_status(t_app, {TaskStatus.AWAITING_APPROVAL}) == TaskStatus.AWAITING_APPROVAL

        # Distinct tabs in Brave extension
        assert len({t_ok.assigned_tab_id, t_app.assigned_tab_id, t_can.assigned_tab_id}) == 3

        # Cancel t_can without affecting t_app
        await tm.cancel_task(t_can.task_id)
        assert await _wait_for_status(t_can, {TaskStatus.CANCELLED}) == TaskStatus.CANCELLED
        assert t_app.status == TaskStatus.AWAITING_APPROVAL

        # Approve t_app and verify completion + tab release
        await tm.approve_or_reject(t_app.task_id, approved=True)
        assert await _wait_for_status(t_app, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert t_app.final_answer == "APPROVED_SENT"

        assert t_ok.task_id in ws.released_tasks
        assert t_app.task_id in ws.released_tasks
        assert t_can.task_id in ws.released_tasks
        assert pw_launched is False
    finally:
        await tm.shutdown()


def test_select_reusable_extension_tab_matching_rules():
    tabs = [
        ManagedTabInfo(
            tab_id="ext_1",
            index=0,
            url="https://example.com/other",
            title="Other",
            owner="user",
            active=True,
            assigned_task_id=None,
        ),
        ManagedTabInfo(
            tab_id="ext_2",
            index=1,
            url="https://contexto.me/en/unlimited",
            title="Contexto Busy",
            owner="user",
            active=False,
            assigned_task_id="busy-task",
        ),
        ManagedTabInfo(
            tab_id="ext_3",
            index=2,
            url="https://contexto.me/en/unlimited/",
            title="Contexto Idle",
            owner="user",
            active=False,
            assigned_task_id=None,
        ),
        ManagedTabInfo(
            tab_id="ext_4",
            index=3,
            url="https://docs.python.org/3/library/asyncio.html",
            title="Asyncio Docs",
            owner="user",
            active=False,
            assigned_task_id=None,
        ),
    ]

    # Exact URL match (trailing-slash normalized), skipping busy tab ext_2.
    picked = _select_reusable_extension_tab(
        tabs,
        objective="Use the EXISTING browser tab open at https://contexto.me/en/unlimited. Do not create a new tab.",
        start_url=None,
        resolved_strategy="reuse_existing",
    )
    assert picked is not None
    assert picked.tab_id == "ext_3"

    # Same-host path prefix / host fallback when exact URL doesn't match.
    picked_host = _select_reusable_extension_tab(
        tabs,
        objective="Check https://docs.python.org/3/",
        start_url=None,
        resolved_strategy="reuse_existing",
    )
    assert picked_host is not None
    assert picked_host.tab_id == "ext_4"

    # reuse_existing with no URL match returns None so caller falls back to create_tab.
    assert (
        _select_reusable_extension_tab(
            tabs,
            objective="Use existing tab for https://wikipedia.org",
            start_url=None,
            resolved_strategy="reuse_existing",
        )
        is None
    )

    # reuse_active with no URL match falls back to the active idle tab.
    picked_active = _select_reusable_extension_tab(
        tabs,
        objective="Summarize this page",
        start_url=None,
        resolved_strategy="reuse_active",
    )
    assert picked_active is not None
    assert picked_active.tab_id == "ext_1"

    # Existing-tab keyword match (no explicit URL in objective, e.g. WhatsApp GIF task).
    wa_tabs = [
        ManagedTabInfo(
            tab_id="ext_gmail",
            index=0,
            url="https://mail.google.com/mail/u/0/#inbox",
            title="Inbox - Gmail",
            owner="user",
            active=True,
            assigned_task_id=None,
        ),
        ManagedTabInfo(
            tab_id="ext_wa_busy",
            index=1,
            url="https://web.whatsapp.com/",
            title="(1) WhatsApp",
            owner="user",
            active=False,
            assigned_task_id="other-task",
        ),
        ManagedTabInfo(
            tab_id="ext_wa_idle",
            index=2,
            url="https://web.whatsapp.com/",
            title="(186) WhatsApp",
            owner="user",
            active=False,
            assigned_task_id=None,
        ),
    ]
    picked_wa = _select_reusable_extension_tab(
        wa_tabs,
        objective='Open WhatsApp in my existing browser tab. Search for "Jiya", find a funny GIF.',
        start_url=None,
        resolved_strategy="reuse_existing",
    )
    assert picked_wa is not None
    assert picked_wa.tab_id == "ext_wa_idle"


async def test_extension_mode_reuses_existing_idle_matching_tab_without_create_tab():
    bridge = ExtensionBridge(pairing_token="r" * 32)
    ws = _MockExtensionWS(bridge)
    ws.tabs["ext_ctx_1"] = {
        "tab_id": "ext_ctx_1",
        "index": 0,
        "url": "https://contexto.me/en/unlimited",
        "title": "Contexto",
        "owner": "user",
        "active": False,
        "state": "idle",
        "assigned_task_id": None,
    }
    await bridge.attach(ws)  # type: ignore[arg-type]

    class _DoneDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Done", action=DoneAction(final_answer="REUSED"))

    tm = TaskManager(
        browser_mode="extension",
        extension_bridge_getter=lambda: bridge,
        decider_factory=_DoneDecider,
        policy_factory=lambda: PermissionPolicy(),
    )
    try:
        objective = (
            "Use the EXISTING browser tab open at https://contexto.me/en/unlimited. "
            "Do not create a new tab. Click the Contexto guess input field, enter water, "
            "and execute a separate press_key('Enter') action."
        )
        state = await tm.create_and_start_task(objective=objective)
        assert await _wait_for_status(state, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert state.assigned_tab_id == "ext_ctx_1"
        assert state.final_answer == "REUSED"
        assert [m for m, _ in ws.commands if m == "create_tab"] == []
        assert ws.tabs["ext_ctx_1"]["owner"] == "user"
    finally:
        await tm.shutdown()


async def test_extension_mode_does_not_hijack_busy_matching_tab():
    bridge = ExtensionBridge(pairing_token="b" * 32)
    ws = _MockExtensionWS(bridge)
    ws.tabs["ext_ctx_busy"] = {
        "tab_id": "ext_ctx_busy",
        "index": 0,
        "url": "https://contexto.me/en/unlimited",
        "title": "Contexto Busy",
        "owner": "user",
        "active": True,
        "state": "active",
        "assigned_task_id": "other-task-123",
    }
    await bridge.attach(ws)  # type: ignore[arg-type]

    class _DoneDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Done", action=DoneAction(final_answer="ISOLATED"))

    tm = TaskManager(
        browser_mode="extension",
        extension_bridge_getter=lambda: bridge,
        decider_factory=_DoneDecider,
        policy_factory=lambda: PermissionPolicy(),
    )
    try:
        objective = (
            "Use the EXISTING browser tab open at https://contexto.me/en/unlimited. "
            "Do not create a new tab."
        )
        state = await tm.create_and_start_task(objective=objective)
        assert await _wait_for_status(state, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert state.assigned_tab_id != "ext_ctx_busy"
        assert len([m for m, _ in ws.commands if m == "create_tab"]) == 1
        assert ws.tabs["ext_ctx_busy"]["assigned_task_id"] == "other-task-123"
    finally:
        await tm.shutdown()


async def test_extension_mode_new_tab_strategy_ignores_existing_matching_tab():
    bridge = ExtensionBridge(pairing_token="n" * 32)
    ws = _MockExtensionWS(bridge)
    ws.tabs["ext_ctx_idle"] = {
        "tab_id": "ext_ctx_idle",
        "index": 0,
        "url": "https://contexto.me/en/unlimited",
        "title": "Contexto",
        "owner": "user",
        "active": True,
        "state": "idle",
        "assigned_task_id": None,
    }
    await bridge.attach(ws)  # type: ignore[arg-type]

    class _DoneDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Done", action=DoneAction(final_answer="NEW_TAB"))

    tm = TaskManager(
        browser_mode="extension",
        extension_bridge_getter=lambda: bridge,
        decider_factory=_DoneDecider,
        policy_factory=lambda: PermissionPolicy(),
    )
    try:
        state = await tm.create_and_start_task(
            objective="Open https://contexto.me/en/unlimited in a new tab and report the title."
        )
        assert await _wait_for_status(state, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert state.assigned_tab_id != "ext_ctx_idle"
        assert len([m for m, _ in ws.commands if m == "create_tab"]) == 1
    finally:
        await tm.shutdown()
