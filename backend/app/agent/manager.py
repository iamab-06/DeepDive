import asyncio
import logging
import sys
import threading
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from app.agent.loop import AgentLoop
from app.agent.provider import ActionDecider, GeminiActionDecider
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver, TaskBrowserContext
from app.browser.tab_manager import TabStrategy, detect_tab_strategy, looks_like_followup
from app.config import get_settings
from app.permissions import PermissionEngine, PermissionPolicy

logger = logging.getLogger(__name__)


@dataclass
class _ManagedTask:
    state: TaskState
    loop: AgentLoop
    session: BrowserSession
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    runner: asyncio.Task[None] | None = None
    subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)
    close_session_on_finish: bool = True
    # Dedicated ProactorEventLoop thread kept alive across approval pauses on Windows --reload.
    worker_loop: asyncio.AbstractEventLoop | None = None
    worker_thread: threading.Thread | None = None
    emit_ref: dict[str, Callable[[dict[str, Any]], Coroutine[Any, Any, None]]] = field(default_factory=dict)


def _default_session_factory() -> BrowserSession:
    cfg = get_settings()
    if cfg.browser_mode.lower() == "cdp" and cfg.cdp_url.strip():
        return BrowserSession(cdp_url=cfg.cdp_url.strip())
    if cfg.browser_profile_dir.strip():
        return BrowserSession(headless=False, user_data_dir=cfg.browser_profile_dir.strip())
    return BrowserSession(headless=False)


