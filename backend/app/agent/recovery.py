from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class FailureKind(str, Enum):
    """Typed classification for browser execution and verification failures."""

    STALE_ELEMENT = "stale_element"
    NO_TRANSITION = "no_transition"
    WRONG_TARGET = "wrong_target"
    ACTION_REJECTED = "action_rejected"
    OBSERVATION_STALE = "observation_stale"
    DRAFT_INCOMPLETE = "draft_incomplete"
    UNVERIFIED_SIDE_EFFECT = "unverified_side_effect"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"


class RecoveryDiagnosis(BaseModel):
    """Structured diagnosis and bounded recovery plan after a failure or stall."""

    kind: FailureKind
    evidence: str
    previous_action: dict[str, Any] = Field(default_factory=dict)
    observation_id: str = ""
    partial_success_possible: bool = False
    retry_safe: bool = True
    needs_screenshot: bool = False
    suggested_strategies: list[str] = Field(default_factory=list)
    feedback: str = ""


def diagnose_failure(
    *,
    action: dict[str, Any] | None = None,
    error: str | None = None,
    verification_note: str | None = None,
    permission_rule: str = "",
    observation_id: str = "",
    is_disconnect: bool = False,
    is_side_effect: bool = False,
    repeat_count: int = 0,
) -> RecoveryDiagnosis:
    """Classify an execution/verification failure into a bounded RecoveryDiagnosis.

    Never weakens permissions or loop detection thresholds; never recommends
    blindly retrying an uncertain external side effect.
    """
    act = action or {}
    err = (error or "").strip()
    err_low = err.lower()
    note_low = (verification_note or "").lower()

    if is_disconnect or any(
        m in err_low
        for m in ("disconnected", "connection closed", "not connected", "target page, context or browser has been closed")
    ):
        return RecoveryDiagnosis(
            kind=FailureKind.DISCONNECTED,
            evidence=err or "Browser connection lost.",
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=True,
            retry_safe=False,
            needs_screenshot=False,
            suggested_strategies=["mark_interrupted", "wait_for_reconnect_and_observe"],
            feedback="Browser connection was lost. Outcome is uncertain; do not retry automatically.",
        )

    if permission_rule == "draft_verification_failed":
        return RecoveryDiagnosis(
            kind=FailureKind.DRAFT_INCOMPLETE,
            evidence=err or verification_note or "Draft verification failed.",
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=True,
            retry_safe=False,
            needs_screenshot=False,
            suggested_strategies=["inspect_empty_fields", "populate_missing_field", "re_observe_before_approval"],
            feedback=(
                f"DRAFT VERIFICATION FAILED — do NOT request approval or click Send yet: {err}. "
                "Do not trust intended content from the objective. Inspect the actual [empty] fields "
                "in the observation, type the missing/incorrect content into the right editable field, "
                "and verify it appears in the next observation before asking for approval."
            ),
        )

    if is_side_effect and (err or "uncertain" in note_low or repeat_count >= 2):
        return RecoveryDiagnosis(
            kind=FailureKind.UNVERIFIED_SIDE_EFFECT,
            evidence=err or verification_note or "External side-effect outcome is uncertain.",
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=True,
            retry_safe=False,
            needs_screenshot=True,
            suggested_strategies=["observe_confirmation_state", "do_not_redispatch"],
            feedback=(
                "UNVERIFIED SIDE EFFECT: The previous sensitive action may already have succeeded. "
                "Do NOT repeat the action or recreate the draft. Observe the page for confirmation first."
            ),
        )

    if "observation mismatch" in err_low:
        return RecoveryDiagnosis(
            kind=FailureKind.OBSERVATION_STALE,
            evidence=err,
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=False,
            retry_safe=True,
            needs_screenshot=True,
            suggested_strategies=["refresh_observation", "reselect_target_from_fresh_obs"],
            feedback=(
                f"OBSERVATION STALE: {err} Refresh observation and select the target using the new observation_id."
            ),
        )

    if "stale element_id" in err_low or "not found in dom" in err_low:
        return RecoveryDiagnosis(
            kind=FailureKind.STALE_ELEMENT,
            evidence=err,
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=False,
            retry_safe=False,
            needs_screenshot=True,
            suggested_strategies=["refresh_observation", "inspect_screenshot", "select_new_element_id"],
            feedback=(
                f"STALE ELEMENT: {err} "
                "The dynamic panel or picker likely re-rendered or closed. "
                "Inspect the fresh observation and annotated screenshot before clicking again; "
                "do NOT reuse the old element_id."
            ),
        )

    if any(m in err_low for m in ("not directly editable", "hidden", "disabled", "obscured", "zero size")):
        return RecoveryDiagnosis(
            kind=FailureKind.WRONG_TARGET,
            evidence=err,
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=False,
            retry_safe=False,
            needs_screenshot=True,
            suggested_strategies=["click_wrapper_to_reveal_input", "select_inner_editable", "use_click_at"],
            feedback=(
                f"WRONG TARGET: {err} Choose the actual visible, editable control instead of repeating on this element."
            ),
        )

    if permission_rule and permission_rule not in {"", "click_read_only", "type_allowed", "url_allowed"} and "block" in err_low:
        return RecoveryDiagnosis(
            kind=FailureKind.ACTION_REJECTED,
            evidence=err,
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=False,
            retry_safe=False,
            needs_screenshot=False,
            suggested_strategies=["choose_permitted_alternative", "ask_user"],
            feedback=f"ACTION REJECTED by policy ({permission_rule}): {err}",
        )

    if repeat_count >= 2 or "no url, form value" in note_low or "screenshot unchanged" in note_low:
        act_name = str(act.get("action") or "action")
        return RecoveryDiagnosis(
            kind=FailureKind.NO_TRANSITION,
            evidence=err or verification_note or f"Repeated '{act_name}' without progress.",
            previous_action=act,
            observation_id=observation_id,
            partial_success_possible=False,
            retry_safe=False,
            needs_screenshot=True,
            suggested_strategies=["inspect_screenshot", "click_at", "press_key_enter", "refresh_observation"],
            feedback=(
                f"STALL WARNING: You already tried '{act_name}' on this same target/state with no progress. "
                "Do NOT repeat the same action. Re-examine the latest observation and annotated screenshot: "
                "check whether the element is still present, whether its temporary element_id changed, and "
                "whether you targeted the correct control/row. Try an alternative interaction mechanism "
                "such as click_at (trusted viewport coordinates), trusted press_key('Enter'), or request a "
                "fresh observation (request_screenshot_next=true) instead of clicking the same logical element again."
            ),
        )

    return RecoveryDiagnosis(
        kind=FailureKind.UNKNOWN,
        evidence=err or verification_note or "Unknown execution failure.",
        previous_action=act,
        observation_id=observation_id,
        partial_success_possible=False,
        retry_safe=True,
        needs_screenshot=False,
        suggested_strategies=["refresh_observation", "choose_alternative_action"],
        feedback=f"Execution issue: {err or verification_note or 'Unknown error.'}",
    )
