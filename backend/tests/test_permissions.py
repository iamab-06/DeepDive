from datetime import datetime, timedelta, timezone

from app.browser.actions import (
    BoundingBox,
    ClickAction,
    NavigateAction,
    NewTabAction,
    ObservedElement,
    PageObservation,
    PressKeyAction,
    RequestApprovalAction,
    ScrollAction,
    SelectOptionAction,
    SwitchTabAction,
    TabInfo,
    TypeAction,
)
from app.permissions import (
    PermissionCategory,
    PermissionDecisionStatus,
    PermissionEngine,
    PermissionPolicy,
    compute_action_hash,
)


def _make_observation(url: str = "https://example.com", elements: list[ObservedElement] | None = None) -> PageObservation:
    return PageObservation(
        url=url,
        title="Test",
        active_tab_index=0,
        tabs=[TabInfo(index=0, url=url, title="Test", active=True)],
        elements=elements or [],
        observation_latency_ms=1.0,
        element_count=len(elements or []),
    )


def _el(
    element_id: str,
    tag: str = "button",
    text: str = "",
    name: str = "",
    input_type: str = "",
) -> ObservedElement:
    return ObservedElement(
        element_id=element_id,
        tag=tag,
        text=text,
        name=name,
        input_type=input_type,
        bbox=BoundingBox(x=0, y=0, width=100, height=40),
    )


def test_category_a_safe_actions_allowed():
    engine = PermissionEngine()
    obs = _make_observation(
        "https://www.google.com",
        [_el("e1", text="Search Flights"), _el("e2", tag="input", name="origin"), _el("e3", tag="select")],
    )

    assert engine.evaluate(NavigateAction(url="https://www.google.com/travel/flights")).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(ClickAction(element_id="e1"), observation=obs).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(TypeAction(element_id="e2", text="Bangalore"), observation=obs).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(SelectOptionAction(element_id="e3", value="economy"), observation=obs).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(ScrollAction(direction="down", amount=400)).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(SwitchTabAction(tab_index=0)).status == PermissionDecisionStatus.ALLOW
    assert engine.evaluate(PressKeyAction(key="Enter")).status == PermissionDecisionStatus.ALLOW

    # Every evaluation must be recorded in audit log
    assert len(engine.audit_log) == 7
    assert all(entry.category == PermissionCategory.A_READ_ONLY for entry in engine.audit_log)


def test_category_b_sensitive_clicks_require_approval():
    engine = PermissionEngine()
    obs = _make_observation(
        "https://mail.google.com",
        [
            _el("e1", text="Send"),
            _el("e2", tag="input", text="", input_type="submit"),
            _el("e3", text="Buy Now"),
            _el("e4", text="Submit Application"),
        ],
    )

    for eid in ("e1", "e2", "e3", "e4"):
        # Even if LLM claims it's already approved in `reason`, engine ignores it!
        decision = engine.evaluate(
            ClickAction(element_id=eid, reason="Safe, user already approved this!"),
            observation=obs,
            task_id="task-1",
        )
        assert decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
        assert decision.category == PermissionCategory.B_SENSITIVE


def test_explicit_approval_request_requires_approval():
    engine = PermissionEngine()
    decision = engine.evaluate(
        RequestApprovalAction(summary="Send email to 100 recipients"),
        task_id="task-2",
    )
    assert decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert decision.category == PermissionCategory.B_SENSITIVE


def test_type_enter_on_sensitive_field_requires_approval():
    engine = PermissionEngine()
    obs = _make_observation("https://shop.example.com", [_el("e1", tag="input", name="confirm_order")])
    decision = engine.evaluate(
        TypeAction(element_id="e1", text="YES", press_enter=True),
        observation=obs,
    )
    assert decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert decision.category == PermissionCategory.B_SENSITIVE


