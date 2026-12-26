from app.agent.recovery import FailureKind, diagnose_failure


def test_diagnose_all_failure_kinds():
    # DISCONNECTED
    d_disc = diagnose_failure(error="Extension disconnected mid-action", is_disconnect=True)
    assert d_disc.kind == FailureKind.DISCONNECTED
    assert d_disc.retry_safe is False
    assert d_disc.partial_success_possible is True

    # DRAFT_INCOMPLETE
    d_draft = diagnose_failure(
        error="email body editor is empty",
        permission_rule="draft_verification_failed",
    )
    assert d_draft.kind == FailureKind.DRAFT_INCOMPLETE
    assert d_draft.retry_safe is False
    assert "DRAFT VERIFICATION FAILED" in d_draft.feedback

    # UNVERIFIED_SIDE_EFFECT
    d_side = diagnose_failure(
        action={"action": "click", "element_id": "e6"},
        error="Timeout waiting for confirmation",
        is_side_effect=True,
    )
    assert d_side.kind == FailureKind.UNVERIFIED_SIDE_EFFECT
    assert d_side.retry_safe is False
    assert d_side.partial_success_possible is True
    assert d_side.needs_screenshot is True

    # OBSERVATION_STALE
    d_obs = diagnose_failure(error="Stale element_id 'e5' (observation mismatch).")
    assert d_obs.kind == FailureKind.OBSERVATION_STALE
    assert d_obs.needs_screenshot is True

    # STALE_ELEMENT
    d_stale = diagnose_failure(error="Stale element_id 'e12' (not found in DOM). Re-observe the page.")
    assert d_stale.kind == FailureKind.STALE_ELEMENT
    assert d_stale.retry_safe is False
    assert d_stale.needs_screenshot is True
    assert "STALE ELEMENT:" in d_stale.feedback

    # WRONG_TARGET
    d_wrong = diagnose_failure(error="Element 'e3' (<div>) is not directly editable.")
    assert d_wrong.kind == FailureKind.WRONG_TARGET
    assert d_wrong.retry_safe is False
    assert d_wrong.needs_screenshot is True

    # ACTION_REJECTED
    d_rej = diagnose_failure(error="Action blocked by policy", permission_rule="password_entry_blocked")
    assert d_rej.kind == FailureKind.ACTION_REJECTED
    assert d_rej.retry_safe is False

    # NO_TRANSITION
    d_stall = diagnose_failure(action={"action": "click", "element_id": "e1"}, repeat_count=2)
    assert d_stall.kind == FailureKind.NO_TRANSITION
    assert d_stall.retry_safe is False
    assert d_stall.needs_screenshot is True
    assert "STALL WARNING" in d_stall.feedback
    assert "click_at" in d_stall.feedback

    # UNKNOWN
    d_unk = diagnose_failure(error="Unexpected transient error")
    assert d_unk.kind == FailureKind.UNKNOWN
    assert d_unk.retry_safe is True