class TaskManager:
    """Manages autonomous browser tasks, tab ownership, continuity, approvals, and WS streams."""

    def __init__(
        self,
        *,
        decider_factory: Callable[[], ActionDecider] | None = None,
        session_factory: Callable[[], BrowserSession] | None = None,
        policy_factory: Callable[[], PermissionPolicy] | None = None,
        keep_tabs_open: bool = True,
    ) -> None:
        self._decider_factory = decider_factory or (lambda: GeminiActionDecider(get_settings()))
        self._session_factory = session_factory or _default_session_factory
        self._policy_factory = policy_factory or PermissionPolicy
        self._keep_tabs_open = keep_tabs_open
        self._shared_session: BrowserSession | None = None
        self._shared_worker_loop: asyncio.AbstractEventLoop | None = None
        self._shared_worker_thread: threading.Thread | None = None
        self._tasks: dict[str, _ManagedTask] = {}

    def get_shared_session(self) -> BrowserSession | None:
        if self._shared_session is not None and self._shared_session.is_connected:
            return self._shared_session
        return None

    async def list_shared_tabs(self) -> dict[str, Any]:
        session = self.get_shared_session()
        if session is None:
            return {"connected": False, "attached_via_cdp": False, "tabs": []}
        if self._shared_worker_loop is not None and self._shared_worker_loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(session.list_managed_tabs(), self._shared_worker_loop)
            tabs = await asyncio.wrap_future(fut)
        else:
            tabs = await session.list_managed_tabs()
        return {
            "connected": session.is_connected,
            "attached_via_cdp": session.attached_via_cdp,
            "tabs": [t.model_dump(mode="json") for t in tabs],
        }

    def _resolve_context_parent(self, objective: str, parent_task_id: str | None) -> TaskState | None:
        if parent_task_id:
            return self.get_task(parent_task_id)
        if not looks_like_followup(objective):
            return None
        completed = [
            t.state
            for t in self._tasks.values()
            if t.state.status == TaskStatus.COMPLETED
        ]
        return completed[-1] if completed else None

    def list_tasks(self) -> list[TaskState]:
        return [t.state for t in self._tasks.values()]

    def get_task(self, task_id: str) -> TaskState | None:
        managed = self._tasks.get(task_id)
        return managed.state if managed else None

    async def _broadcast(self, managed: _ManagedTask, event: dict[str, Any]) -> None:
        for queue in list(managed.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("Dropping WS event for slow subscriber on task %s", managed.state.task_id)

    def subscribe(self, task_id: str) -> asyncio.Queue[dict[str, Any]] | None:
        managed = self._tasks.get(task_id)
        if managed is None:
            return None
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        managed.subscribers.add(queue)
        return queue

    def unsubscribe(self, task_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        managed = self._tasks.get(task_id)
        if managed is not None:
            managed.subscribers.discard(queue)

    def _uses_windows_selector_loop(self) -> bool:
        return (
            sys.platform == "win32"
            and isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)
        )

    def _stop_worker_loop(self, managed: _ManagedTask) -> None:
        if not managed.close_session_on_finish:
            return
        if managed.worker_loop is not None and managed.worker_loop.is_running():
            managed.worker_loop.call_soon_threadsafe(managed.worker_loop.stop)
        managed.worker_loop = None
        managed.worker_thread = None

    def _ensure_worker_loop(self, name: str) -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
        ready = threading.Event()
        holder: dict[str, asyncio.AbstractEventLoop] = {}

        def _thread_target() -> None:
            proactor_loop = asyncio.ProactorEventLoop()
            asyncio.set_event_loop(proactor_loop)
            holder["loop"] = proactor_loop
            ready.set()
            try:
                proactor_loop.run_forever()
            finally:
                pending = asyncio.all_tasks(proactor_loop)
                for t in pending:
                    t.cancel()
                if pending:
                    proactor_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                proactor_loop.close()

        thread = threading.Thread(target=_thread_target, name=name, daemon=True)
        thread.start()
        ready.wait(timeout=5.0)
        return holder["loop"], thread

    def _spawn_runner(
        self,
        managed: _ManagedTask,
        coro_factory: Callable[[Callable[[dict[str, Any]], Coroutine[Any, Any, None]]], Coroutine[Any, Any, None]],
    ) -> None:
        """Run a task coroutine on the current loop, or on a ProactorEventLoop thread on Windows --reload.

        When `keep_tabs_open=True`, all tasks sharing `self._shared_session` run on
        `self._shared_worker_loop` so Playwright futures never cross event loops.
        """
        main_loop = asyncio.get_running_loop()

        if not self._uses_windows_selector_loop():
            async def _broadcast_same_loop(ev: dict[str, Any]) -> None:
                await self._broadcast(managed, ev)

            managed.emit_ref["fn"] = _broadcast_same_loop
            managed.runner = main_loop.create_task(coro_factory(_broadcast_same_loop))
            return

        async def _broadcast_threadsafe(ev: dict[str, Any]) -> None:
            future = asyncio.run_coroutine_threadsafe(self._broadcast(managed, ev), main_loop)
            await asyncio.wrap_future(future)

        managed.emit_ref["fn"] = _broadcast_threadsafe

        if not managed.close_session_on_finish:
            if self._shared_worker_loop is None or not self._shared_worker_loop.is_running():
                self._shared_worker_loop, self._shared_worker_thread = self._ensure_worker_loop("deepdive-shared-browser")
            target_loop = self._shared_worker_loop
        else:
            if managed.worker_loop is None or not managed.worker_loop.is_running():
                managed.worker_loop, managed.worker_thread = self._ensure_worker_loop(
                    f"deepdive-task-{managed.state.task_id}"
                )
            target_loop = managed.worker_loop

        assert target_loop is not None
        asyncio.run_coroutine_threadsafe(coro_factory(_broadcast_threadsafe), target_loop)

    async def create_and_start_task(
        self,
        *,
        objective: str,
        start_url: str | None = None,
        max_steps: int = 15,
        tab_strategy: TabStrategy | None = None,
        parent_task_id: str | None = None,
        keep_tabs_open: bool | None = None,
    ) -> TaskState:
        task_id = uuid.uuid4().hex[:12]
        resolved_strategy = tab_strategy or detect_tab_strategy(objective)
        parent = self._resolve_context_parent(objective, parent_task_id)
        context_summary = None
        if parent is not None:
            context_summary = (
                f"Prior task ({parent.task_id}): {parent.objective}\n"
                f"Prior URL: {parent.current_url}\n"
                f"Prior answer: {(parent.final_answer or '')[:600]}"
            )

        state = TaskState(
            task_id=task_id,
            objective=objective,
            max_steps=max_steps,
            tab_strategy=resolved_strategy,
            parent_task_id=parent.task_id if parent else None,
            context_summary=context_summary,
        )

        # Reuse shared session when keep_tabs_open is enabled so tabs stay alive across tasks.
        should_keep_open = self._keep_tabs_open if keep_tabs_open is None else keep_tabs_open
        if should_keep_open and self._shared_session is not None and self._shared_session.is_connected:
            session = self._shared_session
        else:
            session = self._session_factory()
            if should_keep_open:
                self._shared_session = session

        observer = PageObserver()
        executor = ActionExecutor()
        permissions = PermissionEngine(policy=self._policy_factory())
        decider = self._decider_factory()

        emit_ref: dict[str, Callable[[dict[str, Any]], Coroutine[Any, Any, None]]] = {}

        async def _on_event(event: dict[str, Any]) -> None:
            emitter = emit_ref.get("fn")
            if emitter is not None:
                await emitter(event)

        loop = AgentLoop(
            session=session,
            observer=observer,
            executor=executor,
            permissions=permissions,
            decider=decider,
            on_event=_on_event,
        )
        managed = _ManagedTask(
            state=state,
            loop=loop,
            session=session,
            close_session_on_finish=not should_keep_open,
            emit_ref=emit_ref,
        )
        self._tasks[task_id] = managed

        async def _runner(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            emit_ref["fn"] = emit_fn
            assigned_tab_id: str | None = None
            try:
                await session.start()
                # Assign tab based on resolved strategy while respecting ownership.
                if resolved_strategy == "new_tab" or resolved_strategy == "multi_tab":
                    page = await session.new_tab(owner="agent", task_id=task_id, focus=True)
                    rec = session.tab_registry.register(page, owner="agent", task_id=task_id)
                else:
                    page = await session.get_active_page()
                    rec = session.tab_registry.register(page, owner="user")
                    if rec.assigned_task_id is None:
                        session.tab_registry.assign_task(rec.tab_id, task_id)
                    else:
                        # Active tab is busy with another task: isolate into a new agent tab.
                        page = await session.new_tab(owner="agent", task_id=task_id, focus=False)
                        rec = session.tab_registry.register(page, owner="agent", task_id=task_id)
                assigned_tab_id = rec.tab_id
                state.assigned_tab_id = assigned_tab_id

                tab_lock = session.tab_registry.get_lock(assigned_tab_id)
                loop.browser_context = TaskBrowserContext(
                    session=session,
                    task_id=task_id,
                    tab_id=assigned_tab_id,
                    page=page,
                    lock=tab_lock,
                )
                async with tab_lock:
                    if start_url:
                        from app.browser.actions import NavigateAction
                        perm = permissions.evaluate(NavigateAction(url=start_url), task_id=task_id)
                        if perm.status.value == "allow":
                            res = await executor.execute(
                                session,
                                NavigateAction(url=start_url),
                                target_page=page,
                                requesting_task_id=task_id,
                            )
                            state.current_url = res.url_after
                        else:
                            state.status = TaskStatus.FAILED
                            state.error = f"Start URL blocked: {perm.reason}"
                            await emit_fn({"event": "task_failed", "task_id": task_id, "status": state.status.value, "error": state.error})
                            return

                    await loop.run(state, cancel_event=managed.cancel_event)
            except Exception as exc:
                logger.exception("Task %s crashed", task_id)
                state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({"event": "task_failed", "task_id": task_id, "status": state.status.value, "error": state.error})
            finally:
                if assigned_tab_id is not None and state.status not in {TaskStatus.AWAITING_APPROVAL, TaskStatus.AWAITING_USER}:
                    session.tab_registry.release_task(assigned_tab_id, task_id)
                # Keep browser + tabs + worker loop alive when keep_tabs_open=True or paused.
                if state.status not in {TaskStatus.AWAITING_APPROVAL, TaskStatus.AWAITING_USER}:
                    if managed.close_session_on_finish:
                        await session.close()
                        self._stop_worker_loop(managed)

        self._spawn_runner(managed, _runner)
        return state

    async def approve_or_reject(self, task_id: str, *, approved: bool) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        state = managed.state
        if state.status != TaskStatus.AWAITING_APPROVAL or state.pending_approval is None:
            raise ValueError(f"Task '{task_id}' is not awaiting approval (status={state.status.value}).")

        if not approved:
            state.pending_approval = None
            state.status = TaskStatus.CANCELLED
            state.error = "User rejected the sensitive action."
            state.touch()
            await self._broadcast(
                managed,
                {"event": "approval_rejected", "task_id": task_id, "status": state.status.value},
            )
            if managed.close_session_on_finish:
                await managed.session.close()
            self._stop_worker_loop(managed)
            return state

        token_id = state.pending_approval.token_id

        async def _resume(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            try:
                await managed.loop.run(
                    state,
                    cancel_event=managed.cancel_event,
                    approval_token_id=token_id,
                )
            except Exception as exc:
                logger.exception("Task %s failed after approval", task_id)
                state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({"event": "task_failed", "task_id": task_id, "status": state.status.value, "error": state.error})
            finally:
                if state.status not in {TaskStatus.AWAITING_APPROVAL, TaskStatus.AWAITING_USER}:
                    if managed.close_session_on_finish:
                        await managed.session.close()
                    self._stop_worker_loop(managed)

        self._spawn_runner(managed, _resume)
        return state

    async def resume_after_user(self, task_id: str, *, user_response: str | None = None) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        state = managed.state
        if state.status != TaskStatus.AWAITING_USER:
            raise ValueError(f"Task '{task_id}' is not awaiting user input (status={state.status.value}).")

        async def _resume_user(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            managed.emit_ref["fn"] = emit_fn
            try:
                await managed.loop.run(
                    state,
                    cancel_event=managed.cancel_event,
                    user_response=user_response or "User completed manual step; continue the task.",
                )
            except Exception as exc:
                logger.exception("Task %s failed after user resume", task_id)
                state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({"event": "task_failed", "task_id": task_id, "status": state.status.value, "error": state.error})
            finally:
                if state.assigned_tab_id is not None and state.status not in {TaskStatus.AWAITING_APPROVAL, TaskStatus.AWAITING_USER}:
                    managed.session.tab_registry.release_task(state.assigned_tab_id, task_id)
                if state.status not in {TaskStatus.AWAITING_APPROVAL, TaskStatus.AWAITING_USER}:
                    if managed.close_session_on_finish:
                        await managed.session.close()
                        self._stop_worker_loop(managed)

        self._spawn_runner(managed, _resume_user)
        return state

    async def cancel_task(self, task_id: str) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        managed.cancel_event.set()
        if managed.state.status in {
            TaskStatus.PENDING,
            TaskStatus.AWAITING_APPROVAL,
            TaskStatus.AWAITING_USER,
        }:
            managed.state.status = TaskStatus.CANCELLED
            managed.state.pending_approval = None
            managed.state.touch()
            await self._broadcast(
                managed,
                {"event": "task_cancelled", "task_id": task_id, "status": managed.state.status.value},
            )
            if managed.close_session_on_finish:
                await managed.session.close()
            self._stop_worker_loop(managed)
        return managed.state
