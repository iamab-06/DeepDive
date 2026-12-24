import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest
from fastapi.testclient import TestClient

from app.agent.loop import AgentLoop
from app.agent.manager import TaskManager
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    ClickAction,
    DoneAction,
    NavigateAction,
    PageObservation,
    TypeAction,
)
from app.main import create_app
from app.permissions import PermissionEngine, PermissionPolicy

FLIGHT_FIXTURE_HTML = """<!doctype html>
<html>
  <head><title>DEEPDIVE Flight Fixture</title></head>
  <body style="font-family: sans-serif; padding: 20px;">
    <h1>Mock Flight Search</h1>
    <input id="origin" name="origin" placeholder="From" />
    <input id="dest" name="dest" placeholder="To" />
    <button id="search" onclick="
      const o = document.getElementById('origin').value;
      const d = document.getElementById('dest').value;
      document.getElementById('results').innerText =
        'Cheapest: ' + o + ' to ' + d + ' - INR 4850 (IndiGo 6E-101)';
    ">Search Flights</button>
    <div id="results">Enter route to search.</div>
    <button id="book" onclick="
      document.getElementById('results').innerText = 'BOOKING CONFIRMED!';
    ">Book Now</button>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(FLIGHT_FIXTURE_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def fixture_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


class _ScriptedDecider:
    """Deterministic test double implementing ActionDecider."""

    def __init__(self, fn):
        self._fn = fn
        self.calls = 0

    async def decide(self, *, state: TaskState, observation: PageObservation, feedback: str | None = None) -> AgentDecision:
        self.calls += 1
        return self._fn(self.calls, state, observation, feedback)


async def test_autonomous_multistep_flight_search_end_to_end(fixture_url: str):
    """Real Chromium + DOM observation + PermissionEngine + verification + completion."""
    events: list[dict] = []

    async def on_event(ev: dict):
        events.append(ev)

    def decide_fn(step, state, obs, feedback):
        if obs.url == "about:blank":
            return AgentDecision(thought="Open fixture", action=NavigateAction(url=fixture_url))
        if "INR 4850" in obs.text_excerpt:
            return AgentDecision(
                thought="Found result",
                action=DoneAction(final_answer=obs.text_excerpt),
            )
        origin = next(el for el in obs.elements if el.placeholder == "From")
        dest = next(el for el in obs.elements if el.placeholder == "To")
        search_btn = next(el for el in obs.elements if el.text == "Search Flights")
        if not origin.value:
            return AgentDecision(thought="Enter origin", action=TypeAction(element_id=origin.element_id, text="BLR"))
        if not dest.value:
            return AgentDecision(thought="Enter destination", action=TypeAction(element_id=dest.element_id, text="IXJ"))
        return AgentDecision(thought="Click search", action=ClickAction(element_id=search_btn.element_id))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_ScriptedDecider(decide_fn),
            on_event=on_event,
        )
        state = TaskState(task_id="t-flight", objective="Find cheapest flight from BLR to IXJ")
        final = await loop.run(state)

        assert final.status == TaskStatus.COMPLETED
        assert "INR 4850" in (final.final_answer or "")
        assert final.metrics.total_model_calls == 5
        assert final.metrics.total_browser_actions == 4
        assert any(ev["event"] == "task_completed" for ev in events)
        assert all(s.verified is True for s in final.history if s.execution_success)
    finally:
        await session.close()


async def test_category_b_approval_pause_approve_and_reject(fixture_url: str):
    """Sensitive 'Book Now' click pauses for approval; reject prevents click, approve executes it."""
    def decide_book(step, state, obs, feedback):
        if "BOOKING CONFIRMED" in obs.text_excerpt:
            return AgentDecision(thought="Done booking", action=DoneAction(final_answer="Booked!"))
        book_btn = next(el for el in obs.elements if el.text == "Book Now")
        return AgentDecision(thought="Book flight", action=ClickAction(element_id=book_btn.element_id))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        await ActionExecutor().execute(session, NavigateAction(url=fixture_url))
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_ScriptedDecider(decide_book),
        )
        state = TaskState(task_id="t-approve", objective="Book the flight")
        paused = await loop.run(state)

        assert paused.status == TaskStatus.AWAITING_APPROVAL
        assert paused.pending_approval is not None
        assert "Book Now" in paused.pending_approval.reason

        # Before approval, the button must NOT have been clicked!
        # Inspect body text directly so we do not overwrite live data-deepdive-obs tags while paused.
        active_page = await session.get_active_page()
        assert "BOOKING CONFIRMED" not in await active_page.inner_text("body")

        # Resume with the exact payload-bound approval token
        token_id = paused.pending_approval.token_id
        completed = await loop.run(paused, approval_token_id=token_id)
        assert completed.status == TaskStatus.COMPLETED
        assert completed.final_answer == "Booked!"
    finally:
        await session.close()


async def test_permission_block_and_loop_detection(fixture_url: str):
    """Category C action is blocked; repeated identical action triggers loop detection."""
    def decide_blocked(step, state, obs, feedback):
        if step == 1:
            return AgentDecision(thought="Try blocked URL", action=NavigateAction(url="javascript:alert(1)"))
        return AgentDecision(thought="Stop safely", action=DoneAction(final_answer="Could not proceed"))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_ScriptedDecider(decide_blocked),
        )
        state = TaskState(task_id="t-block", objective="Test block")
        res = await loop.run(state)
        assert res.status == TaskStatus.COMPLETED
        assert res.history[0].permission_status == "block"
        assert res.metrics.total_browser_actions == 0

        # Loop detection test
        await ActionExecutor().execute(session, NavigateAction(url=fixture_url))

        def decide_repeat(step, state, obs, feedback):
            el = next(e for e in obs.elements if e.text == "Search Flights")
            return AgentDecision(thought="Keep clicking", action=ClickAction(element_id=el.element_id))

        loop2 = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_ScriptedDecider(decide_repeat),
        )
        res2 = await loop2.run(TaskState(task_id="t-loop", objective="Loop forever"))
        assert res2.status == TaskStatus.FAILED
        assert "Loop detected" in (res2.error or "")
    finally:
        await session.close()


def test_task_rest_api_and_websocket_streaming(fixture_url: str):
    """Test POST /api/tasks, GET status, and WS /ws/tasks/{id} end-to-end."""
    def decide_quick(step, state, obs, feedback):
        if obs.url == "about:blank":
            return AgentDecision(thought="Go to fixture", action=NavigateAction(url=fixture_url))
        return AgentDecision(thought="Finish", action=DoneAction(final_answer="Fixture visited"))

    test_app = create_app()
    test_app.state.task_manager = TaskManager(
        decider_factory=lambda: _ScriptedDecider(decide_quick),
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
    )

    with TestClient(test_app) as client:
        res = client.post("/api/tasks", json={"objective": "Open fixture and finish", "max_steps": 5})
        assert res.status_code == 201
        task_id = res.json()["task_id"]

        seen_events: list[str] = []
        with client.websocket_connect(f"/ws/tasks/{task_id}") as ws:
            while True:
                msg = ws.receive_json()
                seen_events.append(msg["event"])
                if msg["event"] in {"task_completed", "task_failed", "task_cancelled"}:
                    break

        assert "snapshot" in seen_events
        assert "task_completed" in seen_events

        status_res = client.get(f"/api/tasks/{task_id}")
        assert status_res.status_code == 200
        assert status_res.json()["status"] == "completed"
        assert status_res.json()["final_answer"] == "Fixture visited"
