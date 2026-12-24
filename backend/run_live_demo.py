import asyncio
import json
import sys

from app.agent.loop import AgentLoop
from app.agent.provider import GeminiActionDecider
from app.agent.state import TaskState
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.config import get_settings
from app.permissions import PermissionEngine, PermissionPolicy


OBJECTIVE = (
    "Find the cheapest flights from Bangalore to Jammu on 7 January 2027. "
    "The flight departure must be after 4 PM. Do not book or purchase anything."
)


async def on_event(ev: dict) -> None:
    kind = ev.get("event")
    step = ev.get("step")
    if kind == "observed":
        print(f"[step {step}] OBSERVE url={ev.get('url')} elements={ev.get('element_count')} ({ev.get('observe_ms')}ms, shot={ev.get('screenshot')})")
    elif kind == "step_completed":
        rec = ev.get("step_record") or {}
        if rec:
            print(
                f"[step {step}] ACT     action={rec.get('action')} "
                f"perm={rec.get('permission_category')}:{rec.get('permission_status')} "
                f"verified={rec.get('verified')} note={rec.get('verification_note')} "
                f"timings={rec.get('timings')}"
            )
        else:
            print(f"[step {step}] EXTRACT {ev.get('summary')}")
    elif kind == "step_error":
        print(f"[step {step}] ERROR   {ev.get('error') or (ev.get('step_record') or {}).get('error')}")
    elif kind == "action_blocked":
        print(f"[step {step}] BLOCKED rule={ev.get('rule_id')} reason={ev.get('reason')}")
    elif kind in {"awaiting_approval", "awaiting_user", "task_completed", "task_failed", "task_cancelled"}:
        print(f"[{kind.upper()}] {json.dumps(ev, default=str)[:800]}")


async def main() -> int:
    settings = get_settings()
    if not settings.gemini_configured:
        print("GEMINI_API_KEY is not configured in backend/.env")
        return 1

    cdp_url = None
    if "--cdp" in sys.argv:
        idx = sys.argv.index("--cdp")
        if idx + 1 < len(sys.argv):
            cdp_url = sys.argv[idx + 1]

    if cdp_url:
        print(f"Mode: CDP attach -> {cdp_url}")
        session = BrowserSession(cdp_url=cdp_url)
    else:
        print("Mode: Managed Playwright Chromium")
        session = BrowserSession(headless=False)
    await session.start()
    try:
        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=False)),
            decider=GeminiActionDecider(settings),
            on_event=on_event,
        )
        state = TaskState(task_id="live-demo-01", objective=OBJECTIVE, max_steps=18)
        final = await loop.run(state)

        print("\n=== FINAL SUMMARY ===")
        print(json.dumps(
            {
                "status": final.status.value,
                "current_url": final.current_url,
                "final_answer": final.final_answer,
                "error": final.error,
                "pending_user_question": final.pending_user_question,
                "metrics": final.metrics.model_dump(),
            },
            indent=2,
        ))
        return 0
    finally:
        await session.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
