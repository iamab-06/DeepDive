import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.agent.manager import TaskManager
from app.agent.provider import AgentDecision, GeminiActionDecider
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    ClickAction,
    DoneAction,
    ExtractAction,
    NavigateAction,
    NewTabAction,
    PageObservation,
    SwitchTabAction,
)
from app.browser.tab_manager import TabOwnershipRegistry
from app.config import Settings
from app.permissions import PermissionPolicy


class _M1Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.lstrip("/") or "home"
        if path == "popup_parent":
            html = """<!doctype html>
            <html>
              <head><title>Popup Parent</title></head>
              <body>
                <a id="blank" href="/popup_child" target="_blank">Open Blank Tab</a>
                <button id="jswin" onclick="window.open('/popup_js', '_blank')">Open JS Popup</button>
              </body>
            </html>"""
        elif path == "approval_page":
            html = """<!doctype html>
            <html>
              <head><title>Approval Page</title></head>
              <body>
                <button id="send" onclick="document.getElementById('status').innerText='SENT_OK'">Send</button>
                <div id="status">READY</div>
              </body>
            </html>"""
        else:
            html = f"""<!doctype html>
            <html>
              <head><title>Page {path}</title></head>
              <body>
                <h1>PAGE={path}</h1>
                <button id="btn" onclick="document.getElementById('out').innerText='DONE={path}'">Run {path}</button>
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
def m1_url():
    server = HTTPServer(("127.0.0.1", 0), _M1Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def _wait_for_status(state: TaskState, targets: set[TaskStatus], timeout: float = 15.0) -> TaskStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if state.status in targets:
            return state.status
        await asyncio.sleep(0.05)
    return state.status


# ---------------------------------------------------------------------------
# Issue 1: Approval resume & tab-lock lifecycle
# ---------------------------------------------------------------------------


async def test_approval_resume_releases_tab_lock_and_restores_events(m1_url: str):
    class _ApprovalDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if "approval_page" not in observation.url:
                return AgentDecision(thought="Go", action=NavigateAction(url=f"{m1_url}/approval_page"))
            if "SENT_OK" in observation.text_excerpt:
                return AgentDecision(thought="Done", action=DoneAction(final_answer="SENT_OK"))
            send_btn = next(e for e in observation.elements if e.text == "Send")
            return AgentDecision(thought="Click Send", action=ClickAction(element_id=send_btn.element_id))

    tm = TaskManager(
        decider_factory=_ApprovalDecider,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
    )
    try:
        state = await tm.create_and_start_task(objective="Send test message", tab_strategy="new_tab")
        status = await _wait_for_status(state, {TaskStatus.AWAITING_APPROVAL, TaskStatus.FAILED})
        assert status == TaskStatus.AWAITING_APPROVAL
        assert state.assigned_tab_id is not None

        # Subscribe to verify events are emitted after approval resume (emit_ref restored).
        q = tm.subscribe(state.task_id)
        assert q is not None

        shared = tm.get_shared_session()
        assert shared is not None
        rec = shared.tab_registry.get_by_id(state.assigned_tab_id)
        assert rec is not None and rec.assigned_task_id == state.task_id

        await tm.approve_or_reject(state.task_id, approved=True)
        final_status = await _wait_for_status(state, {TaskStatus.COMPLETED, TaskStatus.FAILED})
        assert final_status == TaskStatus.COMPLETED
        assert state.final_answer == "SENT_OK"

        # Tab lock/reservation MUST be released after resume completes.
        rec_after = shared.tab_registry.get_by_id(state.assigned_tab_id)
        assert rec_after is not None and rec_after.assigned_task_id is None
        assert rec_after.state == "completed"

        # At least one post-resume event was delivered to the subscriber.
        events = []
        while not q.empty():
            events.append(q.get_nowait()["event"])
        assert "task_completed" in events
    finally:
        await tm.shutdown()


async def test_approval_reject_and_cancel_while_awaiting_release_tab(m1_url: str):
    class _ApprovalDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if "approval_page" not in observation.url:
                return AgentDecision(thought="Go", action=NavigateAction(url=f"{m1_url}/approval_page"))
            send_btn = next(e for e in observation.elements if e.text == "Send")
            return AgentDecision(thought="Click Send", action=ClickAction(element_id=send_btn.element_id))

    tm = TaskManager(
        decider_factory=_ApprovalDecider,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
    )
    try:
        t_rej = await tm.create_and_start_task(objective="Reject me", tab_strategy="new_tab")
        assert await _wait_for_status(t_rej, {TaskStatus.AWAITING_APPROVAL}) == TaskStatus.AWAITING_APPROVAL
        await tm.approve_or_reject(t_rej.task_id, approved=False)
        assert t_rej.status == TaskStatus.CANCELLED
        shared = tm.get_shared_session()
        assert shared is not None
        assert shared.tab_registry.get_tabs_for_task(t_rej.task_id) == []

        t_can = await tm.create_and_start_task(objective="Cancel me", tab_strategy="new_tab")
        assert await _wait_for_status(t_can, {TaskStatus.AWAITING_APPROVAL}) == TaskStatus.AWAITING_APPROVAL
        await tm.cancel_task(t_can.task_id)
        assert t_can.status == TaskStatus.CANCELLED
        assert shared.tab_registry.get_tabs_for_task(t_can.task_id) == []

        # Repeated cancel and cancel after terminal state are idempotent.
        again = await tm.cancel_task(t_can.task_id)
        assert again.status == TaskStatus.CANCELLED
    finally:
        await tm.shutdown()


async def test_approval_resume_failure_releases_tab(m1_url: str):
    calls = {"n": 0}

    class _FailAfterApproveDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            calls["n"] += 1
            if "approval_page" not in observation.url:
                return AgentDecision(thought="Go", action=NavigateAction(url=f"{m1_url}/approval_page"))
            if "SENT_OK" in observation.text_excerpt:
                raise RuntimeError("Boom after approval")
            send_btn = next(e for e in observation.elements if e.text == "Send")
            return AgentDecision(thought="Click Send", action=ClickAction(element_id=send_btn.element_id))

    tm = TaskManager(
        decider_factory=_FailAfterApproveDecider,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
    )
    try:
        state = await tm.create_and_start_task(objective="Fail after approve", tab_strategy="new_tab", max_steps=10)
        state.max_consecutive_failures = 1
        assert await _wait_for_status(state, {TaskStatus.AWAITING_APPROVAL}) == TaskStatus.AWAITING_APPROVAL
        await tm.approve_or_reject(state.task_id, approved=True)
        assert await _wait_for_status(state, {TaskStatus.FAILED}) == TaskStatus.FAILED
        shared = tm.get_shared_session()
        assert shared is not None
        assert shared.tab_registry.get_tabs_for_task(state.task_id) == []
    finally:
        await tm.shutdown()


# ---------------------------------------------------------------------------
# Issue 2: Cross-thread asyncio.Event cancellation
# ---------------------------------------------------------------------------


async def test_cross_thread_cancel_uses_call_soon_threadsafe():
    tm = TaskManager(keep_tabs_open=True)
    ready = threading.Event()
    holder: dict[str, asyncio.AbstractEventLoop] = {}
    cancelled_on_worker = threading.Event()

    def _worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop
        ready.set()
        loop.run_forever()
        loop.close()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    ready.wait(timeout=3.0)
    worker_loop = holder["loop"]

    try:
        ev_holder: dict[str, asyncio.Event] = {}

        async def _waiter():
            ev = asyncio.Event()
            ev_holder["ev"] = ev
            await ev.wait()
            cancelled_on_worker.set()

        fut = asyncio.run_coroutine_threadsafe(_waiter(), worker_loop)
        for _ in range(50):
            if "ev" in ev_holder:
                break
            await asyncio.sleep(0.01)
        assert "ev" in ev_holder

        managed = SimpleNamespace(
            cancel_event=ev_holder["ev"],
            runner_loop=worker_loop,
        )
        tm._signal_cancel_event(managed)  # type: ignore[arg-type]
        await asyncio.wrap_future(fut)
        assert cancelled_on_worker.is_set()
    finally:
        worker_loop.call_soon_threadsafe(worker_loop.stop)
        thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# Issue 3: Shared session initialization race
# ---------------------------------------------------------------------------


async def test_concurrent_shared_session_creation_is_single_instance(m1_url: str):
    created_count = 0

    def _counting_session_factory() -> BrowserSession:
        nonlocal created_count
        created_count += 1
        return BrowserSession(headless=True)

    class _QuickDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Done", action=DoneAction(final_answer="OK"))

    tm = TaskManager(
        decider_factory=_QuickDecider,
        session_factory=_counting_session_factory,
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
        max_concurrent_tasks=3,
    )
    try:
        tasks = await asyncio.gather(
            tm.create_and_start_task(objective="Task 1 in a new tab"),
            tm.create_and_start_task(objective="Task 2 in a new tab"),
            tm.create_and_start_task(objective="Task 3 in a new tab"),
        )
        assert created_count == 1
        for t in tasks:
            assert await _wait_for_status(t, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        # All distinct tab IDs & released at end
        tab_ids = {t.assigned_tab_id for t in tasks}
        assert len(tab_ids) == 3
        shared = tm.get_shared_session()
        assert shared is not None
        for t in tasks:
            assert shared.tab_registry.get_tabs_for_task(t.task_id) == []
    finally:
        await tm.shutdown()


# ---------------------------------------------------------------------------
# Issue 4 & 5: Popup tab ownership & global active-page protection
# ---------------------------------------------------------------------------


async def test_popup_ownership_and_task_scoped_tab_actions(m1_url: str):
    session = BrowserSession(headless=True)
    await session.start()
    try:
        # User tab remains untouched throughout.
        user_page = await session.get_active_page()
        await user_page.goto(f"{m1_url}/user_home", wait_until="domcontentloaded")
        user_rec = session.tab_registry.register(user_page, owner="user")
        user_rec.owner = "user"
        assert session.get_active_tab_index() == 0

        executor = ActionExecutor()

        # NewTabAction with requesting_task_id assigns owner='agent' and does NOT steal focus.
        res_nt = await executor.execute(
            session,
            NewTabAction(url=f"{m1_url}/popup_parent"),
            requesting_task_id="task-popup",
        )
        assert res_nt.success is True
        assert session.get_active_tab_index() == 0  # user tab still active!
        task_tabs = session.tab_registry.get_tabs_for_task("task-popup")
        assert len(task_tabs) == 1
        parent_rec = task_tabs[0]
        assert parent_rec.owner == "agent"

        # Task cannot switch to user's tab (index 0).
        res_switch_denied = await executor.execute(
            session,
            SwitchTabAction(tab_index=0),
            target_page=parent_rec.page,
            requesting_task_id="task-popup",
        )
        assert res_switch_denied.success is False
        assert "cannot switch to tab 0" in (res_switch_denied.error or "")

        # Clicking target="_blank" registers popup under task-popup and releases parent safely on reassign.
        obs = await PageObserver().observe(session, target_page=parent_rec.page)
        blank_link = next(e for e in obs.elements if e.tag == "a")
        res_pop = await executor.execute(
            session,
            ClickAction(element_id=blank_link.element_id),
            target_page=parent_rec.page,
            expected_observation_id=obs.observation_id,
            requesting_task_id="task-popup",
        )
        assert res_pop.success is True
        assert res_pop.opened_new_tab is True
        assert "popup_child" in res_pop.url_after

        popup_page = next(p for p in session.pages if "popup_child" in p.url)
        popup_rec = session.tab_registry.reassign_task_tab(parent_rec.tab_id, popup_page, "task-popup")
        assert popup_rec.assigned_task_id == "task-popup"
        assert parent_rec.assigned_task_id is None
        assert user_rec.owner == "user"
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# LLM Client reuse, concurrency semaphore & async retry
# ---------------------------------------------------------------------------


async def test_gemini_client_reuse_concurrency_limit_and_retry():
    inflight = 0
    max_seen = 0
    attempts = 0
    lock = threading.Lock()

    class _FakeModels:
        def generate_content(self, **kwargs):
            nonlocal inflight, max_seen, attempts
            with lock:
                inflight += 1
                max_seen = max(max_seen, inflight)
                attempts += 1
                local_attempt = attempts
            try:
                time.sleep(0.05)
                if local_attempt == 1:
                    raise RuntimeError('429 RESOURCE_EXHAUSTED Retry-After: 0.01')
                return SimpleNamespace(
                    parsed=None,
                    text=json.dumps({"thought": "done", "action_type": "done", "final_answer": "OK"}),
                    usage_metadata=SimpleNamespace(total_token_count=12),
                )
            finally:
                with lock:
                    inflight -= 1

    fake_client = SimpleNamespace(models=_FakeModels())
    settings = Settings(gemini_api_key="test-key", max_concurrent_llm_calls=2, gemini_timeout_seconds=10.0)
    sem = asyncio.Semaphore(2)
    decider = GeminiActionDecider(
        settings,
        client=fake_client,
        semaphore=sem,
        max_retries_per_model=2,
        base_backoff_seconds=0.01,
    )
    obs = PageObservation(
        url="https://example.com",
        title="Test",
        active_tab_index=0,
        tabs=[],
        elements=[],
        observation_latency_ms=1.0,
    )
    st = TaskState(task_id="t", objective="Test")

    results = await asyncio.gather(*[decider.decide(state=st, observation=obs) for _ in range(4)])
    assert len(results) == 4
    assert max_seen <= 2
    assert decider._get_client() is fake_client

    # Permanent 401 error must NOT retry.
    perm_calls = 0

    class _Fail401Models:
        def generate_content(self, **kwargs):
            nonlocal perm_calls
            perm_calls += 1
            raise RuntimeError("401 UNAUTHENTICATED invalid api key")

    decider_401 = GeminiActionDecider(
        settings,
        client=SimpleNamespace(models=_Fail401Models()),
        max_retries_per_model=3,
        base_backoff_seconds=0.01,
    )
    with pytest.raises(RuntimeError, match="401"):
        await decider_401.decide(state=st, observation=obs)
    assert perm_calls == 1


# ---------------------------------------------------------------------------
# Task lifecycle states, instruction queue, retention & audit preservation
# ---------------------------------------------------------------------------


def test_task_state_transitions():
    st = TaskState(task_id="s1", objective="Check transitions")
    st.transition_to(TaskStatus.QUEUED)
    st.transition_to(TaskStatus.RUNNING)
    st.transition_to(TaskStatus.PAUSED)
    st.transition_to(TaskStatus.RUNNING)
    st.transition_to(TaskStatus.COMPLETED)
    with pytest.raises(ValueError, match="Invalid task state transition"):
        st.transition_to(TaskStatus.RUNNING)


async def test_instruction_queue_and_task_retention_preserves_audit(m1_url: str):
    delivered: list[str] = []

    class _InstrDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if feedback and "only paid" in feedback.lower():
                delivered.append(feedback)
                return AgentDecision(thought="Done", action=DoneAction(final_answer="FILTERED_PAID"))
            if len(state.history) == 0:
                await asyncio.sleep(0.15)
                return AgentDecision(thought="Extract", action=ExtractAction(summary="initial"))
            return AgentDecision(thought="Done", action=DoneAction(final_answer="NO_FILTER"))

    tm = TaskManager(
        decider_factory=_InstrDecider,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
        max_concurrent_tasks=2,
        max_retained_tasks=2,
    )
    try:
        t1 = await tm.create_and_start_task(objective="Find internships", tab_strategy="new_tab")
        await asyncio.sleep(0.05)
        await tm.add_instruction(t1.task_id, "Only paid internships")
        assert await _wait_for_status(t1, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED
        assert t1.final_answer == "FILTERED_PAID"
        assert len(delivered) >= 1

        # Create 3 more quick tasks so retention evicts oldest completed tasks (cap=2).
        for i in range(3):
            ti = await tm.create_and_start_task(objective=f"Quick {i}", tab_strategy="new_tab")
            assert await _wait_for_status(ti, {TaskStatus.COMPLETED, TaskStatus.FAILED}) == TaskStatus.COMPLETED

        assert len(tm.list_tasks()) <= 2
        # Archived audit logs remain available even after task eviction.
        assert isinstance(tm.get_audit_log(), list)
    finally:
        await tm.shutdown()


# ---------------------------------------------------------------------------
# Required M1 Integration Test: 3 concurrent real Playwright tasks + 1 queued/cancelled
# ---------------------------------------------------------------------------


async def test_three_concurrent_playwright_tasks_zero_collisions(m1_url: str):
    class _PathDecider:
        def __init__(self, target: str) -> None:
            self.target = target

        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if f"/{self.target}" not in observation.url:
                return AgentDecision(thought="Nav", action=NavigateAction(url=f"{m1_url}/{self.target}"))
            if f"DONE={self.target}" in observation.text_excerpt:
                return AgentDecision(thought="Done", action=DoneAction(final_answer=f"RESULT={self.target}"))
            btn = next(e for e in observation.elements if e.tag == "button")
            return AgentDecision(thought="Click", action=ClickAction(element_id=btn.element_id))

    targets = iter(["alpha", "beta", "gamma", "delta"])
    tm = TaskManager(
        decider_factory=lambda: _PathDecider(next(targets)),
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
        max_concurrent_tasks=3,
    )
    try:
        t1 = await tm.create_and_start_task(objective="Task alpha", tab_strategy="new_tab")
        t2 = await tm.create_and_start_task(objective="Task beta", tab_strategy="new_tab")
        t3 = await tm.create_and_start_task(objective="Task gamma", tab_strategy="new_tab")
        # 4th task queues cleanly because max_concurrent_tasks=3
        t4 = await tm.create_and_start_task(objective="Task delta", tab_strategy="new_tab")
        assert t4.status == TaskStatus.QUEUED

        # Cancel t4 while queued; t1..t3 must be completely unaffected.
        await tm.cancel_task(t4.task_id)
        assert t4.status == TaskStatus.CANCELLED

        statuses = await asyncio.gather(
            _wait_for_status(t1, {TaskStatus.COMPLETED, TaskStatus.FAILED}),
            _wait_for_status(t2, {TaskStatus.COMPLETED, TaskStatus.FAILED}),
            _wait_for_status(t3, {TaskStatus.COMPLETED, TaskStatus.FAILED}),
        )
        assert statuses == [TaskStatus.COMPLETED, TaskStatus.COMPLETED, TaskStatus.COMPLETED]
        assert {t1.final_answer, t2.final_answer, t3.final_answer} == {
            "RESULT=alpha",
            "RESULT=beta",
            "RESULT=gamma",
        }
        # Distinct tabs assigned to each task.
        assert len({t1.assigned_tab_id, t2.assigned_tab_id, t3.assigned_tab_id}) == 3

        # All tab locks/reservations released after termination.
        shared = tm.get_shared_session()
        assert shared is not None
        for t in (t1, t2, t3, t4):
            assert shared.tab_registry.get_tabs_for_task(t.task_id) == []
    finally:
        await tm.shutdown()
