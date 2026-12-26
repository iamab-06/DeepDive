from typing import Annotated, Any, Literal
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Structured Browser Actions (what the LLM / planner is allowed to propose)
# ---------------------------------------------------------------------------

class NavigateAction(BaseModel):
    action: Literal["navigate"] = "navigate"
    url: str = Field(..., min_length=1, max_length=2048)
    reason: str = ""


class ClickAction(BaseModel):
    action: Literal["click"] = "click"
    element_id: str = Field(..., min_length=1, max_length=32, description="Temporary data-deepdive-id")
    reason: str = ""


class TypeAction(BaseModel):
    action: Literal["type"] = "type"
    element_id: str = Field(..., min_length=1, max_length=32)
    text: str = Field(..., max_length=2000)
    clear_first: bool = True
    press_enter: bool = False
    reason: str = ""


class SelectOptionAction(BaseModel):
    action: Literal["select"] = "select"
    element_id: str = Field(..., min_length=1, max_length=32)
    value: str = Field(..., max_length=500)
    reason: str = ""


class AdjustSliderAction(BaseModel):
    action: Literal["adjust_slider"] = "adjust_slider"
    element_id: str = Field(..., min_length=1, max_length=32)
    target_value: float
    reason: str = ""


class SetRangeAction(BaseModel):
    action: Literal["set_range"] = "set_range"
    element_id: str = Field(..., min_length=1, max_length=32)
    min_value: float | None = None
    max_value: float | None = None
    reason: str = ""


class ClickAtAction(BaseModel):
    action: Literal["click_at"] = "click_at"
    x: float
    y: float
    observation_id: str = Field(..., min_length=1, max_length=64)
    button: Literal["left", "right", "middle"] = "left"
    click_count: int = Field(default=1, ge=1, le=3)
    reason: str = ""


class DragBetweenAction(BaseModel):
    action: Literal["drag_between"] = "drag_between"
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    observation_id: str = Field(..., min_length=1, max_length=64)
    duration_ms: int = Field(default=300, ge=50, le=3000)
    reason: str = ""


class MoveMouseAction(BaseModel):
    action: Literal["move_mouse"] = "move_mouse"
    x: float
    y: float
    observation_id: str = Field(..., min_length=1, max_length=64)
    reason: str = ""


class ScrollAction(BaseModel):
    action: Literal["scroll"] = "scroll"
    direction: Literal["up", "down"] = "down"
    amount: int = Field(default=600, ge=50, le=5000)
    reason: str = ""


class PressKeyAction(BaseModel):
    action: Literal["press_key"] = "press_key"
    key: str = Field(..., min_length=1, max_length=32)
    reason: str = ""


class SwitchTabAction(BaseModel):
    action: Literal["switch_tab"] = "switch_tab"
    tab_index: int = Field(..., ge=0)
    reason: str = ""


class NewTabAction(BaseModel):
    action: Literal["new_tab"] = "new_tab"
    url: str | None = Field(default=None, max_length=2048)
    reason: str = ""


class CloseTabAction(BaseModel):
    action: Literal["close_tab"] = "close_tab"
    tab_index: int | None = Field(default=None, ge=0)
    reason: str = ""


class WaitAction(BaseModel):
    action: Literal["wait"] = "wait"
    seconds: float = Field(default=1.0, ge=0.1, le=10.0)
    reason: str = ""


class ExtractAction(BaseModel):
    action: Literal["extract"] = "extract"
    summary: str = Field(..., max_length=2000)
    data: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class AskUserAction(BaseModel):
    action: Literal["ask_user"] = "ask_user"
    question: str = Field(..., min_length=1, max_length=1000)


class RequestApprovalAction(BaseModel):
    action: Literal["request_approval"] = "request_approval"
    summary: str = Field(..., min_length=1, max_length=1000)
    target_action: dict[str, Any] = Field(default_factory=dict)


class DoneAction(BaseModel):
    action: Literal["done"] = "done"
    final_answer: str = Field(..., min_length=1, max_length=4000)
    extracted_items: list[dict[str, Any]] = Field(default_factory=list)


class FailAction(BaseModel):
    action: Literal["fail"] = "fail"
    reason: str = Field(..., min_length=1, max_length=1000)


BrowserAction = Annotated[
    NavigateAction
    | ClickAction
    | TypeAction
    | SelectOptionAction
    | AdjustSliderAction
    | SetRangeAction
    | ClickAtAction
    | DragBetweenAction
    | MoveMouseAction
    | ScrollAction
    | PressKeyAction
    | SwitchTabAction
    | NewTabAction
    | CloseTabAction
    | WaitAction
    | ExtractAction
    | AskUserAction
    | RequestApprovalAction
    | DoneAction
    | FailAction,
    Field(discriminator="action"),
]


# ---------------------------------------------------------------------------
# Observation & Execution Result Models
# ---------------------------------------------------------------------------

class BoundingBox(BaseModel):
    x: float
    y: float
    width: float
    height: float


class RangeMetadata(BaseModel):
    min_value: float | None = None
    max_value: float | None = None
    current_value: float | None = None
    value_text: str = ""
    step: float | None = None
    orientation: Literal["horizontal", "vertical"] = "horizontal"
    is_dual_handle: bool = False
    handle_role: Literal["single", "min", "max"] = "single"


