import asyncio

import pytest

from app.agent.loop import AgentLoop
from app.agent.manager import TaskManager
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ExtensionBridge
from app.browser.actions import (
    ActionExecutionResult,
    BoundingBox,
    ClickAction,
    NavigateAction,
    ObservedElement,
    PageObservation,
)
from app.permissions import PermissionEngine, PermissionPolicy


def _obs(url: str = "https://example.com", obs_id: str = "obs_1") -> PageObservation:
    return PageObservation(
        observation_id=obs_id,
        url=url,
        title="Test",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e1",
                tag="button",
                text="Next",
                bbox=BoundingBox(x=10, y=10, width=80, height=30),
            )
        ],
        element_count=1,
        observation_latency_ms=1.0,
    )


class _DisconnectAdapter:
    def __init__(self, fail_on: str) -> None:
        self.fail_on = fail_on
        self.connected = True
        self.obs_calls = 0
        self.act_calls = 0

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def mode(self) -> str:
        return "extension"

    async def observe(self, tab_id: str, **kwargs) -> PageObservation:
        self.obs_calls += 1
        if self.fail_on == "observe":
            self.connected = False
            raise ConnectionError("Browser extension disconnected.")
        if self.fail_on == "verify" and self.obs_calls >= 2:
            self.connected = False
            raise ConnectionError("Browser extension disconnected.")
        return _obs(obs_id=f"obs_{self.obs_calls}")

    async def execute_action(self, tab_id: str, action, **kwargs) -> ActionExecutionResult:
        self.act_calls += 1
        if self.fail_on == "execute":
            self.connected = False
            raise ConnectionError("Browser extension disconnected.")
        return ActionExecutionResult(
            action=action.action,
            success=True,
            latency_ms=2.0,
            url_before="https://example.com",
            url_after="https://example.com/after",
            detail="OK",
        )


class _ClickOnceDecider:
    async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
        return AgentDecision(thought="Click Next", action=ClickAction(element_id="e1"))


async def test_disconnect_during_observation_marks_interrupted():
    events: list[str] = []

    async def _on_event(ev):
        events.append(ev["event"])

    adapter = _DisconnectAdapter(fail_on="observe")
    loop = AgentLoop(
        adapter=adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_ClickOnceDecider(),
        on_event=_on_event,
    )
    state = TaskState(task_id="disc-obs", objective="Click next", assigned_tab_id="ext_tab_1")
    out = await loop.run(state)

    assert out.status == TaskStatus.INTERRUPTED
    assert "task_interrupted" in events
    assert adapter.obs_calls == 1
    assert adapter.act_calls == 0


async def test_disconnect_during_action_marks_interrupted_without_retry():
    events: list[str] = []

    async def _on_event(ev):
        events.append(ev["event"])

    adapter = _DisconnectAdapter(fail_on="execute")
    loop = AgentLoop(
        adapter=adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_ClickOnceDecider(),
        on_event=_on_event,
    )
    state = TaskState(task_id="disc-act", objective="Click next", assigned_tab_id="ext_tab_1")
    out = await loop.run(state)

    assert out.status == TaskStatus.INTERRUPTED
    assert "task_interrupted" in events
    # Action outcome is uncertain -> NEVER retried automatically
    assert adapter.act_calls == 1
    assert len(out.history) == 1
    assert out.history[0].execution_success is None
    assert "uncertain" in (out.history[0].error or "").lower()


async def test_disconnect_during_post_action_verification_marks_interrupted():
    events: list[str] = []

    async def _on_event(ev):
        events.append(ev["event"])

    adapter = _DisconnectAdapter(fail_on="verify")
    loop = AgentLoop(
        adapter=adapter,  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_ClickOnceDecider(),
        on_event=_on_event,
    )
    state = TaskState(task_id="disc-ver", objective="Click next", assigned_tab_id="ext_tab_1")
    out = await loop.run(state)

    assert out.status == TaskStatus.INTERRUPTED
    assert "task_interrupted" in events
    assert adapter.act_calls == 1
    assert len(out.history) == 1
    # Preserves fact that action executed even though verification was interrupted
    assert out.history[0].execution_success is True
    assert out.history[0].verified is False


