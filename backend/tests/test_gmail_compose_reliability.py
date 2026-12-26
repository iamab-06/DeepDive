from pathlib import Path

from playwright.async_api import async_playwright

from app.agent.loop import (
    AgentLoop,
    _extract_email_draft_requirements,
    _verify_compose_draft_before_approval,
    _verify_transition,
)
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser.actions import (
    ActionExecutionResult,
    BoundingBox,
    ClickAction,
    DoneAction,
    NavigateAction,
    NewTabAction,
    ObservedElement,
    PageObservation,
    RequestApprovalAction,
    TypeAction,
)
from app.permissions import PermissionDecisionStatus, PermissionEngine

OBS_JS_PATH = Path(__file__).resolve().parents[2] / "extension" / "content_observer.js"

GMAIL_LIKE_HTML = """<!doctype html>
<html><body>
  <div id="inbox">""" + ("Inbox row summary text for background mail list. " * 60) + """</div>
  <div role="dialog" aria-label="New Message" style="position:fixed;right:20px;bottom:20px;width:480px;height:420px;background:#fff;border:1px solid #ccc;">
    <div id="to-wrap" style="padding:8px;">Recipients</div>
    <input id="to-input" aria-label="To recipients" role="combobox" style="width:300px;height:24px;" />
    <div id="chips"></div>
    <input id="subject" name="subjectbox" placeholder="Subject" style="width:300px;height:24px;" />
    <div id="body" role="textbox" aria-label="Message Body" contenteditable="true" style="width:440px;height:200px;border:1px solid #eee;"></div>
    <button id="send-btn">Send</button>
  </div>
  <script>
    window.__sendCount = 0;
    document.getElementById("to-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target.value.trim()) {
        const chip = document.createElement("span");
        chip.textContent = "Chip: " + e.target.value.trim();
        document.getElementById("chips").appendChild(chip);
        e.target.value = "";
      }
    });
    document.getElementById("send-btn").addEventListener("click", () => {
      window.__sendCount += 1;
    });
  </script>
</body></html>"""


def _make_obs(body_value: str, excerpt: str = "New Message") -> PageObservation:
    return PageObservation(
        observation_id="obs_1",
        url="https://mail.google.com/mail/u/0/#inbox?compose=new",
        title="Inbox - Gmail",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e1",
                tag="div",
                role="textbox",
                accessible_name="Message Body",
                value=body_value,
                bbox=BoundingBox(x=100, y=200, width=400, height=200),
            )
        ],
        element_count=1,
        text_excerpt=excerpt,
        observation_latency_ms=1.0,
    )


def test_verify_transition_detects_contenteditable_body_update():
    before = _make_obs(body_value="")
    after = _make_obs(body_value="congratulation you have qualified for round 2.")
    ok, note = _verify_transition(
        TypeAction(element_id="e1", text="congratulation you have qualified for round 2.", clear_first=True),
        before,
        after,
    )
    assert ok is True
    assert note == "Form field or dropdown value updated."


def test_send_approval_required_and_invalidated_on_change():
    engine = PermissionEngine()
    obs = PageObservation(
        observation_id="obs_send",
        url="https://mail.google.com/mail/u/0/#inbox?compose=abc",
        title="Gmail",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e9",
                tag="button",
                text="Send",
                accessible_name="Send",
                bbox=BoundingBox(x=100, y=400, width=80, height=32),
            )
        ],
        element_count=1,
        text_excerpt="Vikas (vikasthakur14325@gmail.com) Round 2 Qualification",
        observation_latency_ms=1.0,
    )
    send_action = ClickAction(element_id="e9")
    decision = engine.evaluate(send_action, observation=obs, task_id="gmail-1")
    assert decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert decision.rule_id == "click_sensitive_element"

    token = engine.approvals.issue(
        task_id="gmail-1",
        action=send_action,
        action_summary="Send email",
        page_url=obs.url,
    )
    # Changed compose URL/draft invalidates approval.
    changed_obs = obs.model_copy(update={"url": "https://mail.google.com/mail/u/0/#inbox?compose=different"})
    recheck = engine.evaluate(
        send_action,
        observation=changed_obs,
        task_id="gmail-1",
        approval_token_id=token.token_id,
    )
    assert recheck.status == PermissionDecisionStatus.REQUIRE_APPROVAL
    assert token.used is False