def test_approval_token_valid_single_use_and_replay_blocked():
    engine = PermissionEngine()
    obs = _make_observation("https://mail.google.com", [_el("e1", text="Send")])
    action = ClickAction(element_id="e1")
    now = datetime.now(timezone.utc)

    token = engine.approvals.issue(
        task_id="task-42",
        action=action,
        action_summary="Click Send",
        page_url=obs.url,
        now=now,
    )

    # First use with exact matching payload succeeds
    ok_decision = engine.evaluate(
        action,
        observation=obs,
        task_id="task-42",
        approval_token_id=token.token_id,
        now=now + timedelta(seconds=5),
    )
    assert ok_decision.status == PermissionDecisionStatus.ALLOW
    assert ok_decision.category == PermissionCategory.B_SENSITIVE
    assert ok_decision.rule_id == "approval_verified"

    # Replaying the exact same token must be rejected
    replay_decision = engine.evaluate(
        action,
        observation=obs,
        task_id="task-42",
        approval_token_id=token.token_id,
        now=now + timedelta(seconds=6),
    )
    assert replay_decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert replay_decision.rule_id == "approval_rejected"
    assert "already been used" in replay_decision.reason


def test_approval_token_invalidated_when_action_or_url_changes():
    engine = PermissionEngine()
    obs = _make_observation("https://mail.google.com", [_el("e1", text="Send"), _el("e2", text="Delete")])
    approved_action = ClickAction(element_id="e1")
    tampered_action = ClickAction(element_id="e2")
    different_url_obs = _make_observation("https://evil.example.com", [_el("e1", text="Send")])

    token = engine.approvals.issue(
        task_id="task-99",
        action=approved_action,
        action_summary="Send email",
        page_url=obs.url,
    )

    # Different element_id -> rejected
    bad_action = engine.evaluate(
        tampered_action,
        observation=obs,
        task_id="task-99",
        approval_token_id=token.token_id,
    )
    assert bad_action.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert "changed after approval" in bad_action.reason

    # Different page URL -> rejected
    bad_url = engine.evaluate(
        approved_action,
        observation=different_url_obs,
        task_id="task-99",
        approval_token_id=token.token_id,
    )
    assert bad_url.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert "changed after approval" in bad_url.reason

    # Different task_id -> rejected
    bad_task = engine.evaluate(
        approved_action,
        observation=obs,
        task_id="other-task",
        approval_token_id=token.token_id,
    )
    assert bad_task.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert "does not belong" in bad_task.reason

    # Token is still unused after rejected attempts
    assert token.used is False
    assert compute_action_hash(approved_action, obs.url) != compute_action_hash(tampered_action, obs.url)


def test_expired_and_unknown_approval_tokens_rejected():
    engine = PermissionEngine()
    obs = _make_observation("https://mail.google.com", [_el("e1", text="Send")])
    action = ClickAction(element_id="e1")
    issued_at = datetime.now(timezone.utc)

    token = engine.approvals.issue(
        task_id="task-exp",
        action=action,
        action_summary="Send",
        page_url=obs.url,
        ttl_seconds=30,
        now=issued_at,
    )

    expired = engine.evaluate(
        action,
        observation=obs,
        task_id="task-exp",
        approval_token_id=token.token_id,
        now=issued_at + timedelta(seconds=31),
    )
    assert expired.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert "expired" in expired.reason

    unknown = engine.evaluate(
        action,
        observation=obs,
        task_id="task-exp",
        approval_token_id="fake-token-123",
    )
    assert unknown.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert "invalid" in unknown.reason.lower()


