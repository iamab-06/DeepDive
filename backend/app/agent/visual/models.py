from typing import Literal
from pydantic import BaseModel, Field

ShapeKind = Literal["line", "rectangle", "triangle", "circle", "polygon", "curve", "strokes"]


class NormalizedPoint(BaseModel):
    x: float = Field(..., ge=0.0, le=1.0)
    y: float = Field(..., ge=0.0, le=1.0)


class ComponentGeometrySpec(BaseModel):
    shape: ShapeKind
    center_x: float = Field(default=0.5, ge=0.0, le=1.0)
    center_y: float = Field(default=0.5, ge=0.0, le=1.0)
    width: float = Field(default=0.2, ge=0.02, le=0.95)
    height: float = Field(default=0.2, ge=0.02, le=0.95)
    radius: float | None = Field(default=None, ge=0.01, le=0.48)
    start: NormalizedPoint | None = None
    end: NormalizedPoint | None = None
    points: list[NormalizedPoint] = Field(default_factory=list)
    segments: int = Field(default=14, ge=4, le=36)


class VisualComponent(BaseModel):
    component_id: str = Field(..., min_length=1, max_length=64)
    description: str = Field(..., min_length=1, max_length=300)
    geometry: ComponentGeometrySpec
    depends_on: list[str] = Field(default_factory=list)
    verification_criteria: str = Field(default="", max_length=300)
    status: Literal["pending", "in_progress", "verified", "failed"] = "pending"
    correction_attempts: int = 0


class VisualPlan(BaseModel):
    objective: str
    components: list[VisualComponent] = Field(..., min_length=1, max_length=16)


class ComponentVerificationResult(BaseModel):
    component_id: str
    expected: str
    detected: bool
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    issues: list[str] = Field(default_factory=list)
    verified: bool
    pixel_delta_ratio: float | None = None
    deterministic_check_passed: bool = False
    vision_check_passed: bool | None = None


class VisualExecutionReport(BaseModel):
    status: Literal["completed", "partial", "failed", "cancelled"]
    plan: VisualPlan
    verifications: list[ComponentVerificationResult] = Field(default_factory=list)
    total_mouse_actions: int = 0
    total_corrections: int = 0
    model_calls: int = 0
    total_tokens: int = 0
    duration_ms: float = 0.0
    before_screenshot_b64: str | None = None
    after_screenshot_b64: str | None = None
    summary: str = ""