async def test_chromium_gmail_like_compose_dialog_no_duplication_and_dialog_excerpt():
    obs_js = OBS_JS_PATH.read_text(encoding="utf-8")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.set_content(GMAIL_LIKE_HTML)
        await page.add_script_tag(content=obs_js)

        obs1 = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'obs_1' })")
        assert obs1["text_excerpt"].startswith("[DIALOG]"), "Dialog state must precede long background inbox text"
        assert "Recipients" in obs1["text_excerpt"]

        # 1. Typing into plain <div>Recipients</div> wrapper must NOT throw Illegal invocation.
        to_wrap = next(e for e in obs1["elements"] if e["text"] == "Recipients")
        wrap_res = await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": to_wrap["element_id"], "text": "x@y.com", "clearFirst": True, "pressEnter": False},
        )
        assert wrap_res["success"] is False
        assert "not directly editable" in wrap_res["error"].lower()

        # 2. Fill real recipient input and verify chip via [DIALOG] excerpt.
        to_el = next(e for e in obs1["elements"] if e["accessible_name"] == "To recipients")
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": to_el["element_id"], "text": "vikasthakur14325@gmail.com", "clearFirst": True, "pressEnter": False},
        )
        cdp = await page.context.new_cdp_session(page)
        base = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
        await cdp.send("Input.dispatchKeyEvent", {**base, "type": "rawKeyDown"})
        await cdp.send("Input.dispatchKeyEvent", {**base, "type": "char", "text": "\r", "unmodifiedText": "\r"})
        await cdp.send("Input.dispatchKeyEvent", {**base, "type": "keyUp"})

        # 3. Fill subject and body cleanly without duplication even if repeated with clearFirst=true.
        subj_el = next(e for e in obs1["elements"] if e["name"] == "subjectbox")
        body_el = next(e for e in obs1["elements"] if e["accessible_name"] == "Message Body")
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": subj_el["element_id"], "text": "Round 2 Qualification", "clearFirst": True, "pressEnter": False},
        )
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": body_el["element_id"], "text": "congratulation you have qualified for round 2.", "clearFirst": True, "pressEnter": False},
        )
        # Re-applying with clearFirst=true must replace cleanly (no duplicate text).
        await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "type", "elementId": body_el["element_id"], "text": "congratulation you have qualified for round 2.", "clearFirst": True, "pressEnter": False},
        )

        obs2 = await page.evaluate("window.deepdiveObserveDOM({ maxElements: 80, obsId: 'obs_2' })")
        assert "Chip: vikasthakur14325@gmail.com" in obs2["text_excerpt"]
        subj_obs = next(e for e in obs2["elements"] if e["name"] == "subjectbox")
        assert subj_obs["value"] == "Round 2 Qualification"
        body_obs = next(e for e in obs2["elements"] if e["accessible_name"] == "Message Body")
        assert body_obs["value"] == "congratulation you have qualified for round 2."

        # 4. Single Send click increments send counter once.
        send_el = next(e for e in obs2["elements"] if e["text"] == "Send")
        send_res = await page.evaluate(
            "opts => window.deepdivePerformElementAction(opts)",
            {"kind": "click", "elementId": send_el["element_id"]},
        )
        assert send_res["success"] is True
        assert await page.evaluate("window.__sendCount") == 1

        await browser.close()