async def test_extension_popup_rebinds_only_matching_task():
    bridge = ExtensionBridge(pairing_token="p" * 32)
    tm = TaskManager(browser_mode="extension", extension_bridge_getter=lambda: bridge)
    tm._ensure_bridge_popup_listener(bridge)

    from app.agent.manager import _ManagedTask

    t1 = TaskState(task_id="task_1", objective="Open popup", status=TaskStatus.RUNNING, assigned_tab_id="ext_tab_10")
    t2 = TaskState(task_id="task_2", objective="Other task", status=TaskStatus.RUNNING, assigned_tab_id="ext_tab_20")
    t_done = TaskState(task_id="task_done", objective="Finished", status=TaskStatus.COMPLETED, assigned_tab_id="ext_tab_30")

    tm._tasks["task_1"] = _ManagedTask(state=t1, loop=None)  # type: ignore[arg-type]
    tm._tasks["task_2"] = _ManagedTask(state=t2, loop=None)  # type: ignore[arg-type]
    tm._tasks["task_done"] = _ManagedTask(state=t_done, loop=None)  # type: ignore[arg-type]

    # Valid popup from task_1's tab rebinds task_1 without touching task_2.
    await bridge.handle_message({
        "type": "popup_created",
        "task_id": "task_1",
        "opener_tab_id": "ext_tab_10",
        "tab_id": "ext_tab_11",
        "url": "https://example.com/popup",
    })
    assert t1.assigned_tab_id == "ext_tab_11"
    assert t1.current_url == "https://example.com/popup"
    assert t2.assigned_tab_id == "ext_tab_20"

    # Mismatched opener_tab_id must NOT hijack task_2.
    await bridge.handle_message({
        "type": "popup_created",
        "task_id": "task_2",
        "opener_tab_id": "ext_tab_999",
        "tab_id": "ext_tab_888",
        "url": "https://evil.example",
    })
    assert t2.assigned_tab_id == "ext_tab_20"

    # Terminal task must ignore popup events.
    await bridge.handle_message({
        "type": "popup_created",
        "task_id": "task_done",
        "opener_tab_id": "ext_tab_30",
        "tab_id": "ext_tab_31",
        "url": "https://example.com/late",
    })
    assert t_done.assigned_tab_id == "ext_tab_30"


async def test_extension_new_tab_rebinds_before_verify_prevents_duplicate_tabs():
    """Reproduces the live Wikipedia duplicate-tab bug and verifies exact single new_tab."""
    from app.browser import ExtensionBrowserAdapter
    from app.browser.actions import DoneAction, NewTabAction

    bridge = ExtensionBridge(pairing_token="w" * 32)
    created_tabs: list[str] = []
    observed_tabs: list[str] = []

    class _WikiExtensionWS:
        def __init__(self) -> None:
            self.tabs: dict[str, str] = {"ext_tab_portal": "https://www.wikipedia.org/"}
            self.next_id = 1

        async def send_json(self, payload):
            if payload.get("type") != "command":
                return
            method = payload["method"]
            params = payload["params"]
            req_id = payload["request_id"]
            if method == "create_tab":
                tid = f"ext_tab_new_{self.next_id}"
                self.next_id += 1
                url = params.get("url") or "about:blank"
                self.tabs[tid] = url
                created_tabs.append(tid)
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "tab": {
                            "tab_id": tid,
                            "index": len(self.tabs) - 1,
                            "url": url,
                            "title": "Wikipedia, the free encyclopedia",
                            "owner": "agent",
                            "active": False,
                            "state": "active",
                            "assigned_task_id": params.get("task_id"),
                        }
                    },
                })
            elif method == "observe":
                tid = params["tab_id"]
                observed_tabs.append(tid)
                url = self.tabs[tid]
                title = "Wikipedia, the free encyclopedia" if "en.wikipedia.org" in url else "Wikipedia"
                await bridge.handle_message({
                    "type": "response",
                    "request_id": req_id,
                    "ok": True,
                    "result": {
                        "observation": {
                            "observation_id": f"obs_{len(observed_tabs)}",
                            "url": url,
                            "title": title,
                            "active_tab_index": 0,
                            "tabs": [],
                            "elements": [],
                            "element_count": 0,
                            "text_excerpt": title,
                            "observation_latency_ms": 1.0,
                        }
                    },
                })

        async def close(self, code=1000, reason=""):
            return None

    await bridge.attach(_WikiExtensionWS())  # type: ignore[arg-type]
    adapter = ExtensionBrowserAdapter(bridge)

    class _WikiDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if "en.wikipedia.org" in observation.url:
                return AgentDecision(thought="Done", action=DoneAction(final_answer=observation.title))
            return AgentDecision(
                thought="Open English Wikipedia in a new tab",
                action=NewTabAction(url="https://en.wikipedia.org/wiki/Main_Page"),
            )

    loop = AgentLoop(
        adapter=adapter,
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_WikiDecider(),
    )
    state = TaskState(task_id="wiki_1", objective="Open English Wikipedia in a new tab", assigned_tab_id="ext_tab_portal")
    out = await loop.run(state)

    assert out.status == TaskStatus.COMPLETED
    assert out.final_answer == "Wikipedia, the free encyclopedia"
    assert len(created_tabs) == 1
    assert out.assigned_tab_id == "ext_tab_new_1"
    # Post-action verification MUST observe the newly created tab, NOT the old portal tab.
    assert observed_tabs == ["ext_tab_portal", "ext_tab_new_1"]
    assert out.history[0].verified is True


