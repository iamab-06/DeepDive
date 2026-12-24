import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.agent.objective import ObjectiveValidator, TaskObjective, extract_objective
from app.agent.provider import ActionDecider
from app.agent.state import PendingApproval, StepRecord, StepTimings, TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver, TaskBrowserContext
from app.browser.actions import (
    AskUserAction,
    BrowserAction,
    DoneAction,
    ExtractAction,
    FailAction,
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
        if e.tag in {"input", "textarea", "select"} or e.range_info is not None:
            key = (e.tag, e.name or e.placeholder, e.accessible_name)
            rval = e.range_info.current_value if e.range_info is not None else None
            state[key] = (e.value, e.selected_value, rval)
    return state


def _selected_dates(obs: PageObservation) -> set[str]:
    return {e.data_date for e in obs.elements if e.data_date and e.aria_selected is True}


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
    if text_changed:
        return True, "Page content updated."
    if visual_changed:
        return True, "Visual canvas/board state updated."
    if count_changed:
        return True, f"UI structure changed ({obs_before.element_count} -> {obs_after.element_count} elements)."
    if action.action in {"wait", "scroll", "press_key", "move_mouse"}:
        return True, f"{action.action} completed without DOM diff."
    return False, "No URL, form value, date selection, or visible text change detected after action."


class AgentLoop:
    """Autonomous browser agent loop:

    OBSERVE -> DECIDE -> CHECK PERMISSIONS & OBJECTIVE -> ACT -> VERIFY -> REPEAT
    """

    def __init__(
        self,
        *,
        session: BrowserSession,
        observer: PageObserver,
        executor: ActionExecutor,
        permissions: PermissionEngine,
        decider: ActionDecider,
        objective_validator: ObjectiveValidator | None = None,
        browser_context: TaskBrowserContext | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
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
                obs_before = self._pending_observation or await self.observer.observe(
                    self.session, target_page=self._target_page()
                )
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

            while len(state.history) < state.max_steps:
                if cancel_event is not None and cancel_event.is_set():
                    state.status = TaskStatus.CANCELLED
                    state.touch()
                    await self._emit("task_cancelled", state)
                    return state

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
                    obs_before = await self.observer.observe(
                        self.session,
                        target_page=self._target_page(),
                        include_screenshot=need_screenshot,
                    )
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
                    need_screenshot = True
                    recovery_feedback = (
                        f"STALL WARNING: You already tried '{action.action}' on this same target/state. "
                        "Do NOT repeat the same action. Inspect the annotated screenshot, verify month/year "
                        "and element context, or choose a different control."
                    )
                elif repeat_count >= 3:
                    state.status = TaskStatus.FAILED
                    state.error = "Loop detected: agent repeated the same action 3 times without progress."
                    state.touch()
                    await self._emit("task_failed", state, error=state.error)
                    return state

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

        # Explicit RequestApprovalAction already approved -> treat as acknowledged
        if isinstance(action, RequestApprovalAction):
            state.consecutive_failures = 0
            return False, obs_before

        # 4. ACT (strictly on the task's assigned page + expected_observation_id)
        exec_result = await self.executor.execute(
            self.session,
            action,
            target_page=self._target_page(),
            expected_observation_id=obs_before.observation_id or None,
            current_observation=obs_before,
            cancel_event=cancel_event,
            requesting_task_id=state.task_id,
        )
        # If a click opened a target="_blank" popup tab, bind this task to that new tab.
        if exec_result.success and exec_result.opened_new_tab and self.browser_context is not None:
            for p in reversed(self.session.pages):
                if p.url == exec_result.url_after and p is not self.browser_context.page:
                    self.session.tab_registry.register(p, owner="agent", task_id=state.task_id)
                    self.browser_context.page = p
                    break
        state.metrics.total_browser_actions += 1
        state.metrics.total_execute_ms = round(state.metrics.total_execute_ms + exec_result.latency_ms, 1)
        state.current_url = exec_result.url_after

        # 5. VERIFY
        verify_start = time.perf_counter()
        obs_after: PageObservation | None = None
        if exec_result.success:
            try:
                is_visual_act = action.action in {"click_at", "drag_between"}
                obs_after = await self.observer.observe(
                    self.session,
                    target_page=self._target_page(),
                    include_screenshot=is_visual_act,
                )
                self._record_obs_metrics(state, obs_after)
                transition_ok, verify_note = _verify_transition(action, obs_before, obs_after)
                verified = transition_ok
                state.consecutive_failures = 0
            except Exception as obs_exc:
                err_msg = str(obs_exc)
                if not self.session.is_connected or "closed" in err_msg.lower() or "disconnected" in err_msg.lower():
                    state.status = TaskStatus.FAILED
                    state.error = err_msg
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
