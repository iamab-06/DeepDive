import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.agent.delta import compute_observation_delta
from app.agent.objective import ObjectiveValidator, TaskObjective, extract_objective
from app.agent.provider import ActionDecider
from app.agent.recovery import FailureKind, diagnose_failure
from app.agent.state import (
    PendingApproval,
    SideEffectRecord,
    SideEffectStatus,
    StepRecord,
    StepTimings,
    TaskState,
    TaskStatus,
)
from app.browser import ActionExecutor, BrowserAdapter, BrowserSession, PageObserver, PlaywrightBrowserAdapter, TaskBrowserContext
from app.browser.actions import (
    AskUserAction,
    BrowserAction,
    ClickAction,
    DoneAction,
    ExtractAction,
    FailAction,
    NavigateAction,
    NewTabAction,
    PageObservation,
    RequestApprovalAction,
)
from app.permissions import PermissionDecisionStatus, PermissionEngine

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _redact_action_for_log(action: BrowserAction, obs: PageObservation) -> dict[str, Any]:
    data = action.model_dump(mode="json")
    if action.action == "type" and hasattr(action, "element_id"):
        el = next((e for e in obs.elements if e.element_id == action.element_id), None)
        if el is not None and el.input_type.lower() == "password":
            data["text"] = "***"
    return data


def _action_signature(action: BrowserAction, page_url: str) -> str:
    payload = action.model_dump(mode="json")
    payload.pop("reason", None)
    raw = json.dumps({"url": page_url, "action": payload}, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _semantic_action_key(action: BrowserAction, obs: PageObservation) -> str:
    """Identify an action semantically even if temporary element IDs shift between observations."""
    target = ""
    if hasattr(action, "element_id") and action.element_id:
        el = next((e for e in obs.elements if e.element_id == action.element_id), None)
        if el is not None:
            target = el.data_date or el.accessible_name or el.text or el.name or el.placeholder or el.tag
        else:
            target = action.element_id
    elif hasattr(action, "url") and action.url:
        target = action.url[:80]
    if hasattr(action, "target_value"):
        target = f"{target}->{action.target_value}"
    elif hasattr(action, "min_value") or hasattr(action, "max_value"):
        target = f"{target}->{getattr(action, 'min_value', None)}..{getattr(action, 'max_value', None)}"
    elif hasattr(action, "start_x"):
        target = f"{action.start_x:.0f},{action.start_y:.0f}->{action.end_x:.0f},{action.end_y:.0f}"
    elif hasattr(action, "x"):
        target = f"{action.x:.0f},{action.y:.0f}"
    raw = f"{obs.url}|{action.action}|{target.strip().lower()[:60]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _has_calendar_ui(obs: PageObservation) -> bool:
    """Detect visual calendar / date-picker UIs so we can auto-enable Set-of-Mark screenshots."""
    if any(e.data_date or e.role == "gridcell" for e in obs.elements):
        return True
    numeric_buttons = sum(1 for e in obs.elements if e.text.isdigit() and 1 <= int(e.text) <= 31)
    return numeric_buttons >= 14


def _form_state_map(obs: PageObservation) -> dict[tuple[str, str, str], tuple[str, str, float | None]]:
    """Key form and slider values by semantic identity, NOT temporary data-deepdive-id."""
    state: dict[tuple[str, str, str], tuple[str, str, float | None]] = {}
    for e in obs.elements:
        if e.tag in {"input", "textarea", "select"} or e.role == "textbox" or e.range_info is not None:
            key = (e.tag, e.name or e.placeholder, e.accessible_name)
            rval = e.range_info.current_value if e.range_info is not None else None
            state[key] = (e.value, e.selected_value, rval)
    return state


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _extract_email_draft_requirements(raw_objective: str) -> dict[str, str]:
    """Extract explicit email compose requirements (to, subject, body) from an objective."""
    obj = raw_objective or ""
    if not any(k in obj.lower() for k in ("email", "mail", "compose", "gmail")):
        return {}
    reqs: dict[str, str] = {}
    email_match = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", obj)
    if email_match:
        reqs["recipient"] = email_match.group(0).strip().rstrip(".,;:!?)")
    subj_match = re.search(
        r"\bsubject\s*:\s*(.+?)(?=\n+\s*(?:body|once|prepare|ask|do not)\b|\.\s+(?:body|once|prepare|ask|do not)\b|\s+body\s*:|$)",
        obj,
        re.IGNORECASE | re.DOTALL,
    )
    if subj_match:
        reqs["subject"] = subj_match.group(1).strip().rstrip(".,;")
    body_match = re.search(
        r"\bbody\s*:\s*(.+?)(?="
        r"\n+\s*(?:(?:once|prepare|ask|verify|check|confirm|ensure|please|do not|don't|never|send\s+(?:it|the\s+email|once)|then\s+(?:ask|send|verify)|after\s+approval|mark\s+the\s+task)\b|requirements?\s*:)"
        r"|\s+(?:once\s+the\s+(?:email|draft)|prepare\s+the\s+(?:email|draft)|ask\s+me\s+for\s+approval|ask\s+for\s+(?:my\s+)?approval|verify\s+that\s+all\s+fields|do\s+not\s+create|do\s+not\s+send|don't\s+send|send\s+it\s+after\s+approval|send\s+only\s+after\s+approval|then\s+ask\s+for\s+(?:my\s+)?approval)\b"
        r"|$)",
        obj,
        re.IGNORECASE | re.DOTALL,
    )
    if body_match:
        reqs["body"] = body_match.group(1).strip()
    return reqs


def _verify_compose_draft_before_approval(
    raw_objective: str,
    obs: PageObservation,
) -> list[str]:
    """Verify actual observed DOM draft fields before requesting Send approval.

    Never trusts the original objective text or model-generated approval summary as evidence.
    """
    reqs = _extract_email_draft_requirements(raw_objective)
    if not reqs:
        return []

    missing: list[str] = []
    # Scope excerpt checks to the active [DIALOG] section when present.
    dialog_excerpt = obs.text_excerpt or ""
    if "[DIALOG]" in dialog_excerpt and "[PAGE]" in dialog_excerpt:
        dialog_excerpt = dialog_excerpt.split("[PAGE]", 1)[0]
    norm_dialog = _normalize_ws(dialog_excerpt)

    all_values = [_normalize_ws(e.value) for e in obs.elements if e.value]
    # Body must come from an actual editable textbox/textarea value, never background text.
    body_values = [
        _normalize_ws(e.value)
        for e in obs.elements
        if (e.role == "textbox" or e.tag == "textarea") and e.value.strip()
    ]

    if "recipient" in reqs:
        rec = reqs["recipient"].lower()
        if rec not in norm_dialog and not any(rec in v for v in all_values):
            missing.append(f"recipient '{reqs['recipient']}' not found in active compose dialog")

    if "subject" in reqs:
        subj = _normalize_ws(reqs["subject"])
        if subj and not any(subj in v for v in all_values) and subj not in norm_dialog:
            missing.append(f"subject '{reqs['subject']}' not found in observed compose fields")

    if "body" in reqs:
        expected_body = _normalize_ws(reqs["body"])
        if not body_values:
            missing.append("email body editor is empty (no observed text in textbox/textarea)")
        elif expected_body and not any(expected_body in bv for bv in body_values):
            actual_preview = body_values[0][:80]
            missing.append(
                f"email body mismatch (observed '{actual_preview}', expected '{reqs['body'][:80]}')"
            )

    return missing


def _selected_dates(obs: PageObservation) -> set[str]:
    return {e.data_date for e in obs.elements if e.data_date and e.aria_selected is True}


def _is_disconnect_error(exc: BaseException | str) -> bool:
    if isinstance(exc, (ConnectionError, BrokenPipeError)):
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "extension is not connected",
            "extension disconnected",
            "browser disconnected",
            "disconnected",
            "connection closed",
            "target page, context or browser has been closed",
        )
    )


