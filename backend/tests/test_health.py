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
    assert "gemini_configured" in data
    assert "gemini_model" in data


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
