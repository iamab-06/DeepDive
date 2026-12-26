from app.agent.delta import compute_observation_delta
from app.agent.provider import _build_prompt_context
from app.agent.state import StepRecord, TaskState
from app.browser.actions import BoundingBox, ObservedElement, PageObservation


def _obs(
    *,
    url: str = "https://example.test/app",
    elements: list[ObservedElement] | None = None,
    text_excerpt: str = "Ready",
    screenshot_hash: str | None = None,
    element_count: int | None = None,
) -> PageObservation:
    els = elements or []
    return PageObservation(
        observation_id="obs_1",
        url=url,
        title="App",
        active_tab_index=0,
        tabs=[],
        elements=els,
        element_count=element_count if element_count is not None else len(els),
        text_excerpt=text_excerpt,
        screenshot_hash=screenshot_hash,
        observation_latency_ms=1.0,
    )


def _field(
    element_id: str,
    *,
    tag: str = "input",
    role: str = "",
    name: str = "",
    accessible_name: str = "",
    value: str = "",
    input_type: str = "text",
) -> ObservedElement:
    return ObservedElement(
        element_id=element_id,
        tag=tag,
        role=role,
        name=name,
        accessible_name=accessible_name,
        value=value,
        input_type=input_type,
        bbox=BoundingBox(x=10, y=10, width=200, height=30),
    )


def test_delta_handles_missing_observations_safely():
    d1 = compute_observation_delta(None, _obs())
    d2 = compute_observation_delta(_obs(), None)
    assert d1.meaningful_change is False
    assert d2.meaningful_change is False
    assert "unavailable" in d1.summary.lower()


def test_delta_detects_url_dialog_and_three_changed_fields():
    before = _obs(
        url="https://mail.example.test/#inbox",
        elements=[
            _field("e1", accessible_name="To recipients", value=""),
            _field("e2", name="subjectbox", accessible_name="Subject", value=""),
            _field("e3", tag="div", role="textbox", accessible_name="Message Body", value=""),
        ],
        text_excerpt="Inbox list",
    )
    after = _obs(
        url="https://mail.example.test/#inbox?compose=123",
        elements=[
            _field("e9", accessible_name="To recipients", value="test@example.com"),
            _field("e8", name="subjectbox", accessible_name="Subject", value="Hello"),
            _field("e7", tag="div", role="textbox", accessible_name="Message Body", value="Hi!"),
        ],
        text_excerpt="[DIALOG] Compose [PAGE] Inbox list",
    )
    delta = compute_observation_delta(before, after)
    assert delta.meaningful_change is True
    assert delta.url_changed is True
    assert delta.dialog_appeared is True
    assert len(delta.fields_changed) == 3
    assert "test@example.com" in delta.summary
    assert "Hello" in delta.summary
    assert "Hi!" in delta.summary


def test_delta_detects_added_and_removed_fields():
    before = _obs(elements=[_field("e1", accessible_name="Search", value="cat")])
    after = _obs(elements=[_field("e2", accessible_name="GIF Search", value="")])
    delta = compute_observation_delta(before, after)
    assert delta.meaningful_change is True
    assert len(delta.fields_added) == 1
    assert len(delta.fields_removed) == 1
    assert "added" in delta.summary and "removed" in delta.summary


def test_delta_ignores_cosmetic_timestamp_and_tiny_count_jitter():
    before = _obs(
        elements=[_field("e1", accessible_name="Search", value="abc")],
        text_excerpt="Last updated 12:00:01",
        element_count=10,
        screenshot_hash="samehash",
    )
    after = _obs(
        elements=[_field("e1", accessible_name="Search", value="abc")],
        text_excerpt="Last updated 12:00:02",
        element_count=11,
        screenshot_hash="samehash",
    )
    delta = compute_observation_delta(before, after)
    assert delta.meaningful_change is False
    assert delta.summary == "No meaningful state change detected."


def test_build_prompt_context_includes_rich_history_delta_and_redacts_passwords():
    state = TaskState(task_id="t_ctx", objective="Compose email")
    for i in range(1, 10):
        state.history.append(
            StepRecord(
                step_number=i,
                url_before="https://example.test",
                url_after="https://example.test",
                action={
                    "action": "type",
                    "element_id": f"e{i}",
                    "text": "***" if i == 5 else f"val-{i}",
                    "press_enter": i == 4,
                },
                execution_success=True,
                verified=(i != 6),
                delta_summary=f'input "F{i}": (empty) -> val-{i}' if i != 5 else "password updated",
            )
        )
    ctx = _build_prompt_context(state, _obs())
    # Keeps last 8 steps (2..9, dropping step 1)
    assert "Step 1 [" not in ctx
    assert "Step 2 [" in ctx
    assert "Step 9 [OK/VERIFIED]" in ctx
    assert 'type(e4, text="val-4", press_enter=True)' in ctx
    assert 'text="***"' in ctx
    assert "Step 6 [OK/UNVERIFIED]" in ctx
    assert 'input "F9": (empty) -> val-9' in ctx
