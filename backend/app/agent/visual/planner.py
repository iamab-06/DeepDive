import asyncio
import base64
import logging
from typing import Protocol
from google import genai
from google.genai import types

from pydantic import BaseModel

from app.agent.visual.geometry import CanvasBounds
from app.agent.visual.models import (
    ComponentGeometrySpec,
    NormalizedPoint,
    ShapeKind,
    VisualComponent,
    VisualPlan,
)
from app.config import Settings

logger = logging.getLogger(__name__)


class _PointOut(BaseModel):
    x: float
    y: float


class _ComponentOut(BaseModel):
    component_id: str
    description: str
    shape: ShapeKind
    center_x: float
    center_y: float
    width: float
    height: float
    radius: float | None = None
    points: list[_PointOut] = []
    depends_on: list[str] = []
    verification_criteria: str = ""


class _PlanOut(BaseModel):
    components: list[_ComponentOut]

VISUAL_PLANNER_INSTRUCTION = """You are DEEPDIVE's Visual Task Planner.
Decompose the user's visual/drawing instruction into an ordered list of independent, verifiable VisualComponents.

RULES:
- Output normalized canvas coordinates in [0.0, 1.0], where (0.0, 0.0) is top-left of the canvas and (1.0, 1.0) is bottom-right.
- Use shapes: "line", "rectangle", "triangle", "circle", "polygon", "curve", or "strokes".
- Maintain realistic spatial relationships and proportions (e.g., roofs above bodies, doors at bottom edge of bodies, separate non-overlapping shapes when requested).
- Keep all shapes safely inside [0.08, 0.92] so they never clip off the canvas edges.
- Populate depends_on with component_ids that must be drawn first.
- Provide clear verification_criteria for each component.
"""


class VisualPlannerProtocol(Protocol):
    async def plan(
        self,
        *,
        objective: str,
        bounds: CanvasBounds,
        screenshot_b64: str | None = None,
    ) -> tuple[VisualPlan, int]: ...


def _call_gemini_structured_sync(
    settings: Settings,
    *,
    system_instruction: str,
    contents: list[object],
    schema: type,
):
    client = genai.Client(api_key=settings.gemini_api_key)
    models_to_try = [settings.gemini_model]
    fb = (settings.gemini_fallback_model or "").strip()
    if fb and fb not in models_to_try:
        models_to_try.append(fb)

    response = None
    last_exc: Exception | None = None
    for model_name in models_to_try:
        has_fallback = model_name != models_to_try[-1]
        max_attempts = 1 if has_fallback else 3
        for attempt in range(max_attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.15,
                        http_options=types.HttpOptions(timeout=15_000),
                    ),
                )
                break
            except Exception as exc:
                msg = str(exc)
                transient = any(
                    k in msg
                    for k in ("503", "UNAVAILABLE", "504", "DEADLINE_EXCEEDED", "429", "RESOURCE_EXHAUSTED", "404")
                )
                last_exc = exc
                if transient and attempt + 1 < max_attempts:
                    import time as _t
                    _t.sleep(1.0 * (attempt + 1))
                    continue
                if transient and has_fallback:
                    logger.warning("Visual model %s unavailable; falling back to %s", model_name, models_to_try[-1])
                    break
                raise
        if response is not None:
            break
    if response is None:
        raise last_exc or RuntimeError("Gemini visual call failed.")

    parsed = getattr(response, "parsed", None)
    if parsed is None:
        parsed = schema.model_validate_json(response.text)
    usage = getattr(response, "usage_metadata", None)
    tokens = int(getattr(usage, "total_token_count", 0) or 0)
    return parsed, tokens


class GeminiVisualPlanner:
    """Decomposes a natural-language visual instruction into a structured VisualPlan."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _plan_sync(
        self,
        objective: str,
        bounds: CanvasBounds,
        screenshot_b64: str | None,
    ) -> tuple[VisualPlan, int]:
        prompt = (
            f"USER VISUAL OBJECTIVE: {objective}\n"
            f"CANVAS DIMENSIONS: {bounds.width:.0f}x{bounds.height:.0f} px\n"
            "Decompose this into ordered visual components with normalized [0..1] geometry."
        )
        contents: list[object] = [prompt]
        if screenshot_b64:
            contents.append(types.Part.from_bytes(data=base64.b64decode(screenshot_b64), mime_type="image/png"))
        raw_plan, tokens = _call_gemini_structured_sync(
            self.settings,
            system_instruction=VISUAL_PLANNER_INSTRUCTION,
            contents=contents,
            schema=_PlanOut,
        )
        clamp = lambda v, lo=0.02, hi=0.95: max(lo, min(hi, float(v)))  # noqa: E731
        components = []
        for c in raw_plan.components[:16]:
            pts = [NormalizedPoint(x=clamp(p.x, 0.0, 1.0), y=clamp(p.y, 0.0, 1.0)) for p in c.points]
            rad = clamp(c.radius, 0.01, 0.48) if c.radius is not None else None
            components.append(
                VisualComponent(
                    component_id=(c.component_id or "comp")[:64],
                    description=(c.description or c.shape)[:300],
                    geometry=ComponentGeometrySpec(
                        shape=c.shape,
                        center_x=clamp(c.center_x, 0.0, 1.0),
                        center_y=clamp(c.center_y, 0.0, 1.0),
                        width=clamp(c.width, 0.02, 0.95),
                        height=clamp(c.height, 0.02, 0.95),
                        radius=rad,
                        points=pts,
                    ),
                    depends_on=list(c.depends_on),
                    verification_criteria=(c.verification_criteria or c.description)[:300],
                )
            )
        return VisualPlan(objective=objective, components=components), tokens

    async def plan(
        self,
        *,
        objective: str,
        bounds: CanvasBounds,
        screenshot_b64: str | None = None,
    ) -> tuple[VisualPlan, int]:
        if not self.settings.gemini_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured.")
        return await asyncio.wait_for(
            asyncio.to_thread(self._plan_sync, objective, bounds, screenshot_b64),
            timeout=self.settings.gemini_timeout_seconds,
        )
