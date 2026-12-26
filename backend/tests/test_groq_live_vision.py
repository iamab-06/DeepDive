import base64
import os
import struct
import zlib
from pathlib import Path

import pytest

from app.agent.provider import GroqQwenActionDecider
from app.agent.state import TaskState
from app.browser.actions import PageObservation
from app.config import Settings


def _make_tiny_png_b64() -> str:
    """Generate a valid 32x32 solid-purple PNG in memory using only Python stdlib."""
    width, height = 32, 32

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + b"\x7c\x3a\xed" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_rows)) + _chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def _load_settings() -> Settings:
    env_path = Path(__file__).resolve().parents[1] / ".env"
    return Settings(_env_file=str(env_path)) if env_path.exists() else Settings()


@pytest.mark.skipif(
    os.getenv("RUN_GROQ_LIVE_TESTS") != "1",
    reason="Opt-in live Groq vision test (set RUN_GROQ_LIVE_TESTS=1 to run).",
)
async def test_groq_live_vision_with_strict_json_schema():
    settings = _load_settings()
    if not settings.groq_configured:
        pytest.skip("GROQ_API_KEY not configured in backend/.env")

    decider = GroqQwenActionDecider(settings)
    obs = PageObservation(
        observation_id="obs_live_vis",
        url="https://example.com",
        title="Vision Compatibility Probe",
        active_tab_index=0,
        tabs=[],
        elements=[],
        screenshot_b64=_make_tiny_png_b64(),
        observation_latency_ms=1.0,
    )
    state = TaskState(
        task_id="groq_vis_probe",
        objective="Look at the attached small purple test image and return action_type='done' describing its color.",
    )
    decision = await decider.decide(state=state, observation=obs)
    assert decision.action is not None
    assert decision.total_tokens > 0
    assert decision.latency_ms > 0
    print(
        f"LIVE_VISION_OK action={decision.action.action} "
        f"latency_ms={decision.latency_ms} tokens={decision.total_tokens} "
        f"thought={decision.thought[:120]!r}"
    )
