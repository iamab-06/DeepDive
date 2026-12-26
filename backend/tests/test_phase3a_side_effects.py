from pathlib import Path

from app.agent.loop import AgentLoop
from app.agent.provider import AgentDecision, _build_prompt_context
from app.agent.state import SideEffectStatus, TaskState, TaskStatus
from app.browser.actions import (
    ActionExecutionResult,
    BoundingBox,
    ClickAction,
    DoneAction,
    ObservedElement,
    PageObservation,
)
from app.config import _ENV_FILE
from app.permissions import PermissionEngine


def _send_obs(*, url: str = "https://mail.example.test/#inbox?compose=1", sent: bool = False) -> PageObservation:
    return PageObservation(
        observation_id="obs_sent" if sent else "obs_draft",
        url="https://mail.example.test/#inbox" if sent else url,
        title="Mail",
        active_tab_index=0,
        tabs=[],
        elements=[]
        if sent
        else [
            ObservedElement(
                element_id="e6",
                tag="button",
                text="Send",
                accessible_name="Send",
                bbox=BoundingBox(x=10, y=10, width=80, height=30),
            )
        ],
        element_count=0 if sent else 1,
        text_excerpt="Message sent" if sent else "Draft ready",
        observation_latency_ms=1.0,
    )


def test_config_env_file_resolves_to_backend_dir():
    assert _ENV_FILE.name == ".env"
    assert _ENV_FILE.parent.name == "backend"
    assert Path(_ENV_FILE).is_absolute()


def test_legacy_task_state_without_executed_side_effects_loads_cleanly():
    legacy = TaskState.model_validate({"task_id": "old_1", "objective": "Legacy task"})
    assert legacy.executed_side_effects == []


async def test_side_effect_ledger_records_confirmed_and_surfaces_in_prompt():
    sent_flag = {"done": False}
    prompts: list[str] = []

    class _Adapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, **kwargs):
            return _send_obs(sent=sent_flag["done"])

        async def execute_action(self, tab_id: str, action, **kwargs):
            sent_flag["done"] = True
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=1.0,
                url_before="https://mail.example.test/#inbox?compose=1",
                url_after="https://mail.example.test/#inbox",
                detail="Clicked e6",
            )

    class _Decider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            prompts.append(_build_prompt_context(state, observation, feedback))
            if state.executed_side_effects:
                return AgentDecision(thought="Already sent", action=DoneAction(final_answer="Sent once."))
            return AgentDecision(thought="Send", action=ClickAction(element_id="e6"))

    loop = AgentLoop(adapter=_Adapter(), permissions=PermissionEngine(), decider=_Decider())  # type: ignore[arg-type]
    state = TaskState(task_id="se_ok_1", objective="Send test email", assigned_tab_id="t1")
    paused = await loop.run(state)
    assert paused.status == TaskStatus.AWAITING_APPROVAL
    assert paused.pending_approval is not None
    # Not yet dispatched while awaiting approval.
    assert state.executed_side_effects == []

    completed = await loop.run(state, approval_token_id=paused.pending_approval.token_id)
    assert completed.status == TaskStatus.COMPLETED
    assert len(completed.executed_side_effects) == 1
    entry = completed.executed_side_effects[0]
    assert entry.status == SideEffectStatus.CONFIRMED
    assert entry.action_name == "click"
    assert entry.target_label == "Send"
    assert entry.payload_hash
    assert any("EXECUTED SIDE EFFECTS" in p and "[CONFIRMED]" in p for p in prompts)


async def test_side_effect_ledger_marks_uncertain_on_mid_action_disconnect():
    class _DisconnectAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, **kwargs):
            return _send_obs(sent=False)

        async def execute_action(self, tab_id: str, action, **kwargs):
            self.is_connected = False
            raise ConnectionError("Extension disconnected mid-send")

    class _SendDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Send", action=ClickAction(element_id="e6"))

    loop = AgentLoop(adapter=_DisconnectAdapter(), permissions=PermissionEngine(), decider=_SendDecider())  # type: ignore[arg-type]
    state = TaskState(task_id="se_disc_1", objective="Send test email", assigned_tab_id="t1")
    paused = await loop.run(state)
    assert paused.status == TaskStatus.AWAITING_APPROVAL
    assert paused.pending_approval is not None

    interrupted = await loop.run(state, approval_token_id=paused.pending_approval.token_id)
    assert interrupted.status == TaskStatus.INTERRUPTED
    assert len(interrupted.executed_side_effects) == 1
    assert interrupted.executed_side_effects[0].status == SideEffectStatus.UNCERTAIN