def _verify_transition(
    action: BrowserAction,
    obs_before: PageObservation,
    obs_after: PageObservation,
) -> tuple[bool, str]:
    url_changed = obs_after.url != obs_before.url
    forms_changed = _form_state_map(obs_before) != _form_state_map(obs_after)
    dates_before = _selected_dates(obs_before)
    dates_after = _selected_dates(obs_after)
    date_changed = dates_after != dates_before and bool(dates_after)
    text_changed = obs_after.text_excerpt != obs_before.text_excerpt
    count_changed = abs(obs_after.element_count - obs_before.element_count) >= 3
    visual_changed = (
        obs_before.screenshot_hash is not None
        and obs_after.screenshot_hash is not None
        and obs_after.screenshot_hash != obs_before.screenshot_hash
    )

    if url_changed:
        return True, f"URL changed to {obs_after.url}"
    if date_changed:
        return True, f"Selected date updated to {', '.join(sorted(dates_after))}."
    if forms_changed:
        return True, "Form field or dropdown value updated."
    if visual_changed:
        return True, "Visual canvas/board state updated."
    # For coordinate-based visual actions (click_at / drag_between), ignore unrelated
    # background text_excerpt ticks (e.g. live player counters on Lichess) when screenshot
    # hashes exist and did not change.
    is_visual_act = action.action in {"click_at", "drag_between"}
    has_hashes = obs_before.screenshot_hash is not None and obs_after.screenshot_hash is not None
    if text_changed and not (is_visual_act and has_hashes):
        return True, "Page content updated."
    if count_changed:
        return True, f"UI structure changed ({obs_before.element_count} -> {obs_after.element_count} elements)."
    if action.action in {"wait", "scroll", "press_key", "move_mouse"}:
        return True, f"{action.action} completed without DOM diff."
    if is_visual_act and has_hashes and not visual_changed:
        return False, "Screenshot unchanged after visual coordinate action (possible miss or no-op)."
    return False, "No URL, form value, date selection, or visible text change detected after action."


