import asyncio
import base64
import json
import sys
from pathlib import Path

from app.agent.visual import (
    GeminiVisionVerifier,
    GeminiVisualPlanner,
    VisualTaskRunner,
    VisualTaskVerifier,
)
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import NavigateAction
from app.config import get_settings
from app.permissions import PermissionEngine, PermissionPolicy

OUT_DIR = Path(
    r"C:\Users\abhij\.gemini\antigravity\brain\849d05dd-9f52-4c44-a115-cfac6eb35042\scratch\vpve_kleki"
)

TESTS = {
    "test_a_house": "Draw a simple house with a rectangular body, triangular roof, door, two windows and a sun.",
    "test_b_shapes": "Draw a circle, square, triangle and rectangle, keeping them separate and properly aligned.",
    "test_c_landscape": "Draw a simple landscape with mountains, a sun, a house and a tree.",
    "test_d_correction": "Draw a square and a circle. Verify both shapes and correct them if either is incomplete.",
}


async def run_test(cdp_url: str, key: str, objective: str) -> dict:
    settings = get_settings()
    session = BrowserSession(cdp_url=cdp_url)
    await session.start()
    try:
        executor = ActionExecutor()
        observer = PageObserver()
        await executor.execute(session, NavigateAction(url="https://kleki.com/"))
        # Wait briefly for Kleki canvas to initialize
        await asyncio.sleep(1.5)

        runner = VisualTaskRunner(
            session=session,
            observer=observer,
            executor=executor,
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=False)),
            planner=GeminiVisualPlanner(settings),
            verifier=VisualTaskVerifier(vision_verifier=GeminiVisionVerifier(settings)),
            max_corrections_per_component=2,
            max_total_corrections=5,
        )
        report = await runner.run(objective=objective, task_id=key)

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        before_path = OUT_DIR / f"{key}_before.png"
        after_path = OUT_DIR / f"{key}_after.png"
        if report.before_screenshot_b64:
            before_path.write_bytes(base64.b64decode(report.before_screenshot_b64))
        if report.after_screenshot_b64:
            after_path.write_bytes(base64.b64decode(report.after_screenshot_b64))

        return {
            "test": key,
            "status": report.status,
            "summary": report.summary,
            "components": [
                {
                    "id": c.component_id,
                    "shape": c.geometry.shape,
                    "status": c.status,
                    "corrections": c.correction_attempts,
                }
                for c in report.plan.components
            ],
            "verifications": [v.model_dump() for v in report.verifications],
            "total_mouse_actions": report.total_mouse_actions,
            "total_corrections": report.total_corrections,
            "model_calls": report.model_calls,
            "total_tokens": report.total_tokens,
            "duration_ms": report.duration_ms,
            "before_png": str(before_path),
            "after_png": str(after_path),
        }
    finally:
        await session.close()


async def main() -> int:
    cdp_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9223"
    only = sys.argv[2] if len(sys.argv) > 2 else None
    results = []
    for key, obj in TESTS.items():
        if only and key != only:
            continue
        print(f"=== Running {key} ===")
        res = await run_test(cdp_url, key, obj)
        results.append(res)
        print(json.dumps(res, indent=2))
    (OUT_DIR / "report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
