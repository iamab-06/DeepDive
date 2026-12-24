import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest

from app.agent.loop import AgentLoop, _semantic_action_key, _verify_transition
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    BoundingBox,
    ClickAction,
    DoneAction,
    NavigateAction,
    ObservedElement,
    PageObservation,
    TabInfo,
)
from app.permissions import PermissionEngine, PermissionPolicy

CALENDAR_HTML = """<!doctype html>
<html>
  <head><title>Multi-Month Calendar Fixture</title></head>
  <body style="font-family: sans-serif; padding: 20px;">
    <input id="dep" name="departure" placeholder="Departure" readonly value="" />
    <section role="grid" aria-label="December 2026" style="display:inline-block; margin-right:20px;">
      <h3>December 2026</h3>
      <button role="gridcell" data-iso="2026-12-07" aria-selected="false" onclick="selectDate(this)">7</button>
    </section>
    <section role="grid" aria-label="January 2027" style="display:inline-block; margin-right:20px;">
      <h3>January 2027</h3>
      <button role="gridcell" data-iso="2027-01-07" aria-selected="false" onclick="selectDate(this)">7</button>
    </section>
    <section role="grid" aria-label="February 2027" style="display:inline-block;">
      <h3>February 2027</h3>
      <button role="gridcell" data-iso="2027-02-07" aria-selected="false" onclick="selectDate(this)">7</button>
      <button id="noop" onclick="return false;">No-op</button>
    </section>
    <script>
      function selectDate(el) {
        document.querySelectorAll('[role="gridcell"]').forEach(c => c.setAttribute('aria-selected', 'false'));
        el.setAttribute('aria-selected', 'true');
        document.getElementById('dep').value = el.getAttribute('data-iso');
      }
    </script>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(CALENDAR_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def calendar_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_multi_month_calendar_distinguishes_jan7_2027(calendar_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()

    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=calendar_url))
        obs = await observer.observe(session, include_screenshot=True, annotate_screenshot=True)

        day_7s = [e for e in obs.elements if e.text == "7"]
        assert len(day_7s) == 3

        dates = {(e.data_date, e.context_label) for e in day_7s}
        assert ("2026-12-07", "December 2026") in dates
        assert ("2027-01-07", "January 2027") in dates
        assert ("2027-02-07", "February 2027") in dates

        prompt_text = obs.to_compact_prompt_text()
        assert 'date="2027-01-07"' in prompt_text
        assert 'in="January 2027"' in prompt_text

        # Clicking the no-op button must NOT falsely report a form update
        noop = next(e for e in obs.elements if e.text == "No-op")
        assert (await executor.execute(session, ClickAction(element_id=noop.element_id), expected_observation_id=obs.observation_id)).success
        obs_noop = await observer.observe(session)
        ok_noop, _ = _verify_transition(ClickAction(element_id=noop.element_id), obs, obs_noop)
        assert ok_noop is False

        # Clicking January 7, 2027 updates aria-selected AND input value
        jan7 = next(e for e in obs_noop.elements if e.data_date == "2027-01-07")
        assert (await executor.execute(session, ClickAction(element_id=jan7.element_id), expected_observation_id=obs_noop.observation_id)).success
        obs_after = await observer.observe(session)
        ok_sel, note = _verify_transition(ClickAction(element_id=jan7.element_id), obs_noop, obs_after)
        assert ok_sel is True
        assert "2027-01-07" in note
        selected = next(e for e in obs_after.elements if e.data_date == "2027-01-07")
        assert selected.aria_selected is True
    finally:
        await session.close()


def test_verify_transition_ignores_temporary_id_renumbering():
    """Shifting temporary data-deepdive-id must NOT trigger fake 'Form field updated'."""
    def _obs(elements):
        return PageObservation(
            observation_id="obs_test",
            url="https://example.com",
            title="Test",
            active_tab_index=0,
            tabs=[TabInfo(index=0, url="https://example.com", title="Test", active=True)],
            elements=elements,
            text_excerpt="Same text",
            observation_latency_ms=1.0,
            element_count=len(elements),
        )

    before = _obs([
        ObservedElement(element_id="e1", tag="input", name="origin", value="BLR", bbox=BoundingBox(x=0, y=0, width=100, height=30)),
        ObservedElement(element_id="e2", tag="button", text="Go", bbox=BoundingBox(x=0, y=40, width=60, height=30)),
    ])
    after = _obs([
        # Exact same input shifted from e1 -> e5; value did NOT change!
        ObservedElement(element_id="e5", tag="input", name="origin", value="BLR", bbox=BoundingBox(x=0, y=0, width=100, height=30)),
        ObservedElement(element_id="e6", tag="button", text="Go", bbox=BoundingBox(x=0, y=40, width=60, height=30)),
    ])
    ok, _ = _verify_transition(ClickAction(element_id="e2"), before, after)
    assert ok is False


def test_semantic_action_key_matches_across_renumbered_ids():
    def _obs(eid: str):
        return PageObservation(
            observation_id="obs_x",
            url="https://example.com/cal",
            title="Cal",
            active_tab_index=0,
            tabs=[TabInfo(index=0, url="https://example.com/cal", title="Cal", active=True)],
            elements=[
                ObservedElement(
                    element_id=eid,
                    tag="button",
                    role="gridcell",
                    text="7",
                    data_date="2027-01-07",
                    context_label="January 2027",
                    bbox=BoundingBox(x=10, y=10, width=32, height=32),
                )
            ],
            observation_latency_ms=1.0,
            element_count=1,
        )

    k1 = _semantic_action_key(ClickAction(element_id="e42"), _obs("e42"))
    k2 = _semantic_action_key(ClickAction(element_id="e70"), _obs("e70"))
    assert k1 == k2


async def test_agent_loop_selects_jan7_2027_and_stops_on_semantic_loop(calendar_url: str):
    class _SemanticLoopDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback: str | None = None) -> AgentDecision:
            if observation.url == "about:blank":
                return AgentDecision(thought="Open calendar", action=NavigateAction(url=calendar_url))
            # Repeatedly click the no-op button
            noop = next(e for e in observation.elements if e.text == "No-op")
            return AgentDecision(thought="Click no-op", action=ClickAction(element_id=noop.element_id))

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_SemanticLoopDecider(),
        )
        res = await loop.run(TaskState(task_id="t-sem-loop", objective="Pick date", max_steps=10))
        assert res.status == TaskStatus.FAILED
        assert "Loop detected" in (res.error or "")
        assert res.metrics.total_steps <= 5
    finally:
        await session.close()