async def test_request_approval_resume_records_ack_and_prevents_post_compose_loop():
    obs = _make_obs(
        body_value="Hi Vikas, test body.",
        excerpt="[DIALOG] vikasthakur14325@gmail.com Test Email Hi Vikas, test body. Send",
    )
    feedback_seen: list[str | None] = []
    send_clicks = 0

    class _DraftAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            return obs

        async def execute_action(self, tab_id: str, action, **kwargs):
            nonlocal send_clicks
            if isinstance(action, ClickAction):
                send_clicks += 1
            raise AssertionError(f"Unexpected browser action executed: {action}")

    class _PrepareOnlyDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            feedback_seen.append(feedback)
            if feedback and "USER APPROVED your previous request_approval" in feedback:
                return AgentDecision(
                    thought="User approved the prepared draft; completing without re-requesting approval.",
                    action=DoneAction(final_answer="Draft prepared and approved by user; not sent automatically."),
                )
            return AgentDecision(
                thought="Draft is ready; request approval before sending.",
                action=RequestApprovalAction(
                    summary="Email to vikasthakur14325@gmail.com with Subject: Test Email is ready.",
                    target_action={},
                ),
            )

    engine = PermissionEngine()
    loop = AgentLoop(
        adapter=_DraftAdapter(),  # type: ignore[arg-type]
        permissions=engine,
        decider=_PrepareOnlyDecider(),
    )
    state = TaskState(
        task_id="gmail_ack_1",
        objective="Prepare the email and ask for my approval before sending.",
        assigned_tab_id="t1",
    )

    paused = await loop.run(state)
    assert paused.status == TaskStatus.AWAITING_APPROVAL
    assert paused.pending_approval is not None
    assert send_clicks == 0

    completed = await loop.run(state, approval_token_id=paused.pending_approval.token_id)

    assert completed.status == TaskStatus.COMPLETED
    assert send_clicks == 0
    assert any(
        s.permission_rule == "approval_verified" and "User approved request:" in s.execution_detail
        for s in completed.history
    )
    assert any(fb and "USER APPROVED your previous request_approval" in fb for fb in feedback_seen)


async def test_new_tab_on_about_blank_navigates_in_place_without_duplicate_tab():
    executed: list[object] = []

    class _BlankTabAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            url = "https://mail.google.com/mail/u/0/#inbox" if executed else "about:blank"
            return PageObservation(
                observation_id=f"obs_{len(executed)}",
                url=url,
                title="Gmail" if executed else "Blank",
                active_tab_index=0,
                tabs=[],
                elements=[],
                element_count=0,
                text_excerpt=url,
                observation_latency_ms=1.0,
            )

        async def execute_action(self, tab_id: str, action, **kwargs):
            executed.append(action)
            if isinstance(action, NewTabAction):
                raise AssertionError("Must NOT create a second tab when current tab is about:blank!")
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=1.0,
                url_before="about:blank",
                url_after="https://mail.google.com/mail/u/0/#inbox",
                detail="Navigated",
            )

    class _NewTabDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if observation.url == "about:blank":
                return AgentDecision(thought="Open Gmail in new tab", action=NewTabAction(url="https://mail.google.com"))
            return AgentDecision(thought="Done", action=DoneAction(final_answer="Opened Gmail in single tab"))

    loop = AgentLoop(
        adapter=_BlankTabAdapter(),  # type: ignore[arg-type]
        permissions=PermissionEngine(),
        decider=_NewTabDecider(),
    )
    state = TaskState(task_id="tab_once_1", objective="Open Gmail in new tab", assigned_tab_id="ext_tab_1")
    out = await loop.run(state)

    assert out.status == TaskStatus.COMPLETED
    assert len(executed) == 1
    assert isinstance(executed[0], NavigateAction)
    assert out.assigned_tab_id == "ext_tab_1"


