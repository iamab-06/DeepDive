import asyncio
import logging
import time
from google import genai
from google.genai import types
from google.genai.errors import APIError

from app.config import Settings
from app.schemas.common import TaskAnalysisPayload, TaskAnalysisResponse, TokenUsage

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = (
    "You are DEEPDIVE AI's task analyzer. "
    "Analyze the user's objective and return a concise, structured plan preview. "
    "Never claim you have already executed browser actions. "
    "Flag requires_approval_later=true for any sensitive action such as sending emails, "
    "submitting forms, publishing content, or making purchases/reservations."
)


class GeminiNotConfiguredError(RuntimeError):
    """Raised when GEMINI_API_KEY is missing."""


class GeminiTimeoutError(TimeoutError):
    """Raised when a Gemini request exceeds the configured timeout."""


class GeminiServiceError(RuntimeError):
    """Raised when the Gemini API returns an error or invalid payload."""


def _extract_usage(response: object) -> TokenUsage:
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return TokenUsage()
    return TokenUsage(
        prompt_tokens=getattr(usage, "prompt_token_count", None),
        output_tokens=getattr(usage, "candidates_token_count", None),
        total_tokens=getattr(usage, "total_token_count", None),
    )


def _call_gemini_sync(settings: Settings, objective: str) -> TaskAnalysisResponse:
    client = genai.Client(api_key=settings.gemini_api_key)
    start = time.perf_counter()

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=f"User objective: {objective}",
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=TaskAnalysisPayload,
            temperature=0.2,
        ),
    )
    latency_ms = round((time.perf_counter() - start) * 1000, 1)

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, TaskAnalysisPayload):
        analysis = parsed
    elif getattr(response, "text", None):
        analysis = TaskAnalysisPayload.model_validate_json(response.text)
    else:
        raise GeminiServiceError("Gemini returned an empty response.")

    return TaskAnalysisResponse(
        model=settings.gemini_model,
        latency_ms=latency_ms,
        usage=_extract_usage(response),
        analysis=analysis,
    )


async def analyze_task(objective: str, settings: Settings) -> TaskAnalysisResponse:
    """Analyze a user objective using Gemini with structured JSON output and timeout."""
    if not settings.gemini_configured:
        raise GeminiNotConfiguredError(
            "GEMINI_API_KEY is not configured in backend/.env."
        )

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_call_gemini_sync, settings, objective),
            timeout=settings.gemini_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("Gemini request timed out after %ss", settings.gemini_timeout_seconds)
        raise GeminiTimeoutError(
            f"Gemini request timed out after {settings.gemini_timeout_seconds:.0f}s."
        ) from exc
    except APIError as exc:
        logger.error("Gemini API error: %s", exc)
        raise GeminiServiceError("Gemini API request failed. Check API key, quota, or model name.") from exc
    except GeminiServiceError:
        raise
    except Exception as exc:
        logger.exception("Unexpected error during Gemini analysis")
        raise GeminiServiceError("Failed to parse or complete the AI analysis.") from exc
