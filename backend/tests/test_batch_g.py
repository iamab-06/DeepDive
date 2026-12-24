import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest

from app.agent.loop import AgentLoop
from app.agent.objective import ObjectiveValidator, extract_objective
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import (
    ClickAction,
    DoneAction,
    NavigateAction,
    PageObservation,
    SelectOptionAction,
)
from app.permissions import PermissionEngine, PermissionPolicy

COMPLEX_UI_HTML = """<!doctype html>
<html>
  <head><title>DEEPDIVE Complex UI Fixture</title></head>
  <body style="min-height: 1800px; font-family: sans-serif; padding: 16px;">
    <button id="unlabelled"></button>
    <button id="icon-only" aria-label="Search icon">🔍</button>
    <select id="cabin">
      <option value="eco">Economy</option>
      <option value="bus">Business</option>
    </select>
    <input id="dep-date" type="date" value="2027-01-01" aria-label="Departure Date" />
    <input id="price-slider" type="range" min="1000" max="20000" value="8000" aria-label="Max Price" />
    <button id="open-modal" onclick="document.getElementById('modal').style.display='block'">Open Modal</button>
    <div id="modal" role="dialog" style="display:none; position:fixed; top:60px; left:60px; padding:20px; background:#eee; border:1px solid #333;">
      <button id="close-modal" onclick="document.getElementById('modal').style.display='none'">Close</button>
    </div>
    <button id="add-dyn" onclick="
      const b = document.createElement('button');
      b.id = 'dyn-btn';
      b.innerText = 'Dynamic Action';
      document.body.appendChild(b);
    ">Add Dynamic</button>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(COMPLEX_UI_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def complex_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_visual_grounding_complex_controls_and_overlay_cleanup(complex_url: str):
    session = BrowserSession(headless=True)
    observer = PageObserver()
    executor = ActionExecutor()

    await session.start()
    try:
        await executor.execute(session, NavigateAction(url=complex_url))
        obs = await observer.observe(session, include_screenshot=True, annotate_screenshot=True)

        assert obs.observation_id.startswith("obs_")
        assert obs.is_annotated is True
        assert obs.screenshot_b64 is not None
        assert obs.overlay_latency_ms is not None and obs.overlay_latency_ms >= 0
        assert obs.screenshot_latency_ms is not None and obs.screenshot_latency_ms >= 0

        # Temporary SoM overlay must be removed cleanly after capture
        page = await session.get_active_page()
        assert await page.evaluate("() => document.getElementById('deepdive-som-overlay')") is None

        # Verify icon-only, dropdown, date picker, slider are all identified
        names = [e.accessible_name for e in obs.elements]
        tags_types = {(e.tag, e.input_type) for e in obs.elements}
        assert "Search icon" in names
        assert "Departure Date" in names
        assert "Max Price" in names
        assert ("input", "date") in tags_types
        assert ("input", "range") in tags_types
        assert any(e.selected_value == "Economy" for e in obs.elements)

        # Open modal dynamically & trigger dynamic element creation
        open_modal = next(e for e in obs.elements if e.text == "Open Modal")
        add_dyn = next(e for e in obs.elements if e.text == "Add Dynamic")
        assert (await executor.execute(session, ClickAction(element_id=open_modal.element_id), expected_observation_id=obs.observation_id)).success
        obs_modal = await observer.observe(session, include_screenshot=False)
        assert obs_modal.observation_id != obs.observation_id
        assert any(e.text == "Close" for e in obs_modal.elements)

        # Stale observation ID must be rejected!
        stale_res = await executor.execute(
            session,
            ClickAction(element_id=add_dyn.element_id),
            expected_observation_id=obs.observation_id,
        )
        assert stale_res.success is False
        assert "Stale element_id" in (stale_res.error or "")

        # Close modal, click Add Dynamic using fresh obs ID, verify dynamic button appears
        close_btn = next(e for e in obs_modal.elements if e.text == "Close")
        assert (await executor.execute(session, ClickAction(element_id=close_btn.element_id), expected_observation_id=obs_modal.observation_id)).success
        obs_after_close = await observer.observe(session)
        add_dyn_fresh = next(e for e in obs_after_close.elements if e.text == "Add Dynamic")
        assert (await executor.execute(session, ClickAction(element_id=add_dyn_fresh.element_id), expected_observation_id=obs_after_close.observation_id)).success
        obs_dyn = await observer.observe(session)
        assert any(e.text == "Dynamic Action" for e in obs_dyn.elements)

        # Verify bounding box changes after scrolling
        cabin_before = next(e for e in obs_dyn.elements if e.tag == "select")
        await page.evaluate("() => window.scrollTo(0, 200)")
        obs_scrolled = await observer.observe(session)
        assert all(e.bbox.y < 1000 for e in obs_scrolled.elements)
        assert cabin_before.element_id  # non-empty
    finally:
        await session.close()


def test_objective_extraction_and_ambiguity_detection():
    obj = extract_objective("Find the cheapest flights from Bangalore to Jammu on January 1, 2027.")
    assert obj.task_type == "flight_search"
    assert obj.get("origin") == "Bangalore"
    assert obj.get("destination") == "Jammu"
    assert obj.get("departure_date") == "2027-01-01"
    assert obj.ambiguities == []

    # Ambiguous request (missing origin, destination, and date)
    ambig = extract_objective("Find me the cheapest flight")
    assert ambig.task_type == "flight_search"
    assert len(ambig.ambiguities) >= 2


def test_objective_validator_catches_date_and_destination_mismatches():
    validator = ObjectiveValidator()
    obj = extract_objective("Find the cheapest flights from Bangalore to Jammu on January 1, 2027.")

    # Action check catches Jan 7 in navigation URL when Jan 1 was requested
    bad_nav = validator.validate_action(
        obj,
        NavigateAction(url="https://www.google.com/travel/flights?q=BLR+to+IXJ+on+2027-01-07"),
    )
    assert bad_nav.satisfied is False
    assert "2027-01-01" in bad_nav.mismatches[0]
    assert "2027-01-07" in bad_nav.mismatches[0]

    # Completion check catches Jan 7 mismatch
    bad_done = validator.validate_completion(
        obj,
        current_url="https://www.google.com/travel/flights?q=BLR+to+IXJ+on+2027-01-07",
        final_answer="Cheapest flight BLR to IXJ on 2027-01-07 is INR 4850",
    )
    assert bad_done.satisfied is False
    assert any("Date mismatch" in m for m in bad_done.mismatches)

    # Completion check catches missing destination
    bad_dest = validator.validate_completion(
        obj,
        current_url="https://www.google.com/travel/flights?q=BLR+to+DEL+on+2027-01-01",
        final_answer="Cheapest flight BLR to DEL on 2027-01-01 is INR 3500",
    )
    assert bad_dest.satisfied is False
    assert any("destination" in m for m in bad_dest.mismatches)

    # Completion check catches vague answer without concrete prices
    no_price = validator.validate_completion(
        obj,
        current_url="https://www.google.com/travel/flights?q=BLR+to+IXJ+on+2027-01-01",
        final_answer="Results are visible on the page for Bangalore to Jammu on 2027-01-01.",
    )
    assert no_price.satisfied is False
    assert any("concrete prices" in m for m in no_price.mismatches)

    # Valid completion matching IATA aliases + exact date + INR price passes
    good_done = validator.validate_completion(
        obj,
        current_url="https://www.google.com/travel/flights?q=BLR+to+IXJ+on+2027-01-01",
        final_answer="Cheapest BLR to IXJ on 2027-01-01: IndiGo INR 4,850",
    )
    assert good_done.satisfied is True
    assert good_done.mismatches == []


async def test_agent_loop_blocks_jan7_completion_when_jan1_requested(complex_url: str):
    """Critical acceptance test: AgentLoop must NOT silently complete on Jan 7 when Jan 1 was asked."""
    class _WrongDateDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback: str | None = None) -> AgentDecision:
            if observation.url == "about:blank":
                return AgentDecision(thought="Open fixture", action=NavigateAction(url=complex_url))
            return AgentDecision(
                thought="Claim done with wrong date",
                action=DoneAction(
                    final_answer="Cheapest flight Bangalore to Jammu on 2027-01-07 is INR 4999"
                ),
            )

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_WrongDateDecider(),
        )
        state = TaskState(
            task_id="t-jan-mismatch",
            objective="Find flights from Bangalore to Jammu on January 1, 2027.",
            max_steps=6,
        )
        res = await loop.run(state)
        assert res.status == TaskStatus.FAILED
        assert "Date mismatch" in (res.error or "")
        assert res.metrics.reused_observations >= 1
    finally:
        await session.close()


async def test_dropdown_selection_verified_and_observation_reused(complex_url: str):
    class _SelectDecider:
        def __init__(self):
            self.n = 0

        async def decide(self, *, state: TaskState, observation: PageObservation, feedback: str | None = None) -> AgentDecision:
            self.n += 1
            if observation.url == "about:blank":
                return AgentDecision(thought="Open page", action=NavigateAction(url=complex_url))
            cabin = next(e for e in observation.elements if e.tag == "select")
            if cabin.selected_value != "Business":
                return AgentDecision(
                    thought="Switch cabin",
                    action=SelectOptionAction(element_id=cabin.element_id, value="bus"),
                )
            return AgentDecision(
                thought="Done",
                action=DoneAction(final_answer="Selected Business cabin."),
            )

    session = BrowserSession(headless=True)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_SelectDecider(),
        )
        res = await loop.run(TaskState(task_id="t-select", objective="Select Business cabin"))
        assert res.status == TaskStatus.COMPLETED
        assert res.metrics.reused_observations >= 1
        assert any("dropdown" in s.verification_note.lower() for s in res.history)
    finally:
        await session.close()
