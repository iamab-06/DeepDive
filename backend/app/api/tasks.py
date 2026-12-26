import asyncio
import logging
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

from app.agent.manager import TaskManager
from app.agent.state import TaskState, TaskStatus
from app.api.extension import _get_bridge
from app.browser.extension_bridge import ExtensionBrowserAdapter

logger = logging.getLogger(__name__)

router = APIRouter(tags=["tasks"])

# Default application-wide task manager (overridable via app.state.task_manager).
default_task_manager = TaskManager()


def _get_manager(obj: object) -> TaskManager:
    app = getattr(obj, "app", None)
    if app is not None and hasattr(app.state, "task_manager"):
        return app.state.task_manager  # type: ignore[no-any-return]
    return default_task_manager


class CreateTaskRequest(BaseModel):
    objective: str = Field(..., min_length=3, max_length=2000)
    start_url: str | None = Field(default=None, max_length=2048)
    max_steps: int = Field(default=15, ge=1, le=50)
    tab_strategy: str | None = Field(default=None, pattern="^(reuse_active|reuse_existing|new_tab|multi_tab)$")
    parent_task_id: str | None = Field(default=None, max_length=64)
    keep_tabs_open: bool | None = None


class ApprovalRequestBody(BaseModel):
    approved: bool


class ResumeRequestBody(BaseModel):
    user_response: str | None = Field(default=None, max_length=1000)


@router.get("/api/browser/tabs")
async def list_browser_tabs(request: Request) -> dict:
    bridge = _get_bridge(request)
    if bridge.is_connected:
        try:
            tabs = await ExtensionBrowserAdapter(bridge).get_tabs()
            return {
                "connected": True,
                "attached_via_cdp": False,
                "attached_via_extension": True,
                "tabs": [t.model_dump(mode="json") for t in tabs],
            }
        except Exception as exc:
            logger.warning("Extension get_tabs failed; falling back to Playwright session: %s", exc)
    result = await _get_manager(request).list_shared_tabs()
    result.setdefault("attached_via_extension", False)
    return result


@router.post("/api/tasks", response_model=TaskState, status_code=status.HTTP_201_CREATED)
async def create_task(request: Request, payload: CreateTaskRequest) -> TaskState:
    try:
        return await _get_manager(request).create_and_start_task(
            objective=payload.objective.strip(),
            start_url=payload.start_url,
            max_steps=payload.max_steps,
            tab_strategy=payload.tab_strategy,  # type: ignore[arg-type]
            parent_task_id=payload.parent_task_id,
            keep_tabs_open=payload.keep_tabs_open,
        )
    except ConnectionError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/api/tasks", response_model=list[TaskState])
async def list_tasks(request: Request) -> list[TaskState]:
    return _get_manager(request).list_tasks()


@router.get("/api/tasks/{task_id}", response_model=TaskState)
async def get_task(request: Request, task_id: str) -> TaskState:
    state = _get_manager(request).get_task(task_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    return state


@router.post("/api/tasks/{task_id}/approve", response_model=TaskState)
async def approve_task_action(request: Request, task_id: str, body: ApprovalRequestBody) -> TaskState:
    try:
        return await _get_manager(request).approve_or_reject(task_id, approved=body.approved)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/api/tasks/{task_id}/cancel", response_model=TaskState)
async def cancel_task(request: Request, task_id: str) -> TaskState:
    try:
        return await _get_manager(request).cancel_task(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/api/tasks/{task_id}/resume", response_model=TaskState)
async def resume_task(request: Request, task_id: str, body: ResumeRequestBody | None = None) -> TaskState:
    try:
        return await _get_manager(request).resume_after_user(
            task_id,
            user_response=body.user_response if body else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.websocket("/ws/tasks/{task_id}")
async def task_events_ws(websocket: WebSocket, task_id: str) -> None:
    manager = _get_manager(websocket)
    state = manager.get_task(task_id)
    if state is None:
        await websocket.close(code=4404, reason="Task not found")
        return

    await websocket.accept()
    queue = manager.subscribe(task_id)
    if queue is None:
        await websocket.close(code=4404, reason="Task not found")
        return

    # Send current snapshot immediately on connect
    await websocket.send_json(
        {
            "event": "snapshot",
            "task_id": state.task_id,
            "status": state.status.value,
            "step": len(state.history),
            "current_url": state.current_url,
            "final_answer": state.final_answer,
            "error": state.error,
        }
    )

    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                await websocket.send_json(event)
                if event.get("event") in {"task_completed", "task_failed", "task_cancelled", "approval_rejected"}:
                    if state.status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
                        break
            except asyncio.TimeoutError:
                if state.status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}:
                    break
    except WebSocketDisconnect:
        pass
    finally:
        manager.unsubscribe(task_id, queue)
