import asyncio
import json
import sys

from app.agent.loop import AgentLoop
from app.agent.provider import GeminiActionDecider
from app.agent.state import TaskState
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.config import get_settings
from app.permissions import PermissionEngine, PermissionPolicy

LICHESS_OBJ = (
    "Open https://lichess.org/, click 'Play against the computer' (or 'Play against computer'), "
    "choose White (or start a standard game as White at beginner/level 1), wait for the chessboard "
    "to be visible, observe the board's Visual Region bbox, execute ONE legal opening move (like e2 to e4) "
    "using drag_between with exact coordinates inside the board bbox, wait briefly to observe the "
    "opponent's response, and then return done with the move you played and the opponent's response. "
    "Stop after one move."
)

KLEKI_OBJ = (
    "Open https://kleki.com/, wait for the drawing canvas to be visible, observe the canvas Visual Region "
    "bbox, execute ONE continuous mouse stroke across the canvas using drag_between, capture/observe the "
    "updated canvas, and return done confirming whether the drawing appeared."
)


async def run_one(cdp_url: str, name: str, objective: str, max_steps: int = 12) -> dict:
    settings = get_settings()
    session = BrowserSession(cdp_url=cdp_url)
    await session.start()
    try:
        async def on_ev(ev: dict) -> None:
            k = ev.get("event")
            if k in {"step_completed", "step_error", "action_blocked", "task_completed", "task_failed"}:
                print(f"[{name}] {k}: step={ev.get('step')} url={ev.get('current_url')} err={ev.get('error') or ''}")

        loop = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=False)),
            decider=GeminiActionDecider(settings),
            on_event=on_ev,
        )
        res = await loop.run(TaskState(task_id=f"eval-{name}", objective=objective, max_steps=max_steps))
        return {
            "name": name,
            "status": res.status.value,
            "url": res.current_url,
            "final_answer": res.final_answer,
            "error": res.error,
            "metrics": res.metrics.model_dump(),
            "actions": [s.action.get("action") for s in res.history],
        }
    finally:
        await session.close()


async def main() -> int:
    cdp_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9223"
    lichess = await run_one(cdp_url, "lichess", LICHESS_OBJ, max_steps=12)
    kleki = await run_one(cdp_url, "kleki", KLEKI_OBJ, max_steps=8)
    print("\n=== LIVE CBVI EVALUATION ===")
    print(json.dumps({"lichess": lichess, "kleki": kleki}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