async def test_approved_send_click_injects_no_recompose_feedback():
    obs = PageObservation(
        observation_id="obs_send_1",
        url="https://mail.google.com/mail/u/0/#inbox?compose=abc",
        title="Gmail",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e6",
                tag="button",
                text="Send",
                accessible_name="Send",
                bbox=BoundingBox(x=100, y=400, width=80, height=32),
            )
        ],
        element_count=1,
        text_excerpt="Test Email",
        observation_latency_ms=1.0,
    )
    send_clicks = 0
    feedback_seen: list[str | None] = []

    class _SendAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            return obs.model_copy(
                update={
                    "text_excerpt": "Message sent" if send_clicks > 0 else "Test Email",
                    "elements": [] if send_clicks > 0 else obs.elements,
                }
            )

        async def execute_action(self, tab_id: str, action, **kwargs):
            nonlocal send_clicks
            if isinstance(action, ClickAction):
                send_clicks += 1
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=1.0,
                url_before=obs.url,
                url_after="https://mail.google.com/mail/u/0/#inbox",
                detail="Clicked e6",
            )

    class _SendDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            feedback_seen.append(feedback)
            if feedback and "SENSITIVE SEND ACTION ALREADY EXECUTED" in feedback:
                return AgentDecision(thought="Confirmed sent", action=DoneAction(final_answer="Email sent once."))
            return AgentDecision(thought="Send", action=ClickAction(element_id="e6"))

    engine = PermissionEngine()
    loop = AgentLoop(
        adapter=_SendAdapter(),  # type: ignore[arg-type]
        permissions=engine,
        decider=_SendDecider(),
    )
    state = TaskState(task_id="send_once_1", objective="Send the email", assigned_tab_id="t1")
    paused = await loop.run(state)
    assert paused.status == TaskStatus.AWAITING_APPROVAL
    assert paused.pending_approval is not None
    assert send_clicks == 0

    completed = await loop.run(state, approval_token_id=paused.pending_approval.token_id)
    assert completed.status == TaskStatus.COMPLETED
    assert send_clicks == 1
    assert any(fb and "SENSITIVE SEND ACTION ALREADY EXECUTED" in fb for fb in feedback_seen)


def test_empty_body_marked_empty_and_blocks_approval_verification():
    obj = (
        "Open Gmail in a new browser tab. Create an email to vikas@example.com.\n"
        "Subject: DeepDive Test\n"
        "Body: Hello! This is a test email sent using DeepDive.\n"
        "Ask me for approval before sending."
    )
    empty_obs = PageObservation(
        observation_id="obs_empty",
        url="https://mail.google.com/mail/u/0/#inbox?compose=abc",
        title="Gmail",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e1",
                tag="input",
                name="subjectbox",
                value="DeepDive Test",
                bbox=BoundingBox(x=10, y=50, width=300, height=30),
            ),
            ObservedElement(
                element_id="e2",
                tag="div",
                role="textbox",
                accessible_name="Message Body",
                value="",
                bbox=BoundingBox(x=10, y=90, width=400, height=200),
            ),
        ],
        element_count=2,
        text_excerpt="[DIALOG] vikas@example.com DeepDive Test Send [PAGE] Hello! This is a test email sent using DeepDive.",
        observation_latency_ms=1.0,
    )
    prompt = empty_obs.to_compact_prompt_text()
    assert 'value="" [empty]' in prompt

    # Even though the expected body text appears in [PAGE], the actual textbox is EMPTY -> blocked.
    issues = _verify_compose_draft_before_approval(obj, empty_obs)
    assert any("email body editor is empty" in i for i in issues)

    # Wrong body text -> mismatch error.
    wrong_obs = empty_obs.model_copy(
        update={
            "elements": [
                empty_obs.elements[0],
                empty_obs.elements[1].model_copy(update={"value": "Wrong draft text"}),
            ]
        }
    )
    wrong_issues = _verify_compose_draft_before_approval(obj, wrong_obs)
    assert any("email body mismatch" in i for i in wrong_issues)

    # Correct recipient, subject, and body -> passes verification.
    ok_obs = empty_obs.model_copy(
        update={
            "elements": [
                empty_obs.elements[0],
                empty_obs.elements[1].model_copy(update={"value": "Hello! This is a test email sent using DeepDive."}),
            ]
        }
    )
    assert _verify_compose_draft_before_approval(obj, ok_obs) == []


