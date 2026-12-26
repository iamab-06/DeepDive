from __future__ import annotations

from pydantic import BaseModel, Field

from app.browser.actions import ObservedElement, PageObservation

_EDITABLE_TAGS = frozenset({"input", "textarea", "select"})


class FieldChange(BaseModel):
    """Exact before/after change for a semantically keyed form/editor/range field."""

    field_key: str
    label: str
    before: str
    after: str


class ObservationDelta(BaseModel):
    """Structured diff between two PageObservation snapshots."""

    url_changed: bool = False
    url_before: str = ""
    url_after: str = ""
    fields_changed: list[FieldChange] = Field(default_factory=list)
    fields_added: list[str] = Field(default_factory=list)
    fields_removed: list[str] = Field(default_factory=list)
    dialog_appeared: bool = False
    dialog_disappeared: bool = False
    visual_changed: bool = False
    element_count_delta: int = 0
    meaningful_change: bool = False
    summary: str = "No meaningful state change detected."


def _element_semantic_key(el: ObservedElement) -> str:
    # Exclude dynamic `text` content so typing into an unlabeled contenteditable
    # element keeps the same semantic key before and after editing.
    stable_acc = el.accessible_name if el.accessible_name != el.text else ""
    label = (el.name or el.placeholder or stable_acc).strip()
    role = (el.role or "").strip().lower()
    return f"{el.tag}|{role}|{label[:60]}"


def _element_display_label(el: ObservedElement) -> str:
    lbl = (el.accessible_name or el.name or el.placeholder or el.text or "").strip()
    if lbl:
        return f'{el.tag} "{lbl[:40]}"'
    return el.tag


def _field_value_repr(el: ObservedElement) -> str:
    if el.input_type.lower() == "password":
        return "***" if el.value else ""
    if el.range_info is not None and el.range_info.current_value is not None:
        return f"{el.range_info.current_value:g}"
    if el.selected_value:
        return el.selected_value.strip()[:120]
    return (el.value or "").strip()[:120]


def _is_editable(el: ObservedElement) -> bool:
    return el.tag in _EDITABLE_TAGS or el.role == "textbox" or el.range_info is not None


def _has_dialog(obs: PageObservation) -> bool:
    excerpt = obs.text_excerpt or ""
    if "[DIALOG]" in excerpt:
        return True
    return any(e.role in {"dialog", "alertdialog"} for e in obs.elements)


def compute_observation_delta(
    obs_before: PageObservation | None,
    obs_after: PageObservation | None,
) -> ObservationDelta:
    """Compute a factual, noise-resistant delta between two observations.

    Safely handles missing observations (`None`) and ignores minor cosmetic jitter
    such as element_count shifting by 1-2 or unrelated timestamp text changes.
    """
    if obs_before is None or obs_after is None:
        return ObservationDelta(
            url_before=obs_before.url if obs_before else "",
            url_after=obs_after.url if obs_after else "",
            meaningful_change=False,
            summary="Observation unavailable for diff.",
        )

    url_changed = obs_after.url != obs_before.url
    before_dialog = _has_dialog(obs_before)
    after_dialog = _has_dialog(obs_after)
    dialog_appeared = (not before_dialog) and after_dialog
    dialog_disappeared = before_dialog and (not after_dialog)

    visual_changed = (
        obs_before.screenshot_hash is not None
        and obs_after.screenshot_hash is not None
        and obs_before.screenshot_hash != obs_after.screenshot_hash
    )

    before_fields: dict[str, tuple[str, str]] = {}
    after_fields: dict[str, tuple[str, str]] = {}
    for el in obs_before.elements:
        if _is_editable(el):
            before_fields[_element_semantic_key(el)] = (_element_display_label(el), _field_value_repr(el))
    for el in obs_after.elements:
        if _is_editable(el):
            after_fields[_element_semantic_key(el)] = (_element_display_label(el), _field_value_repr(el))

    fields_changed: list[FieldChange] = []
    for key, (label, after_val) in after_fields.items():
        if key in before_fields:
            before_val = before_fields[key][1]
            if before_val != after_val:
                fields_changed.append(
                    FieldChange(
                        field_key=key,
                        label=label,
                        before=before_val,
                        after=after_val,
                    )
                )

    fields_added = [after_fields[k][0] for k in after_fields if k not in before_fields][:8]
    fields_removed = [before_fields[k][0] for k in before_fields if k not in after_fields][:8]
    element_count_delta = obs_after.element_count - obs_before.element_count

    meaningful_change = bool(
        url_changed
        or fields_changed
        or fields_added
        or fields_removed
        or dialog_appeared
        or dialog_disappeared
        or visual_changed
        or abs(element_count_delta) >= 3
    )

    parts: list[str] = []
    if url_changed:
        parts.append(f"URL -> {obs_after.url}")
    if dialog_appeared:
        parts.append("dialog opened")
    elif dialog_disappeared:
        parts.append("dialog closed")
    for ch in fields_changed[:5]:
        b_disp = ch.before[:40] if ch.before else "(empty)"
        a_disp = ch.after[:40] if ch.after else "(empty)"
        parts.append(f"{ch.label}: {b_disp} -> {a_disp}")
    if fields_added:
        parts.append(f"added {', '.join(fields_added[:3])}")
    if fields_removed:
        parts.append(f"removed {', '.join(fields_removed[:3])}")
    if visual_changed and not parts:
        parts.append("visual state changed")
    if abs(element_count_delta) >= 3 and not parts:
        parts.append(f"elements {obs_before.element_count}->{obs_after.element_count}")

    summary = "; ".join(parts) if parts else "No meaningful state change detected."
    return ObservationDelta(
        url_changed=url_changed,
        url_before=obs_before.url,
        url_after=obs_after.url,
        fields_changed=fields_changed,
        fields_added=fields_added,
        fields_removed=fields_removed,
        dialog_appeared=dialog_appeared,
        dialog_disappeared=dialog_disappeared,
        visual_changed=visual_changed,
        element_count_delta=element_count_delta,
        meaningful_change=meaningful_change,
        summary=summary,
    )
