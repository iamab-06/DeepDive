from unittest.mock import patch
from fastapi.testclient import TestClient

from app.agent.gemini_client import (
    GeminiNotConfiguredError,
    GeminiServiceError,
    GeminiTimeoutError,
)
from app.main import app
from app.schemas.common import TaskAnalysisPayload, TaskAnalysisResponse, TokenUsage

client = TestClient(app)


def test_health_endpoint():
    res = client.get("/health")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["service"] == "DEEPDIVE AI Backend"
    assert "llm_provider" in data
    assert "active_provider" in data
    assert "active_model" in data
    assert "provider_configured" in data
    assert "gemini_configured" in data
    assert "gemini_model" in data
    assert "api_key" not in str(data).lower()


def test_health_reports_selected_provider_without_leaking_keys():
    from app.config import Settings, get_settings

    # Gemini selected
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_provider="gemini",
        gemini_api_key="AIza_secret_never_leak",
        gemini_model="gemini-3.5-flash-lite",
        groq_api_key="",
    )
    try:
        res_g = client.get("/health")
        assert res_g.status_code == 200
        g = res_g.json()
        assert g["llm_provider"] == "gemini"
        assert g["active_provider"] == "Gemini"
        assert g["active_model"] == "gemini-3.5-flash-lite"
        assert g["provider_configured"] is True
        assert "AIza_secret_never_leak" not in res_g.text

        # Groq selected
        app.dependency_overrides[get_settings] = lambda: Settings(
            llm_provider="groq",
            groq_api_key="gsk_secret_never_leak",
            groq_model="qwen/qwen3.8-27b",
            gemini_api_key="AIza_secret_never_leak",
        )
        res_q = client.get("/health")
        assert res_q.status_code == 200
        q = res_q.json()
        assert q["llm_provider"] == "groq"
        assert q["active_provider"] == "Groq"
        assert q["active_model"] == "qwen/qwen3.8-27b"
        assert q["provider_configured"] is True
        assert "gsk_secret_never_leak" not in res_q.text
        assert "AIza_secret_never_leak" not in res_q.text

        # Missing metadata / unknown provider handled gracefully
        app.dependency_overrides[get_settings] = lambda: Settings(
            llm_provider="custom_unknown",
            groq_api_key="",
            gemini_api_key="",
        )
        res_u = client.get("/health")
        assert res_u.status_code == 200
        u = res_u.json()
        assert u["provider_configured"] is False
        assert u["active_model"] == ""
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_echo_valid_message():
    res = client.post("/api/echo", json={"message": "  hello deepdive  "})
    assert res.status_code == 200
    assert res.json() == {"received": "hello deepdive", "length": 14}


def test_echo_whitespace_rejected():
    res = client.post("/api/echo", json={"message": "   "})
    assert res.status_code == 400


def test_echo_empty_rejected_by_pydantic():
    res = client.post("/api/echo", json={"message": ""})
    assert res.status_code == 422
    assert res.json()["error"] == "validation_error"


def test_cors_allows_local_frontend():
    res = client.options(
        "/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res.status_code == 200
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_cors_blocks_unknown_origin():
    res = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert res.headers.get("access-control-allow-origin") is None


def test_ai_analyze_success_mocked():
    fake = TaskAnalysisResponse(
        model="gemini-2.5-flash",
        latency_ms=142.5,
        usage=TokenUsage(prompt_tokens=48, output_tokens=62, total_tokens=110),
        analysis=TaskAnalysisPayload(
            summary="Find the cheapest flight from Bangalore to Dubai next Friday.",
            category="comparison",
            requires_approval_later=False,
            suggested_steps=[
                "Open a flight comparison website.",
                "Enter BLR to DXB for next Friday.",
                "Compare price, duration, and baggage.",
            ],
            risk_notes="Read-only research; booking would require explicit approval.",
        ),
    )
    with patch("app.main.analyze_task", return_value=fake):
        res = client.post(
            "/api/ai/analyze",
            json={"objective": "Find the cheapest flight from Bangalore to Dubai next Friday."},
        )
    assert res.status_code == 200
    body = res.json()
    assert body["model"] == "gemini-2.5-flash"
    assert body["usage"]["total_tokens"] == 110
    assert body["analysis"]["category"] == "comparison"


def test_ai_analyze_missing_key_returns_503():
    with patch("app.main.analyze_task", side_effect=GeminiNotConfiguredError("missing key")):
        res = client.post("/api/ai/analyze", json={"objective": "Draft an email to my team"})
    assert res.status_code == 503


def test_ai_analyze_timeout_returns_504():
    with patch("app.main.analyze_task", side_effect=GeminiTimeoutError("timed out")):
        res = client.post("/api/ai/analyze", json={"objective": "Draft an email to my team"})
    assert res.status_code == 504


def test_ai_analyze_upstream_error_returns_502():
    with patch("app.main.analyze_task", side_effect=GeminiServiceError("bad gateway")):
        res = client.post("/api/ai/analyze", json={"objective": "Draft an email to my team"})
    assert res.status_code == 502


def test_ai_analyze_short_objective_rejected():
    res = client.post("/api/ai/analyze", json={"objective": "hi"})
    assert res.status_code == 422