async def test_agent_loop_refuses_approval_when_body_is_empty():
    obj = (
        "Open Gmail and compose an email to vikas@example.com. "
        "Subject: DeepDive Test. "
        "Body: Hello! This is a test email sent using DeepDive. "
        "Ask for my approval before sending."
    )
    step_state = {"body_filled": False}
    feedback_seen: list[str | None] = []

    class _ComposeAdapter:
        is_connected = True
        mode = "mock"

        async def observe(self, tab_id: str, *, include_screenshot: bool = False, annotate_screenshot: bool = True, max_elements: int = 80):
            return PageObservation(
                observation_id=f"obs_{int(step_state['body_filled'])}",
                url="https://mail.google.com/mail/u/0/#inbox?compose=abc",
                title="Gmail",
                active_tab_index=0,
                tabs=[],
                elements=[
                    ObservedElement(
                        element_id="e1",
                        tag="input",
                        name="subjectbox",
                        value="DeepDive Test",
                        bbox=BoundingBox(x=10, y=50, width=300, height=30),
                    ),
                    ObservedElement(
                        element_id="e2",
                        tag="div",
                        role="textbox",
                        accessible_name="Message Body",
                        value="Hello! This is a test email sent using DeepDive." if step_state["body_filled"] else "",
                        bbox=BoundingBox(x=10, y=90, width=400, height=200),
                    ),
                ],
                element_count=2,
                text_excerpt="[DIALOG] vikas@example.com DeepDive Test Send",
                observation_latency_ms=1.0,
            )

        async def execute_action(self, tab_id: str, action, **kwargs):
            if isinstance(action, TypeAction) and action.element_id == "e2":
                step_state["body_filled"] = True
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=1.0,
                url_before="https://mail.google.com/mail/u/0/#inbox?compose=abc",
                url_after="https://mail.google.com/mail/u/0/#inbox?compose=abc",
                detail="Typed",
            )

    class _PrematureApprovalDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            feedback_seen.append(feedback)
            if feedback and "DRAFT VERIFICATION FAILED" in feedback:
                return AgentDecision(
                    thought="Body was empty, typing it now.",
                    action=TypeAction(element_id="e2", text="Hello! This is a test email sent using DeepDive.", clear_first=True),
                )
            return AgentDecision(
                thought="Ask approval",
                action=RequestApprovalAction(
                    summary="To: vikas@example.com Subject: DeepDive Test Body: Hello! This is a test email sent using DeepDive.",
                    target_action={},
                ),
            )

    loop = AgentLoop(
        adapter=_ComposeAdapter(),  # type: ignore[arg-type]
        permissions=PermissionEngine(),
        decider=_PrematureApprovalDecider(),
    )
    state = TaskState(task_id="draft_gate_1", objective=obj, assigned_tab_id="t1")
    paused = await loop.run(state)

    assert paused.status == TaskStatus.AWAITING_APPROVAL
    assert step_state["body_filled"] is True
    assert any(s.permission_rule == "draft_verification_failed" for s in paused.history)
    assert any(fb and "email body editor is empty" in fb for fb in feedback_seen)


def test_extract_email_draft_requirements_strips_trailing_instructions():
    # Exact failing objective from live task 8023379580cf.
    obj_8023 = (
        "Open Gmail in a new tab and compose an email to iamvoyager06@gmail.com.\n\n"
        "Subject: Hello\n\n"
        "Body: Hi! This is a test email sent using DeepDive.\n\n"
        "Verify that all fields are correctly populated, then ask for my approval before sending."
    )
    assert _extract_email_draft_requirements(obj_8023) == {
        "recipient": "iamvoyager06@gmail.com",
        "subject": "Hello",
        "body": "Hi! This is a test email sent using DeepDive.",
    }

    # Exact objective from live task 1215a1dfb10e.
    obj_1215 = (
        "Recipient: iamvoyager06@gmail.com\n"
        "Subject: DeepDive Automation Test\n"
        "Body: Hello! This is a test email.\n\n"
        "Requirements:\n1. Create only one new browser tab."
    )
    assert _extract_email_draft_requirements(obj_1215) == {
        "recipient": "iamvoyager06@gmail.com",
        "subject": "DeepDive Automation Test",
        "body": "Hello! This is a test email.",
    }

    cases = [
        (
            "Compose email to a@b.com. Subject: Test. Body: Hi there. Send it after approval.",
            "Hi there.",
        ),
        (
            "Compose email to a@b.com. Subject: Test. Body: Hi there. Ask for my approval before sending.",
            "Hi there.",
        ),
        (
            "Compose email to a@b.com. Subject: Test. Body: Hi there. Do not send without approval.",
            "Hi there.",
        ),
    ]
    for obj, expected_body in cases:
        reqs = _extract_email_draft_requirements(obj)
        assert reqs["recipient"] == "a@b.com"
        assert reqs["subject"] == "Test"
        assert reqs["body"] == expected_body
