import re
from datetime import datetime

from app.browser.actions import (
    AdjustSliderAction,
    AskUserAction,
    BrowserAction,
    ClickAction,
    ClickAtAction,
    CloseTabAction,
    DoneAction,
    DragBetweenAction,
    ExtractAction,
    FailAction,
    MoveMouseAction,
    NavigateAction,
    NewTabAction,
    ObservedElement,
    PageObservation,
    PressKeyAction,
    RequestApprovalAction,
    ScrollAction,
    SelectOptionAction,
    SetRangeAction,
    SwitchTabAction,
    TypeAction,
    WaitAction,
)
from app.permissions.approvals import ApprovalStore, compute_action_hash
from app.permissions.models import (
    PermissionAuditEntry,
    PermissionCategory,
    PermissionDecision,
    PermissionDecisionStatus,
    PermissionPolicy,
)
from app.permissions.url_validator import validate_url

_ELEMENT_ID_RE = re.compile(r"^e\d+$")


def _find_element(observation: PageObservation | None, element_id: str) -> ObservedElement | None:
    if observation is None:
        return None
    for el in observation.elements:
        if el.element_id == element_id:
            return el
    return None


def _element_at_point(observation: PageObservation | None, x: float, y: float) -> ObservedElement | None:
    if observation is None:
        return None
    for el in observation.elements:
        b = el.bbox
        if b.x <= x <= b.x + b.width and b.y <= y <= b.y + b.height:
            return el
    return None


def _match_sensitive_keyword(text: str, keywords: list[str]) -> str | None:
    # Treat underscores and hyphens as word separators so identifiers like
    # `confirm_order` or `submit-form` match cleanly.
    normalized = f" {re.sub(r'[_-]+', ' ', text.lower()).strip()} "
    for kw in keywords:
        kw_norm = kw.lower().strip()
        if not kw_norm:
            continue
        pattern = r"\b" + re.escape(kw_norm) + r"\b"
        if re.search(pattern, normalized):
            return kw
    return None


