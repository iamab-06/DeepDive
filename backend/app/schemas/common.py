from typing import Literal
from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str
    version: str
    llm_provider: str = "gemini"
    active_provider: str = "Gemini"
    active_model: str = ""
    provider_configured: bool = False
    gemini_configured: bool
    gemini_model: str
    groq_configured: bool = False
    groq_model: str = ""


class EchoRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500, description="Non-empty test message")


class EchoResponse(BaseModel):
    received: str
    length: int


class TaskAnalysisRequest(BaseModel):
    objective: str = Field(
        ...,
        min_length=3,
        max_length=2000,
        description="Natural-language task for DEEPDIVE to analyze",
    )


class TaskAnalysisPayload(BaseModel):
    """Structured schema enforced on the Gemini API output."""

    summary: str = Field(..., description="Short one-sentence summary of the user's goal")
    category: Literal["research", "email_draft", "form_fill", "comparison", "other"] = Field(
        ..., description="High-level workflow category"
    )
    requires_approval_later: bool = Field(
        ..., description="True if fulfilling this task would involve a Category B sensitive action"
    )
    suggested_steps: list[str] = Field(
        ...,
        min_length=1,
        max_length=8,
        description="Ordered, high-level browser steps needed to accomplish the task",
    )
    risk_notes: str = Field(
        ..., description="Brief note about permissions, privacy, or approval boundaries"
    )


class TokenUsage(BaseModel):
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None


class TaskAnalysisResponse(BaseModel):
    model: str
    latency_ms: float
    usage: TokenUsage
    analysis: TaskAnalysisPayload


class ErrorResponse(BaseModel):
    error: str
    detail: str