async def test_stall_warning_guides_alternative_interaction_and_preserves_3_repeat_limit():
    obs_screenshots: list[bool] = []
    feedbacks: list[str | None] = []

    class _NoOpClickAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            obs_screenshots.append(include_screenshot)
            return PageObservation(
                observation_id=f"obs_{len(obs_screenshots)}",
                url="https://example.test/chat",
                title="Chat",
                active_tab_index=0,
                tabs=[],
                elements=[
                    {
                        "element_id": "e1",
                        "tag": "div",
                        "role": "gridcell",
                        "text": "Alice",
                        "bbox": {"x": 20, "y": 40, "width": 200, "height": 50},
                    }
                ],
                element_count=1,
                text_excerpt="Alice",
                observation_latency_ms=1.0,
            )

        async def execute_action(
            self,
            tab_id: str,
            action,
            *,
            current_observation=None,
            expected_observation_id=None,
            cancel_event=None,
            task_id=None,
        ):
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=1.0,
                url_before="https://example.test/chat",
                url_after="https://example.test/chat",
                detail="Clicked e1",
            )

    class _RepeatDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            feedbacks.append(feedback)
            return AgentDecision(thought="Try clicking Alice", action=ClickAction(element_id="e1"))

    loop = AgentLoop(
        adapter=_NoOpClickAdapter(),  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_RepeatDecider(),
    )
    state = TaskState(task_id="stall_1", objective="Open Alice chat", assigned_tab_id="t1")
    out = await loop.run(state)

    # 3-repeat threshold remains intact.
    assert out.status == TaskStatus.FAILED
    assert out.error == "Loop detected: agent repeated the same action 3 times without progress."
    assert len(feedbacks) == 3
    assert feedbacks[0] is None
    assert feedbacks[1] is None
    stall_msg = feedbacks[2] or ""
    assert "STALL WARNING" in stall_msg
    assert "click_at" in stall_msg
    assert "press_key('Enter')" in stall_msg
    assert "request_screenshot_next=true" in stall_msg
    # Stall warning requests a fresh screenshot observation on the next turn.
    assert obs_screenshots[-1] is True


async def test_stale_element_error_forces_fresh_screenshot_observation():
    obs_screenshots: list[bool] = []
    feedbacks: list[str | None] = []
    calls = {"n": 0}

    class _StalePickerAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            obs_screenshots.append(include_screenshot)
            return PageObservation(
                observation_id=f"obs_{len(obs_screenshots)}",
                url="https://web.whatsapp.com/",
                title="WhatsApp",
                active_tab_index=0,
                tabs=[],
                elements=[
                    {
                        "element_id": "e12",
                        "tag": "button",
                        "text": "Funny GIF",
                        "bbox": {"x": 20, "y": 40, "width": 100, "height": 80},
                    }
                ],
                element_count=1,
                text_excerpt="GIF picker",
                observation_latency_ms=1.0,
            )

        async def execute_action(self, tab_id: str, action, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return ActionExecutionResult(
                    action=action.action,
                    success=False,
                    latency_ms=1.0,
                    url_before="https://web.whatsapp.com/",
                    url_after="https://web.whatsapp.com/",
                    error="Stale element_id 'e12' (not found in DOM). Re-observe the page.",
                )
            raise AssertionError("Should not execute another browser action after completing.")

    class _RecoverDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            feedbacks.append(feedback)
            if len(feedbacks) == 2:
                return AgentDecision(
                    thought="Re-observed fresh GIF picker.",
                    action=ClickAction(element_id="e12"),
                )
            return AgentDecision(thought="Click GIF", action=ClickAction(element_id="e12"))

    loop = AgentLoop(
        adapter=_StalePickerAdapter(),  # type: ignore[arg-type]
        permissions=PermissionEngine(policy=PermissionPolicy()),
        decider=_RecoverDecider(),
    )
    state = TaskState(task_id="stale_gif_1", objective="Pick a funny GIF", assigned_tab_id="t1")
    with pytest.raises(AssertionError, match="Should not execute"):
        await loop.run(state)

    assert obs_screenshots[0] is False
    assert obs_screenshots[1] is True
    assert feedbacks[1] is not None and "STALE ELEMENT:" in feedbacks[1]
    assert "re-rendered or closed" in feedbacks[1]