class PermissionEngine:
    """Independent, deterministic permission engine for DEEPDIVE.

    This class never calls an LLM and never trusts an LLM's self-reported
    safety claims or `reason` strings. Every browser action must be evaluated
    here before ActionExecutor may run it.
    """

    def __init__(
        self,
        policy: PermissionPolicy | None = None,
        approval_store: ApprovalStore | None = None,
    ) -> None:
        self.policy = policy or PermissionPolicy()
        self.approvals = approval_store or ApprovalStore(
            default_ttl_seconds=self.policy.approval_ttl_seconds
        )
        self.audit_log: list[PermissionAuditEntry] = []

    def evaluate(
        self,
        action: BrowserAction,
        *,
        observation: PageObservation | None = None,
        task_id: str | None = None,
        approval_token_id: str | None = None,
        now: datetime | None = None,
    ) -> PermissionDecision:
        page_url = observation.url if observation is not None else None
        payload_hash = compute_action_hash(action, page_url)

        decision = self._evaluate_raw(action, observation, payload_hash)

        # Category B can proceed ONLY with a valid, unexpired, unused, payload-bound token.
        if (
            decision.status == PermissionDecisionStatus.REQUIRE_APPROVAL
            and approval_token_id is not None
        ):
            ok, msg = self.approvals.verify_and_consume(
                token_id=approval_token_id,
                task_id=task_id,
                expected_payload_hash=payload_hash,
                now=now,
            )
            if ok:
                decision = PermissionDecision(
                    status=PermissionDecisionStatus.ALLOW,
                    category=PermissionCategory.B_SENSITIVE,
                    rule_id="approval_verified",
                    reason=msg,
                    payload_hash=payload_hash,
                    action_name=action.action,
                    matched_keyword=decision.matched_keyword,
                )
            else:
                decision = PermissionDecision(
                    status=PermissionDecisionStatus.REQUIRE_APPROVAL,
                    category=PermissionCategory.B_SENSITIVE,
                    rule_id="approval_rejected",
                    reason=msg,
                    payload_hash=payload_hash,
                    action_name=action.action,
                    matched_keyword=decision.matched_keyword,
                )

        self.audit_log.append(
            PermissionAuditEntry(
                task_id=task_id,
                action_name=action.action,
                category=decision.category,
                status=decision.status,
                rule_id=decision.rule_id,
                reason=decision.reason,
                payload_hash=decision.payload_hash,
                page_url=page_url,
                evaluated_at=decision.evaluated_at,
            )
        )
        return decision

    def _evaluate_raw(
        self,
        action: BrowserAction,
        observation: PageObservation | None,
        payload_hash: str,
    ) -> PermissionDecision:
        # 1. URL-bearing navigation actions
        if isinstance(action, NavigateAction):
            allowed, rule_id, reason = validate_url(action.url, self.policy)
            return PermissionDecision(
                status=PermissionDecisionStatus.ALLOW if allowed else PermissionDecisionStatus.BLOCK,
                category=PermissionCategory.A_READ_ONLY if allowed else PermissionCategory.C_PROHIBITED,
                rule_id=rule_id,
                reason=reason,
                payload_hash=payload_hash,
                action_name=action.action,
            )

        if isinstance(action, NewTabAction):
            if action.url:
                allowed, rule_id, reason = validate_url(action.url, self.policy)
                return PermissionDecision(
                    status=PermissionDecisionStatus.ALLOW if allowed else PermissionDecisionStatus.BLOCK,
                    category=PermissionCategory.A_READ_ONLY if allowed else PermissionCategory.C_PROHIBITED,
                    rule_id=rule_id,
                    reason=reason,
                    payload_hash=payload_hash,
                    action_name=action.action,
                )
            return self._allow(action, payload_hash, "new_tab_blank", "Opening a blank tab is permitted.")

        # 2. Element-targeting actions: validate element_id first (defense against selector injection)
        if isinstance(action, (ClickAction, TypeAction, SelectOptionAction, AdjustSliderAction, SetRangeAction)):
            if not _ELEMENT_ID_RE.match(action.element_id):
                return self._block(
                    action,
                    payload_hash,
                    "invalid_element_id",
                    f"Malformed element_id '{action.element_id}'.",
                )

            el = _find_element(observation, action.element_id)

            if isinstance(action, (AdjustSliderAction, SetRangeAction)):
                if isinstance(action, SetRangeAction) and (
                    action.min_value is not None
                    and action.max_value is not None
                    and action.min_value > action.max_value
                ):
                    return self._block(
                        action,
                        payload_hash,
                        "invalid_range_bounds",
                        f"min_value ({action.min_value}) cannot exceed max_value ({action.max_value}).",
                    )
                return self._allow(
                    action,
                    payload_hash,
                    f"{action.action}_allowed",
                    "Range/slider filter adjustment permitted within task scope.",
                )

            if isinstance(action, ClickAction):
                if el is not None:
                    combined = " ".join(filter(None, [el.accessible_name, el.text, el.name, el.placeholder]))
                    if el.input_type.lower() == "submit":
                        return self._require_approval(
                            action,
                            payload_hash,
                            "click_submit_input",
                            f"Clicking submit control '{el.text or el.element_id}' requires approval.",
                            matched_keyword="submit",
                        )
                    matched = _match_sensitive_keyword(combined, self.policy.sensitive_element_keywords)
                    if matched:
                        return self._require_approval(
                            action,
                            payload_hash,
                            "click_sensitive_element",
                            f"Clicking '{el.text or el.name}' matched sensitive keyword '{matched}'.",
                            matched_keyword=matched,
                        )
                return self._allow(action, payload_hash, "click_read_only", "Click permitted within task scope.")

            if isinstance(action, TypeAction):
                if el is not None and el.input_type.lower() == "password":
                    if not self.policy.allow_password_entry:
                        return self._block(
                            action,
                            payload_hash,
                            "password_entry_blocked",
                            "Automated entry into password fields is prohibited by policy.",
                        )
                    return self._allow(
                        action,
                        payload_hash,
                        "password_entry_allowed",
                        "Password entry permitted by user policy.",
                    )
                if action.press_enter and el is not None:
                    combined = " ".join(filter(None, [el.accessible_name, el.text, el.name, el.placeholder]))
                    matched = _match_sensitive_keyword(combined, self.policy.sensitive_element_keywords)
                    if matched is None and el.input_type.lower() != "search" and "search" not in combined.lower():
                        matched = _match_sensitive_keyword(
                            combined,
                            ["type a message", "write a message", "send a message", "message input", "compose message"],
                        )
                    if matched:
                        return self._require_approval(
                            action,
                            payload_hash,
                            "type_submit_sensitive",
                            f"Submitting '{el.accessible_name or el.name or el.placeholder or el.element_id}' via Enter requires approval.",
                            matched_keyword=matched,
                        )
                return self._allow(action, payload_hash, "type_allowed", "Text entry permitted.")

            # SelectOptionAction
            return self._allow(action, payload_hash, "select_allowed", "Dropdown selection permitted.")

        # 2b. Visual coordinate-based actions (always bound to observation_id + viewport + sensitive overlap check)
        if isinstance(action, (ClickAtAction, DragBetweenAction, MoveMouseAction)):
            if not action.observation_id.strip():
                return self._block(
                    action,
                    payload_hash,
                    "missing_observation_id",
                    "Coordinate interaction requires a valid observation_id.",
                )

            points = (
                [(action.start_x, action.start_y), (action.end_x, action.end_y)]
                if isinstance(action, DragBetweenAction)
                else [(action.x, action.y)]
            )

            vw = observation.viewport_width if observation is not None else 1280
            vh = observation.viewport_height if observation is not None else 800
            for px, py in points:
                if px < 0 or py < 0 or px >= vw or py >= vh:
                    return self._block(
                        action,
                        payload_hash,
                        "out_of_viewport_coordinates",
                        f"Coordinates ({px:.1f}, {py:.1f}) lie outside viewport ({vw}x{vh}).",
                    )

            if observation is not None and action.observation_id != observation.observation_id:
                return self._block(
                    action,
                    payload_hash,
                    "stale_observation_id",
                    f"Coordinate action references stale observation '{action.observation_id}'.",
                )

            # Prevent coordinate clicks/drags from bypassing Category B sensitive controls.
            if not isinstance(action, MoveMouseAction):
                for px, py in points:
                    hit = _element_at_point(observation, px, py)
                    if hit is not None:
                        combined = " ".join(filter(None, [hit.accessible_name, hit.text, hit.name, hit.placeholder]))
                        matched = _match_sensitive_keyword(combined, self.policy.sensitive_element_keywords)
                        if hit.input_type.lower() == "submit" or matched:
                            return self._require_approval(
                                action,
                                payload_hash,
                                "coordinate_sensitive_target",
                                f"Coordinate interaction hits sensitive control '{hit.accessible_name or hit.text or hit.element_id}'.",
                                matched_keyword=matched or "submit",
                            )

            return self._allow(
                action,
                payload_hash,
                f"{action.action}_allowed",
                "Visual coordinate interaction permitted within viewport bounds.",
            )

        # 3. Keyboard actions
        if isinstance(action, PressKeyAction):
            normalized = action.key.strip().lower()
            if normalized in self.policy.prohibited_key_combos:
                return self._block(
                    action,
                    payload_hash,
                    "prohibited_key_combo",
                    f"Key combination '{action.key}' is prohibited.",
                )
            return self._allow(action, payload_hash, "press_key_allowed", f"Key '{action.key}' permitted.")

        # 4. Explicit approval request from the agent
        if isinstance(action, RequestApprovalAction):
            return self._require_approval(
                action,
                payload_hash,
                "explicit_approval_request",
                action.summary,
            )

        # 5. Safe read-only / control actions
        if isinstance(
            action,
            (ScrollAction, WaitAction, ExtractAction, SwitchTabAction, CloseTabAction, AskUserAction, DoneAction, FailAction),
        ):
            return self._allow(action, payload_hash, f"{action.action}_allowed", "Safe read-only or control action.")

        return self._block(action, payload_hash, "unknown_action", "Unrecognized action type blocked by default.")

    @staticmethod
    def _allow(action: BrowserAction, payload_hash: str, rule_id: str, reason: str) -> PermissionDecision:
        return PermissionDecision(
            status=PermissionDecisionStatus.ALLOW,
            category=PermissionCategory.A_READ_ONLY,
            rule_id=rule_id,
            reason=reason,
            payload_hash=payload_hash,
            action_name=action.action,
        )

    @staticmethod
    def _require_approval(
        action: BrowserAction,
        payload_hash: str,
        rule_id: str,
        reason: str,
        matched_keyword: str | None = None,
    ) -> PermissionDecision:
        return PermissionDecision(
            status=PermissionDecisionStatus.REQUIRE_APPROVAL,
            category=PermissionCategory.B_SENSITIVE,
            rule_id=rule_id,
            reason=reason,
            payload_hash=payload_hash,
            action_name=action.action,
            matched_keyword=matched_keyword,
        )

    @staticmethod
    def _block(action: BrowserAction, payload_hash: str, rule_id: str, reason: str) -> PermissionDecision:
        return PermissionDecision(
            status=PermissionDecisionStatus.BLOCK,
            category=PermissionCategory.C_PROHIBITED,
            rule_id=rule_id,
            reason=reason,
            payload_hash=payload_hash,
            action_name=action.action,
        )