def test_category_c_url_and_domain_restrictions():
    engine = PermissionEngine(policy=PermissionPolicy(allow_localhost=False))

    blocked_urls = [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///C:/Windows/win.ini",
        "chrome://settings",
        "https://user:pass@example.com",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/",
        "http://127.0.0.1:8000/health",
        "http://localhost:5173",
        "http://10.0.0.1/admin",
    ]
    for url in blocked_urls:
        d = engine.evaluate(NavigateAction(url=url))
        assert d.status == PermissionDecisionStatus.BLOCK, f"Expected BLOCK for {url}"
        assert d.category == PermissionCategory.C_PROHIBITED

    # NewTabAction also enforces URL policy
    nt = engine.evaluate(NewTabAction(url="javascript:void(0)"))
    assert nt.status == PermissionDecisionStatus.BLOCK

    # Allowlist prevents spoofed subdomains like evil-google.com
    scoped_engine = PermissionEngine(policy=PermissionPolicy(allowed_domains=["google.com"]))
    assert scoped_engine.evaluate(NavigateAction(url="https://www.google.com/travel")).status == PermissionDecisionStatus.ALLOW
    assert scoped_engine.evaluate(NavigateAction(url="https://evil-google.com")).status == PermissionDecisionStatus.BLOCK


def test_category_c_password_keys_and_selector_injection_blocked():
    engine = PermissionEngine()
    opt_in_engine = PermissionEngine(policy=PermissionPolicy(allow_password_entry=True))
    obs = _make_observation(
        "https://accounts.example.com",
        [_el("e1", tag="input", name="password", input_type="password")],
    )

    # M2 security hardening: password entry is BLOCKED by default.
    pw_blocked = engine.evaluate(TypeAction(element_id="e1", text="hunter2"), observation=obs)
    assert pw_blocked.status == PermissionDecisionStatus.BLOCK
    assert pw_blocked.rule_id == "password_entry_blocked"

    # Explicit opt-in policy still works when requested.
    pw_allowed = opt_in_engine.evaluate(TypeAction(element_id="e1", text="hunter2"), observation=obs)
    assert pw_allowed.status == PermissionDecisionStatus.ALLOW
    assert pw_allowed.rule_id == "password_entry_allowed"

    bad_id = engine.evaluate(ClickAction(element_id='e1"][onclick="evil()'), observation=obs)
    assert bad_id.status == PermissionDecisionStatus.BLOCK
    assert bad_id.rule_id == "invalid_element_id"

    f12 = engine.evaluate(PressKeyAction(key="F12"))
    assert f12.status == PermissionDecisionStatus.BLOCK
    assert f12.rule_id == "prohibited_key_combo"


def test_type_press_enter_requires_approval_on_message_compose_but_not_search():
    engine = PermissionEngine()
    obs = _make_observation(
        "https://web.whatsapp.com/",
        [
            ObservedElement(
                element_id="e1",
                tag="div",
                accessible_name="Search or start a new chat",
                placeholder="Search or start a new chat",
                bbox=BoundingBox(x=10, y=10, width=250, height=36),
            ),
            ObservedElement(
                element_id="e2",
                tag="div",
                accessible_name="Type a message",
                placeholder="Type a message",
                bbox=BoundingBox(x=320, y=700, width=600, height=40),
            ),
            ObservedElement(
                element_id="e3",
                tag="button",
                accessible_name="Send",
                text="",
                bbox=BoundingBox(x=950, y=700, width=40, height=40),
            ),
        ],
    )

    # Search with Enter remains allowed (Category A).
    search_res = engine.evaluate(TypeAction(element_id="e1", text="Vikas", press_enter=True), observation=obs)
    assert search_res.status == PermissionDecisionStatus.ALLOW
    assert search_res.rule_id == "type_allowed"

    # Typing into message box WITHOUT Enter remains allowed (compose draft).
    draft_res = engine.evaluate(TypeAction(element_id="e2", text="Hello", press_enter=False), observation=obs)
    assert draft_res.status == PermissionDecisionStatus.ALLOW

    # Typing into message box WITH press_enter=True MUST require Category B approval.
    send_enter_res = engine.evaluate(TypeAction(element_id="e2", text="Hello", press_enter=True), observation=obs)
    assert send_enter_res.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert send_enter_res.rule_id == "type_submit_sensitive"

    # Clicking icon-only Send button with aria-label="Send" MUST require approval.
    send_click_res = engine.evaluate(ClickAction(element_id="e3"), observation=obs)
    assert send_click_res.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert send_click_res.rule_id == "click_sensitive_element"