class ObservedElement(BaseModel):
    element_id: str
    tag: str
    role: str = ""
    accessible_name: str = ""
    text: str = ""
    name: str = ""
    placeholder: str = ""
    input_type: str = ""
    href: str = ""
    value: str = ""
    selected_value: str = ""
    data_date: str = ""
    context_label: str = ""
    aria_selected: bool | None = None
    aria_expanded: bool | None = None
    range_info: RangeMetadata | None = None
    disabled: bool = False
    interactable: bool = True
    bbox: BoundingBox


class VisualRegion(BaseModel):
    region_id: str
    kind: Literal["canvas", "svg", "custom", "application"] = "custom"
    tag: str
    label: str = ""
    bbox: BoundingBox


class TabInfo(BaseModel):
    index: int
    url: str
    title: str
    active: bool


class PageObservation(BaseModel):
    observation_id: str = ""
    url: str
    title: str
    active_tab_index: int
    tabs: list[TabInfo]
    elements: list[ObservedElement]
    visual_regions: list[VisualRegion] = Field(default_factory=list)
    viewport_width: int = 1280
    viewport_height: int = 800
    device_pixel_ratio: float = 1.0
    text_excerpt: str = ""
    screenshot_b64: str | None = None
    screenshot_hash: str | None = None
    is_annotated: bool = False
    observation_latency_ms: float
    overlay_latency_ms: float | None = None
    screenshot_latency_ms: float | None = None
    element_count: int = 0

    def to_compact_prompt_text(self, max_elements: int = 160) -> str:
        """Format interactive elements compactly for an LLM prompt (untrusted page data)."""
        lines = [
            f"Observation: {self.observation_id}",
            f"URL: {self.url}",
            f"Title: {self.title}",
            f"Viewport: {self.viewport_width}x{self.viewport_height} (dpr={self.device_pixel_ratio:g})",
            f"Active Tab: {self.active_tab_index} / {len(self.tabs)} tab(s)",
        ]
        if self.is_annotated:
            lines.append("Screenshot: ANNOTATED with element boxes [e1], [e2], ... and visual regions [v1], [v2], ...")
        if self.visual_regions:
            lines.append("Visual Regions (use click_at / drag_between with viewport coordinates):")
            for vr in self.visual_regions[:20]:
                b = vr.bbox
                lbl = f' "{vr.label[:50]}"' if vr.label else ""
                lines.append(
                    f"[{vr.region_id}] <{vr.tag} kind={vr.kind}>{lbl} bbox=({b.x:.0f},{b.y:.0f},{b.width:.0f}x{b.height:.0f})"
                )
        lines.append("Interactive Elements:")
        for el in self.elements[:max_elements]:
            parts = [f"[{el.element_id}]", f"<{el.tag}"]
            if el.role:
                parts.append(f'role="{el.role}"')
            if el.input_type:
                parts.append(f'type="{el.input_type}"')
            parts.append(">")
            label = el.accessible_name or el.text or el.name or el.placeholder or el.selected_value or el.value
            if label:
                parts.append(f'"{label[:80]}"')
            if el.data_date:
                parts.append(f'date="{el.data_date}"')
            if el.context_label:
                parts.append(f'in="{el.context_label[:40]}"')
            if el.aria_selected is True:
                parts.append("[selected]")
            if el.aria_expanded is True:
                parts.append("[expanded]")
            if el.selected_value and el.selected_value != label:
                parts.append(f'selected="{el.selected_value[:40]}"')
            elif el.value and el.value != label:
                parts.append(f'value="{el.value[:200]}"')
            elif (
                (el.tag == "input" and el.input_type in {"", "text", "email", "search", "url", "tel", "number"})
                or el.tag == "textarea"
                or el.role == "textbox"
            ):
                parts.append('value="" [empty]')
            if el.range_info is not None:
                ri = el.range_info
                r_bits = []
                if ri.min_value is not None and ri.max_value is not None:
                    r_bits.append(f"{ri.min_value:g}..{ri.max_value:g}")
                if ri.current_value is not None:
                    r_bits.append(f"now={ri.current_value:g}")
                if ri.step is not None:
                    r_bits.append(f"step={ri.step:g}")
                r_bits.append(f"orient={ri.orientation}")
                if ri.is_dual_handle:
                    r_bits.append(f"handle={ri.handle_role}")
                if ri.value_text:
                    r_bits.append(f'vtext="{ri.value_text[:30]}"')
                parts.append(f"range=[{' '.join(r_bits)}]")
            if el.href:
                parts.append(f"href={el.href[:80]}")
            if el.disabled or not el.interactable:
                parts.append("[disabled]")
            lines.append(" ".join(parts))
        if self.text_excerpt:
            lines.append("\nVisible Text Excerpt:")
            lines.append(self.text_excerpt[:3500])
        return "\n".join(lines)


class ActionExecutionResult(BaseModel):
    action: str
    success: bool
    latency_ms: float
    navigation_latency_ms: float | None = None
    url_before: str
    url_after: str
    opened_new_tab: bool = False
    new_tab_id: str | None = None
    detail: str = ""
    error: str | None = None
