import asyncio
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agent.loop import AgentLoop
from app.agent.manager import TaskManager
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ExtensionBridge, ExtensionBrowserAdapter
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