class AgentLoop:
    """Autonomous browser agent loop:

    OBSERVE -> DECIDE -> CHECK PERMISSIONS & OBJECTIVE -> ACT -> VERIFY -> REPEAT
    """

    def __init__(
        self,
        *,
        adapter: BrowserAdapter | None = None,
        session: BrowserSession | None = None,
        observer: PageObserver | None = None,
        executor: ActionExecutor | None = None,
        permissions: PermissionEngine,
        decider: ActionDecider,
        objective_validator: ObjectiveValidator | None = None,
        browser_context: TaskBrowserContext | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
        if adapter is None:
            if session is None:
                raise ValueError("AgentLoop requires either 'adapter' or 'session'.")
            adapter = PlaywrightBrowserAdapter(
                session=session,
                observer=observer or PageObserver(),
                executor=executor or ActionExecutor(),
            )
        self.adapter: BrowserAdapter = adapter
        self.session = session
        self.observer = observer
        self.executor = executor
        self.permissions = permissions
        self.decider = decider
        self.validator = objective_validator or ObjectiveValidator()
        self.browser_context = browser_context
        self._on_event = on_event

        # Held only while paused on a Category B action awaiting human approval.
        self._pending_action: BrowserAction | None = None
        self._pending_observation: PageObservation | None = None

    def _target_page(self):
        if self.browser_context is not None:
            return self.browser_context.get_page()
        return None

    def _resolve_tab_id(self, state: TaskState) -> str | None:
        if self.browser_context is not None:
            return self.browser_context.tab_id
        return state.assigned_tab_id

    async def _observe(
        self,
        state: TaskState,
        *,
        include_screenshot: bool = False,
    ) -> PageObservation:
        tab_id = self._resolve_tab_id(state)
        if tab_id is not None:
            return await self.adapter.observe(
                tab_id,
                include_screenshot=include_screenshot,
            )
        if isinstance(self.adapter, PlaywrightBrowserAdapter):
            return await self.adapter.observer.observe(
                self.adapter.session,
                target_page=self._target_page(),
                include_screenshot=include_screenshot,
            )
        raise RuntimeError(f"Task '{state.task_id}' has no assigned tab_id for adapter '{self.adapter.mode}'.")

    async def _execute_action(
        self,
        state: TaskState,
        action: BrowserAction,
        *,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        tab_id = self._resolve_tab_id(state)
        if isinstance(action, NewTabAction) and action.url and current_observation is not None:
            cur_url = (current_observation.url or "").strip().lower()
            if cur_url in {"", "about:blank", "chrome://newtab", "chrome://newtab/"}:
                # Reuse the freshly allocated blank task tab instead of creating a second tab.
                from app.browser.actions import NavigateAction

                nav_action = NavigateAction(url=action.url, reason=action.reason)
                if tab_id is not None:
                    return await self.adapter.execute_action(
                        tab_id,
                        nav_action,
                        expected_observation_id=expected_observation_id,
                        current_observation=current_observation,
                        cancel_event=cancel_event,
                        task_id=state.task_id,
                    )
                if self.browser_context is not None:
                    return await self.executor.execute(
                        self.browser_context.session,
                        nav_action,
                        target_page=self.browser_context.page,
                        expected_observation_id=expected_observation_id,
                        requesting_task_id=state.task_id,
                    )
        if tab_id is not None:
            return await self.adapter.execute_action(
                tab_id,
                action,
                expected_observation_id=expected_observation_id,
                current_observation=current_observation,
                cancel_event=cancel_event,
                task_id=state.task_id,
            )
        if isinstance(self.adapter, PlaywrightBrowserAdapter):
            return await self.adapter.executor.execute(
                self.adapter.session,
                action,
                target_page=self._target_page(),
                expected_observation_id=expected_observation_id,
                current_observation=current_observation,
                cancel_event=cancel_event,
                requesting_task_id=state.task_id,
            )
        raise RuntimeError(f"Task '{state.task_id}' has no assigned tab_id for adapter '{self.adapter.mode}'.")

    async def _emit(self, event_type: str, state: TaskState, **extra: Any) -> None:
        if self._on_event is None:
            return
        payload: dict[str, Any] = {
            "event": event_type,
            "task_id": state.task_id,
            "status": state.status.value,
            "step": len(state.history),
            "current_url": state.current_url,
            **extra,
        }
        await self._on_event(payload)

    def _record_obs_metrics(self, state: TaskState, obs: PageObservation) -> None:
        state.metrics.total_observe_ms = round(state.metrics.total_observe_ms + obs.observation_latency_ms, 1)
        if obs.overlay_latency_ms is not None:
            state.metrics.total_overlay_ms = round(state.metrics.total_overlay_ms + obs.overlay_latency_ms, 1)
        if obs.screenshot_latency_ms is not None:
            state.metrics.total_screenshot_ms = round(state.metrics.total_screenshot_ms + obs.screenshot_latency_ms, 1)
            state.metrics.total_screenshots += 1

    async def run(
        self,
        state: TaskState,
        *,
        cancel_event: asyncio.Event | None = None,
        approval_token_id: str | None = None,
        user_response: str | None = None,
        instruction_queue: asyncio.Queue[str] | None = None,
    ) -> TaskState:
        started_at = time.perf_counter()
        state.status = TaskStatus.RUNNING
        state.pending_user_question = None

        # Preserve structured TaskObjective throughout the entire task lifecycle.
        if state.objective_spec is None:
            objective = extract_objective(state.objective)
            state.objective_spec = objective.model_dump(mode="json")
        else:
            objective = TaskObjective.model_validate(state.objective_spec)

        state.touch()
        await self._emit("task_started", state, objective=state.objective, objective_spec=state.objective_spec)

        need_screenshot = False
        recovery_feedback: str | None = (
            f"User responded / resumed: {user_response}" if user_response else None
        )
        next_token_id = approval_token_id
        cached_obs: PageObservation | None = None

        try:
            # If resuming an approved Category B action, execute it first under the exact token.
            if self._pending_action is not None and next_token_id is not None:
                action = self._pending_action
                obs_before = self._pending_observation or await self._observe(state)
                self._pending_action = None
                self._pending_observation = None
                state.pending_approval = None

                completed, cached_obs = await self._execute_checked_step(
                    state=state,
                    objective=objective,
                    thought="Executing user-approved sensitive action.",
                    action=action,
                    obs_before=obs_before,
                    decide_ms=0.0,
                    observe_ms=0.0,
                    cancel_event=cancel_event,
                    approval_token_id=next_token_id,
                )
                next_token_id = None
                if completed:
                    return state
                if isinstance(action, RequestApprovalAction):
                    recovery_feedback = (
                        f'USER APPROVED your previous request_approval: "{action.summary}". '
                        "Do NOT call request_approval again for this same action or draft. "
                        "If the objective asked you to execute the action after approval, proceed with it now "
                        "(do not modify already-verified fields). If the objective only asked to prepare the "
                        "draft and get approval without sending, return action_type='done' with the summary."
                    )
                elif isinstance(action, ClickAction):
                    el = next((e for e in obs_before.elements if e.element_id == action.element_id), None)
                    label = " ".join(filter(None, [el.accessible_name, el.text, el.name] if el else [])).lower()
                    if "send" in label or "submit" in label:
                        recovery_feedback = (
                            "SENSITIVE SEND ACTION ALREADY EXECUTED after user approval. "
                            "Do NOT click 'Compose' or 'Send' again and do NOT recreate the draft. "
                            "Check the observation for confirmation (e.g. 'Sending...', 'Message sent', or closed compose dialog). "
                            "If confirmation is visible or sending is in progress, return action_type='done' now."
                        )

            while len(state.history) < state.max_steps:
                if cancel_event is not None and cancel_event.is_set():
                    state.status = TaskStatus.CANCELLED
                    state.touch()
                    await self._emit("task_cancelled", state)
                    return state

                # Drain any queued follow-up instructions at this safe boundary (between actions).
                if instruction_queue is not None:
                    new_instructions: list[str] = []
                    while True:
                        try:
                            new_instructions.append(instruction_queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break
                    if new_instructions:
                        joined = "; ".join(i.strip() for i in new_instructions if i.strip())
                        if joined:
                            note = f"FOLLOW-UP USER INSTRUCTION(S): {joined}"
                            recovery_feedback = f"{recovery_feedback}\n{note}" if recovery_feedback else note
                            existing_ctx = state.context_summary or ""
                            state.context_summary = (
                                f"{existing_ctx}\n{note}".strip()
                            )[-2000:]
                            state.touch()
                            await self._emit("instruction_received", state, instructions=new_instructions)

                # 1. OBSERVE (reuse previous post-action observation when safe to save latency;
                # auto-enable annotated Set-of-Mark screenshots on visual calendar/date-picker UIs).
                reused = False
                if cached_obs is not None and (_has_calendar_ui(cached_obs) or bool(cached_obs.visual_regions)):
                    need_screenshot = True
                if cached_obs is not None and not need_screenshot:
                    obs_before = cached_obs
                    observe_ms = 0.0
                    reused = True
                    state.metrics.reused_observations += 1
                else:
                    try:
                        obs_before = await self._observe(
                            state,
                            include_screenshot=need_screenshot,
                        )
                    except Exception as obs_exc:
                        if not self.adapter.is_connected or _is_disconnect_error(obs_exc):
                            state.status = TaskStatus.INTERRUPTED
                            state.error = f"Disconnected during observation: {obs_exc}"
                            state.touch()
                            await self._emit("task_interrupted", state, error=state.error)
                            return state
                        raise
                    observe_ms = obs_before.observation_latency_ms
                    self._record_obs_metrics(state, obs_before)
                cached_obs = None

                state.current_url = obs_before.url
                await self._emit(
                    "observed",
                    state,
                    url=obs_before.url,
                    observation_id=obs_before.observation_id,
                    element_count=obs_before.element_count,
                    observe_ms=observe_ms,
                    overlay_ms=obs_before.overlay_latency_ms,
                    screenshot_ms=obs_before.screenshot_latency_ms,
                    screenshot=bool(obs_before.screenshot_b64),
                    reused=reused,
                )

                if cancel_event is not None and cancel_event.is_set():
                    state.status = TaskStatus.CANCELLED
                    state.touch()
                    await self._emit("task_cancelled", state)
                    return state

                # 2. DECIDE
                decide_start = time.perf_counter()
                try:
                    decision = await self.decider.decide(
                        state=state,
                        observation=obs_before,
                        feedback=recovery_feedback,
                    )
                except Exception as exc:
                    decide_ms = round((time.perf_counter() - decide_start) * 1000, 1)
                    state.consecutive_failures += 1
                    state.metrics.total_retries += 1
                    state.metrics.total_decide_ms = round(state.metrics.total_decide_ms + decide_ms, 1)
                    recovery_feedback = f"Model error: {exc}. Return a valid structured action."
                    step = StepRecord(
                        step_number=len(state.history) + 1,
                        url_before=obs_before.url,
                        error=str(exc),
                        timings=StepTimings(
                            observe_ms=observe_ms,
                            overlay_ms=obs_before.overlay_latency_ms or 0.0,
                            screenshot_ms=obs_before.screenshot_latency_ms or 0.0,
                            decide_ms=decide_ms,
                        ),
                    )
                    state.history.append(step)
                    state.metrics.total_steps = len(state.history)
                    state.touch()
                    await self._emit("step_error", state, error=str(exc))
                    if state.consecutive_failures >= state.max_consecutive_failures:
                        state.status = TaskStatus.FAILED
                        state.error = f"Exceeded max consecutive failures: {exc}"
                        await self._emit("task_failed", state, error=state.error)
                        return state
                    continue

                decide_ms = decision.latency_ms or round((time.perf_counter() - decide_start) * 1000, 1)
                state.metrics.total_model_calls += 1
                state.metrics.total_decide_ms = round(state.metrics.total_decide_ms + decide_ms, 1)
                state.metrics.total_tokens += decision.total_tokens
                need_screenshot = decision.request_screenshot_next
                recovery_feedback = None

                action = decision.action

                # Terminal / control actions handled before browser execution
                if isinstance(action, DoneAction):
                    val = self.validator.validate_completion(
                        objective,
                        current_url=obs_before.url,
                        final_answer=action.final_answer,
                        extracted_items=action.extracted_items or state.extracted_items,
                        text_excerpt=obs_before.text_excerpt,
                    )
                    if not val.satisfied:
                        mismatch_msg = "; ".join(val.mismatches)
                        state.consecutive_failures += 1
                        recovery_feedback = (
                            f"OBJECTIVE VALIDATION FAILED — cannot complete yet: {mismatch_msg}. "
                            "Fix the search/filters or gather the exact matching results before returning done."
                        )
                        state.history.append(
                            StepRecord(
                                step_number=len(state.history) + 1,
                                url_before=obs_before.url,
                                url_after=obs_before.url,
                                thought=decision.thought,
                                action=action.model_dump(mode="json"),
                                permission_category="A",
                                permission_status="allow",
                                execution_success=False,
                                transition_occurred=False,
                                verified=False,
                                error=f"Objective mismatch: {mismatch_msg}",
                                objective_check_note=mismatch_msg,
                                timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                            )
                        )
                        state.metrics.total_steps = len(state.history)
                        state.touch()
                        await self._emit("step_error", state, error=f"Objective mismatch: {mismatch_msg}")
                        if state.consecutive_failures >= state.max_consecutive_failures:
                            state.status = TaskStatus.FAILED
                            state.error = f"Objective validation failed: {mismatch_msg}"
                            await self._emit("task_failed", state, error=state.error)
                            return state
                        cached_obs = obs_before
                        continue

                    state.history.append(
                        StepRecord(
                            step_number=len(state.history) + 1,
                            url_before=obs_before.url,
                            url_after=obs_before.url,
                            thought=decision.thought,
                            action=action.model_dump(mode="json"),
                            permission_category="A",
                            permission_status="allow",
                            execution_success=True,
                            transition_occurred=False,
                            verified=True,
                            verification_note="Task completed and validated against objective.",
                            objective_check_note="; ".join(val.matched) or "Objective satisfied.",
                            timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                        )
                    )
                    state.metrics.total_steps = len(state.history)
                    state.final_answer = action.final_answer
                    state.extracted_items = action.extracted_items or state.extracted_items
                    state.status = TaskStatus.COMPLETED
                    state.touch()
                    await self._emit("task_completed", state, final_answer=state.final_answer)
                    return state

                if isinstance(action, FailAction):
                    state.status = TaskStatus.FAILED
                    state.error = action.reason
                    state.touch()
                    await self._emit("task_failed", state, error=state.error)
                    return state

                if isinstance(action, AskUserAction):
                    state.status = TaskStatus.AWAITING_USER
                    state.pending_user_question = action.question
                    state.touch()
                    await self._emit("awaiting_user", state, question=action.question)
                    return state

                if isinstance(action, ExtractAction):
                    state.extracted_items.append({"summary": action.summary, "data": action.data})
                    state.history.append(
                        StepRecord(
                            step_number=len(state.history) + 1,
                            url_before=obs_before.url,
                            url_after=obs_before.url,
                            thought=decision.thought,
                            action=action.model_dump(mode="json"),
                            permission_category="A",
                            permission_status="allow",
                            execution_success=True,
                            transition_occurred=False,
                            verified=True,
                            verification_note="Information extracted.",
                            timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                        )
                    )
                    state.metrics.total_steps = len(state.history)
                    state.consecutive_failures = 0
                    state.touch()
                    await self._emit("step_completed", state, action="extract", summary=action.summary)
                    cached_obs = obs_before
                    continue

                # Objective constraint check on action parameters (e.g. wrong date in URL!)
                obj_action_check = self.validator.validate_action(objective, action, obs_before)
                if not obj_action_check.satisfied:
                    mismatch_msg = "; ".join(obj_action_check.mismatches)
                    state.consecutive_failures += 1
                    recovery_feedback = (
                        f"OBJECTIVE CONSTRAINT VIOLATION: {mismatch_msg} "
                        "Do NOT alter the user's requested date, origin, or destination."
                    )
                    state.history.append(
                        StepRecord(
                            step_number=len(state.history) + 1,
                            url_before=obs_before.url,
                            url_after=obs_before.url,
                            thought=decision.thought,
                            action=action.model_dump(mode="json"),
                            permission_category="A",
                            permission_status="block",
                            permission_rule="objective_constraint_mismatch",
                            permission_reason=mismatch_msg,
                            execution_success=False,
                            transition_occurred=False,
                            verified=False,
                            error=mismatch_msg,
                            objective_check_note=mismatch_msg,
                            timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                        )
                    )
                    state.metrics.total_steps = len(state.history)
                    state.touch()
                    await self._emit("action_blocked", state, rule_id="objective_constraint_mismatch", reason=mismatch_msg)
                    if state.consecutive_failures >= state.max_consecutive_failures:
                        state.status = TaskStatus.FAILED
                        state.error = mismatch_msg
                        await self._emit("task_failed", state, error=state.error)
                        return state
                    cached_obs = obs_before
                    continue

                # Loop detection: check both exact ID signature AND semantic action key
                # (catches oscillation even when temporary element IDs shift between renders).
                sig = _action_signature(action, obs_before.url)
                sem_sig = _semantic_action_key(action, obs_before)
                state.recent_action_signatures.append(sig)
                state.recent_action_signatures.append(f"sem:{sem_sig}")
                state.recent_action_signatures = state.recent_action_signatures[-16:]
                exact_repeats = state.recent_action_signatures.count(sig)
                sem_repeats = state.recent_action_signatures.count(f"sem:{sem_sig}")
                repeat_count = max(exact_repeats, sem_repeats)
                if repeat_count == 2:
                    diag = diagnose_failure(
                        action=action.model_dump(mode="json"),
                        observation_id=obs_before.observation_id,
                        repeat_count=repeat_count,
                    )
                    need_screenshot = diag.needs_screenshot
                    recovery_feedback = diag.feedback
                elif repeat_count >= 3:
                    state.status = TaskStatus.FAILED
                    state.error = "Loop detected: agent repeated the same action 3 times without progress."
                    state.touch()
                    await self._emit("task_failed", state, error=state.error)
                    return state

                # Pre-approval draft verification: never request Send approval or click Send
                # while required observed compose fields (recipient, subject, body) are empty/mismatched.
                is_send_click = False
                if isinstance(action, ClickAction):
                    _el = next((e for e in obs_before.elements if e.element_id == action.element_id), None)
                    _lbl = " ".join(
                        filter(None, [_el.accessible_name, _el.text, _el.name] if _el else [])
                    ).lower()
                    is_send_click = "send" in _lbl or "submit" in _lbl

                if isinstance(action, RequestApprovalAction) or is_send_click:
                    draft_issues = _verify_compose_draft_before_approval(objective.raw_objective, obs_before)
                    if draft_issues:
                        issue_msg = "; ".join(draft_issues)
                        state.consecutive_failures += 1
                        recovery_feedback = (
                            f"DRAFT VERIFICATION FAILED — do NOT request approval or click Send yet: {issue_msg}. "
                            "Do not trust intended content from the objective. Inspect the actual [empty] fields "
                            "in the observation, type the missing/incorrect content into the right editable field, "
                            "and verify it appears in the next observation before asking for approval."
                        )
                        state.history.append(
                            StepRecord(
                                step_number=len(state.history) + 1,
                                url_before=obs_before.url,
                                url_after=obs_before.url,
                                thought=decision.thought,
                                action=action.model_dump(mode="json"),
                                permission_category="B",
                                permission_status="block",
                                permission_rule="draft_verification_failed",
                                permission_reason=issue_msg,
                                execution_success=False,
                                transition_occurred=False,
                                verified=False,
                                error=f"Draft verification failed: {issue_msg}",
                                objective_check_note=issue_msg,
                                timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                            )
                        )
                        state.metrics.total_steps = len(state.history)
                        state.touch()
                        await self._emit(
                            "step_error",
                            state,
                            error=f"Draft verification failed: {issue_msg}",
                        )
                        if state.consecutive_failures >= state.max_consecutive_failures:
                            state.status = TaskStatus.FAILED
                            state.error = f"Draft verification failed: {issue_msg}"
                            await self._emit("task_failed", state, error=state.error)
                            return state
                        cached_obs = None
                        continue

                # 3–5. CHECK PERMISSIONS -> ACT -> VERIFY
                paused_or_done, cached_obs = await self._execute_checked_step(
                    state=state,
                    objective=objective,
                    thought=decision.thought,
                    action=action,
                    obs_before=obs_before,
                    decide_ms=decide_ms,
                    observe_ms=observe_ms,
                    cancel_event=cancel_event,
                )
                if paused_or_done:
                    return state
                if state.history and state.history[-1].error and state.history[-1].execution_success is False:
                    last_step = state.history[-1]
                    diag = diagnose_failure(
                        action=last_step.action,
                        error=last_step.error,
                        verification_note=last_step.verification_note,
                        permission_rule=last_step.permission_rule,
                        observation_id=obs_before.observation_id,
                    )
                    if diag.kind in {
                        FailureKind.STALE_ELEMENT,
                        FailureKind.OBSERVATION_STALE,
                        FailureKind.WRONG_TARGET,
                        FailureKind.UNVERIFIED_SIDE_EFFECT,
                    }:
                        last_step.failure_kind = diag.kind.value
                        need_screenshot = diag.needs_screenshot
                        cached_obs = None
                        recovery_feedback = diag.feedback

            # Hit max_steps
            state.status = TaskStatus.FAILED
            state.error = f"Reached max_steps limit ({state.max_steps})."
            state.touch()
            await self._emit("task_failed", state, error=state.error)
            return state
        finally:
            elapsed = round((time.perf_counter() - started_at) * 1000, 1)
            state.metrics.total_duration_ms = round(state.metrics.total_duration_ms + elapsed, 1)
            state.touch()

    async def _execute_checked_step(
        self,
        *,
        state: TaskState,
        objective: TaskObjective,
        thought: str,
        action: BrowserAction,
        obs_before: PageObservation,
        decide_ms: float,
        observe_ms: float,
        cancel_event: asyncio.Event | None = None,
        approval_token_id: str | None = None,
    ) -> tuple[bool, PageObservation | None]:
        """Return (should_stop_or_pause, post_action_observation_for_reuse)."""
        # 3. CHECK PERMISSIONS (never bypassed)
        perm = self.permissions.evaluate(
            action,
            observation=obs_before,
            task_id=state.task_id,
            approval_token_id=approval_token_id,
        )

        if perm.status == PermissionDecisionStatus.REQUIRE_APPROVAL:
            token = self.permissions.approvals.issue(
                task_id=state.task_id,
                action=action,
                action_summary=perm.reason,
                page_url=obs_before.url,
            )
            self._pending_action = action
            self._pending_observation = obs_before
            state.pending_approval = PendingApproval(
                token_id=token.token_id,
                action=action.model_dump(mode="json"),
                reason=perm.reason,
                rule_id=perm.rule_id,
                payload_hash=perm.payload_hash,
                page_url=obs_before.url,
            )
            state.status = TaskStatus.AWAITING_APPROVAL
            state.history.append(
                StepRecord(
                    step_number=len(state.history) + 1,
                    url_before=obs_before.url,
                    url_after=obs_before.url,
                    thought=thought,
                    action=action.model_dump(mode="json"),
                    permission_category=perm.category.value,
                    permission_status=perm.status.value,
                    permission_rule=perm.rule_id,
                    permission_reason=perm.reason,
                    execution_success=None,
                    timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                )
            )
            state.metrics.total_steps = len(state.history)
            state.touch()
            await self._emit(
                "awaiting_approval",
                state,
                approval=state.pending_approval.model_dump(mode="json"),
            )
            return True, None

        if perm.status == PermissionDecisionStatus.BLOCK:
            state.consecutive_failures += 1
            state.history.append(
                StepRecord(
                    step_number=len(state.history) + 1,
                    url_before=obs_before.url,
                    url_after=obs_before.url,
                    thought=thought,
                    action=action.model_dump(mode="json"),
                    permission_category=perm.category.value,
                    permission_status=perm.status.value,
                    permission_rule=perm.rule_id,
                    permission_reason=perm.reason,
                    execution_success=False,
                    transition_occurred=False,
                    verified=False,
                    error=f"Blocked by permission engine: {perm.reason}",
                    timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                )
            )
            state.metrics.total_steps = len(state.history)
            state.touch()
            await self._emit(
                "action_blocked",
                state,
                rule_id=perm.rule_id,
                reason=perm.reason,
            )
            if state.consecutive_failures >= state.max_consecutive_failures:
                state.status = TaskStatus.FAILED
                state.error = f"Repeatedly blocked by permission engine: {perm.reason}"
                await self._emit("task_failed", state, error=state.error)
                return True, None
            return False, obs_before

        # Explicit RequestApprovalAction already approved -> record acknowledgment so model doesn't loop.
        if isinstance(action, RequestApprovalAction):
            state.consecutive_failures = 0
            ack_step = StepRecord(
                step_number=len(state.history) + 1,
                url_before=obs_before.url,
                url_after=obs_before.url,
                thought=thought,
                action=_redact_action_for_log(action, obs_before),
                permission_category=perm.category.value,
                permission_status=perm.status.value,
                permission_rule=perm.rule_id,
                permission_reason=perm.reason,
                execution_success=True,
                execution_detail=f"User approved request: {action.summary}",
                transition_occurred=True,
                verified=True,
                verification_note="Explicit approval granted by user. Proceed without re-requesting approval.",
                timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
            )
            state.history.append(ack_step)
            state.metrics.total_steps = len(state.history)
            state.touch()
            await self._emit(
                "step_completed",
                state,
                step_record=ack_step.model_dump(mode="json"),
            )
            return False, obs_before

        # Crash-safe side-effect ledger: record sensitive Category B actions BEFORE dispatch
        # so reconnects/restarts never lose track of an already-dispatched external action.
        side_effect_entry: SideEffectRecord | None = None
        if perm.category.value == "B" and not isinstance(action, RequestApprovalAction):
            target_label = ""
            if hasattr(action, "element_id") and action.element_id:
                _el = next((e for e in obs_before.elements if e.element_id == action.element_id), None)
                target_label = (_el.accessible_name or _el.text or _el.name or action.element_id) if _el else action.element_id
            side_effect_entry = SideEffectRecord(
                step_number=len(state.history) + 1,
                action_name=action.action,
                target_label=target_label[:60],
                page_url=obs_before.url,
                payload_hash=perm.payload_hash,
                status=SideEffectStatus.DISPATCHED,
            )
            state.executed_side_effects.append(side_effect_entry)
            state.touch()

        # 4. ACT (strictly on the task's assigned tab + expected_observation_id via BrowserAdapter)
        try:
            exec_result = await self._execute_action(
                state,
                action,
                expected_observation_id=obs_before.observation_id or None,
                current_observation=obs_before,
                cancel_event=cancel_event,
            )
        except Exception as act_exc:
            if not self.adapter.is_connected or _is_disconnect_error(act_exc):
                if side_effect_entry is not None:
                    side_effect_entry.status = SideEffectStatus.UNCERTAIN
                    side_effect_entry.confirmation_evidence = "Connection lost mid-action; outcome uncertain."
                err_msg = f"Disconnected during '{action.action}' (execution outcome uncertain; not retried): {act_exc}"
                state.history.append(
                    StepRecord(
                        step_number=len(state.history) + 1,
                        url_before=obs_before.url,
                        url_after=obs_before.url,
                        thought=thought,
                        action=_redact_action_for_log(action, obs_before),
                        permission_category=perm.category.value,
                        permission_status=perm.status.value,
                        permission_rule=perm.rule_id,
                        permission_reason=perm.reason,
                        execution_success=None,
                        error=err_msg,
                        transition_occurred=None,
                        verified=False,
                        verification_note="Connection lost mid-action; outcome uncertain.",
                        timings=StepTimings(observe_ms=observe_ms, decide_ms=decide_ms),
                    )
                )
                state.metrics.total_steps = len(state.history)
                state.status = TaskStatus.INTERRUPTED
                state.error = err_msg
                state.touch()
                await self._emit("task_interrupted", state, error=state.error)
                return True, None
            raise
        # Synchronously rebind to a newly opened tab BEFORE post-action verification
        # so the agent observes the new tab immediately instead of re-observing the old
        # portal tab and creating duplicate tabs.
        if (
            exec_result.success
            and exec_result.opened_new_tab
            and exec_result.new_tab_id
            and not isinstance(self.adapter, PlaywrightBrowserAdapter)
        ):
            state.assigned_tab_id = exec_result.new_tab_id
            state.current_url = exec_result.url_after
            state.touch()

        # If a click opened a target="_blank" popup tab under Playwright, rebind atomically.
        if (
            exec_result.success
            and exec_result.opened_new_tab
            and self.browser_context is not None
            and isinstance(self.adapter, PlaywrightBrowserAdapter)
        ):
            pw_session = self.adapter.session
            old_tab_id = self.browser_context.tab_id
            old_page = self.browser_context.page
            candidate = None
            for p in reversed(pw_session.pages):
                if p is old_page or p.is_closed():
                    continue
                rec = pw_session.tab_registry.get_by_page(p)
                if rec is not None and rec.assigned_task_id == state.task_id and p.url == exec_result.url_after:
                    candidate = p
                    break
                if rec is None and p.url == exec_result.url_after:
                    candidate = p
                    break
            if candidate is not None:
                try:
                    new_rec = pw_session.tab_registry.reassign_task_tab(
                        old_tab_id, candidate, state.task_id
                    )
                    self.browser_context.update_page(new_rec.tab_id, candidate, new_rec.lock)
                    state.assigned_tab_id = new_rec.tab_id
                    state.touch()
                except (RuntimeError, PermissionError):
                    pass
        state.metrics.total_browser_actions += 1
        state.metrics.total_execute_ms = round(state.metrics.total_execute_ms + exec_result.latency_ms, 1)
        state.current_url = exec_result.url_after

        # 5. VERIFY
        verify_start = time.perf_counter()
        obs_after: PageObservation | None = None
        delta_summary = ""
        if exec_result.success:
            try:
                is_visual_act = action.action in {"click_at", "drag_between"}
                obs_after = await self._observe(
                    state,
                    include_screenshot=is_visual_act,
                )
                self._record_obs_metrics(state, obs_after)
                delta = compute_observation_delta(obs_before, obs_after)
                delta_summary = delta.summary
                transition_ok, verify_note = _verify_transition(action, obs_before, obs_after)
                verified = transition_ok
                if side_effect_entry is not None:
                    if transition_ok:
                        side_effect_entry.status = SideEffectStatus.CONFIRMED
                        side_effect_entry.confirmation_evidence = (delta_summary or verify_note)[:160]
                    else:
                        side_effect_entry.status = SideEffectStatus.UNCERTAIN
                        side_effect_entry.confirmation_evidence = verify_note[:160]
                state.consecutive_failures = 0
            except Exception as obs_exc:
                err_msg = str(obs_exc)
                if not self.adapter.is_connected or _is_disconnect_error(obs_exc):
                    if side_effect_entry is not None:
                        side_effect_entry.status = SideEffectStatus.UNCERTAIN
                        side_effect_entry.confirmation_evidence = "Post-action verification interrupted by disconnect."
                    state.history.append(
                        StepRecord(
                            step_number=len(state.history) + 1,
                            url_before=exec_result.url_before,
                            url_after=exec_result.url_after,
                            thought=thought,
                            action=_redact_action_for_log(action, obs_before),
                            permission_category=perm.category.value,
                            permission_status=perm.status.value,
                            permission_rule=perm.rule_id,
                            permission_reason=perm.reason,
                            execution_success=True,
                            execution_detail=exec_result.detail,
                            error=f"Disconnected during post-action verification: {err_msg}",
                            transition_occurred=None,
                            verified=False,
                            verification_note="Action executed, but verification was interrupted by disconnection.",
                            timings=StepTimings(
                                observe_ms=observe_ms,
                                decide_ms=decide_ms,
                                execute_ms=exec_result.latency_ms,
                            ),
                        )
                    )
                    state.metrics.total_steps = len(state.history)
                    state.status = TaskStatus.INTERRUPTED
                    state.error = f"Disconnected during post-action verification: {err_msg}"
                    state.touch()
                    await self._emit("task_interrupted", state, error=state.error)
                    return True, None
                if "closed" in err_msg.lower():
                    state.status = TaskStatus.FAILED
                    state.error = err_msg
                    state.touch()
                    await self._emit("task_failed", state, error=state.error)
                    return True, None
                # Action itself succeeded, but page is still transitioning: do not repeat click.
                transition_ok = exec_result.url_after != exec_result.url_before
                verified = transition_ok
                verify_note = f"Post-action observation deferred during navigation: {err_msg[:120]}"
                state.consecutive_failures = 0
        else:
            transition_ok = False
            verified = False
            verify_note = f"Action failed: {exec_result.error}"
            if side_effect_entry is not None:
                side_effect_entry.status = SideEffectStatus.FAILED
                side_effect_entry.confirmation_evidence = str(exec_result.error or "Execution failed.")[:160]
            state.consecutive_failures += 1
            state.metrics.total_retries += 1
        verify_ms = round((time.perf_counter() - verify_start) * 1000, 1)

        step = StepRecord(
            step_number=len(state.history) + 1,
            url_before=exec_result.url_before,
            url_after=exec_result.url_after,
            thought=thought,
            action=_redact_action_for_log(action, obs_before),
            permission_category=perm.category.value,
            permission_status=perm.status.value,
            permission_rule=perm.rule_id,
            permission_reason=perm.reason,
            execution_success=exec_result.success,
            execution_detail=exec_result.detail,
            error=exec_result.error,
            transition_occurred=transition_ok,
            verified=verified,
            verification_note=verify_note,
            delta_summary=delta_summary,
            timings=StepTimings(
                observe_ms=observe_ms,
                overlay_ms=obs_before.overlay_latency_ms or 0.0,
                screenshot_ms=obs_before.screenshot_latency_ms or 0.0,
                decide_ms=decide_ms,
                execute_ms=exec_result.latency_ms,
                verify_ms=verify_ms,
            ),
        )
        state.history.append(step)
        state.metrics.total_steps = len(state.history)
        state.touch()

        await self._emit(
            "step_completed" if exec_result.success else "step_error",
            state,
            step_record=step.model_dump(mode="json"),
        )

        if state.consecutive_failures >= state.max_consecutive_failures:
            state.status = TaskStatus.FAILED
            state.error = f"Exceeded max consecutive failures: {exec_result.error}"
            await self._emit("task_failed", state, error=state.error)
            return True, None
        # Only reuse obs_after when the action succeeded and produced a verified transition.
        # On failure or no-op, force a fresh observation next step so we never act on stale UI.
        reusable_obs = obs_after if (exec_result.success and transition_ok) else None
        return False, reusable_obs
