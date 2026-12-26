import asyncio
import logging
import re
import sys
import threading
import uuid
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from app.agent.loop import AgentLoop
from app.agent.provider import ActionDecider, create_action_decider
from app.agent.state import TERMINAL_TASK_STATUSES, TaskState, TaskStatus
from app.browser import (
    ActionExecutor,
    BrowserAdapter,
    BrowserSession,
    ExtensionBridge,
    ExtensionBrowserAdapter,
    PageObserver,
    PlaywrightBrowserAdapter,
    TaskBrowserContext,
)
from app.browser.tab_manager import TabStrategy, detect_tab_strategy, looks_like_followup
from app.config import get_settings
from app.permissions import PermissionAuditEntry, PermissionEngine, PermissionPolicy

logger = logging.getLogger(__name__)

_PAUSED_STATUSES = frozenset({
    TaskStatus.AWAITING_APPROVAL,
    TaskStatus.AWAITING_USER,
    TaskStatus.PAUSED,
    TaskStatus.INTERRUPTED,
})


@dataclass
class _ManagedTask:
    state: TaskState
    loop: AgentLoop
    session: BrowserSession | None = None
    adapter: BrowserAdapter | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    instruction_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    runner: asyncio.Task[None] | None = None
    runner_loop: asyncio.AbstractEventLoop | None = None
    subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)
    close_session_on_finish: bool = True
    # Dedicated ProactorEventLoop thread kept alive across approval pauses on Windows --reload.
    worker_loop: asyncio.AbstractEventLoop | None = None
    worker_thread: threading.Thread | None = None
    emit_ref: dict[str, Callable[[dict[str, Any]], Coroutine[Any, Any, None]]] = field(default_factory=dict)
    pending_start_url: str | None = None
    resolved_strategy: TabStrategy = "reuse_active"
    audit_archived: bool = False
    persisted_audit_count: int = 0
    last_approval_id: str | None = None


_URL_IN_OBJECTIVE_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def _normalize_url_for_match(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _extract_target_url(objective: str, start_url: str | None) -> str | None:
    if start_url and start_url.strip():
        return start_url.strip()
    match = _URL_IN_OBJECTIVE_RE.search(objective or "")
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)")


_TAB_MATCH_STOPWORDS = frozenset({
    "open", "using", "existing", "browser", "current", "active", "same", "this",
    "that", "with", "from", "into", "find", "search", "send", "make", "tell",
    "read", "show", "give", "what", "when", "where", "which", "please", "then",
    "after", "before", "approval", "message", "email", "mail", "contact", "chat",
    "conversation", "page", "site", "website", "window", "tabs", "create", "close",
    "navigate", "click", "type", "check", "verify", "random", "funny", "about",
})


def _extract_site_keywords(objective: str) -> list[str]:
    tokens = re.findall(r"[a-zA-Z0-9]{4,}", (objective or "").lower())
    seen: list[str] = []
    for tok in tokens:
        if tok in _TAB_MATCH_STOPWORDS:
            continue
        if tok not in seen:
            seen.append(tok)
    return seen


def _select_reusable_extension_tab(
    tabs: list[Any],
    *,
    objective: str,
    start_url: str | None,
    resolved_strategy: TabStrategy,
) -> Any | None:
    """Pick an idle tab to reuse in extension mode without hijacking busy tasks.

    - Never selects a tab whose `assigned_task_id` is already set.
    - Prefers exact URL match, then same-host path prefix, then same host.
    - When no explicit URL is present, matches an idle tab whose hostname or title
      contains an app/site keyword mentioned in the objective (e.g. "WhatsApp", "Gmail").
    - Falls back to the active idle tab only for `reuse_active`.
    """
    idle_tabs = [t for t in tabs if getattr(t, "assigned_task_id", None) is None]
    if not idle_tabs:
        return None

    target_url = _extract_target_url(objective, start_url)
    if target_url:
        norm_target = _normalize_url_for_match(target_url)
        parsed_target = urlparse(target_url)
        target_host = (parsed_target.hostname or "").lower()
        target_path = (parsed_target.path or "/").rstrip("/").lower()

        exact = next(
            (t for t in idle_tabs if _normalize_url_for_match(getattr(t, "url", "")) == norm_target),
            None,
        )
        if exact is not None:
            return exact

        if target_host:
            same_prefix = next(
                (
                    t
                    for t in idle_tabs
                    if (urlparse(getattr(t, "url", "")).hostname or "").lower() == target_host
                    and (urlparse(getattr(t, "url", "")).path or "/").rstrip("/").lower().startswith(target_path)
                ),
                None,
            )
            if same_prefix is not None:
                return same_prefix

            same_host = next(
                (
                    t
                    for t in idle_tabs
                    if (urlparse(getattr(t, "url", "")).hostname or "").lower() == target_host
                ),
                None,
            )
            if same_host is not None:
                return same_host

    # No explicit URL match: match idle tab by hostname/title keyword from the objective.
    keywords = _extract_site_keywords(objective)
    if keywords:
        best_tab = None
        best_score = 0
        for t in idle_tabs:
            host = (urlparse(getattr(t, "url", "")).hostname or "").lower()
            title = (getattr(t, "title", "") or "").lower()
            score = 0
            for kw in keywords:
                if kw in host:
                    score += 3
                elif kw in title:
                    score += 2
            if score > best_score:
                best_score = score
                best_tab = t
        if best_tab is not None and best_score >= 2:
            return best_tab

    if resolved_strategy == "reuse_active":
        active_idle = next((t for t in idle_tabs if getattr(t, "active", False)), None)
        if active_idle is not None:
            return active_idle

    return None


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
        extension_bridge_getter: Callable[[], ExtensionBridge] | None = None,
        browser_mode: str | None = None,
        keep_tabs_open: bool = True,
        max_concurrent_tasks: int | None = None,
        max_retained_tasks: int | None = None,
    ) -> None:
        cfg = get_settings()
        self._decider_factory = decider_factory or (lambda: create_action_decider(get_settings()))
        self._session_factory = session_factory or _default_session_factory
        self._policy_factory = policy_factory or PermissionPolicy
        self._extension_bridge_getter = extension_bridge_getter
        self._browser_mode_override = browser_mode.strip().lower() if browser_mode else None
        self._keep_tabs_open = keep_tabs_open
        self._max_concurrent_tasks = max(
            1, max_concurrent_tasks if max_concurrent_tasks is not None else cfg.max_concurrent_tasks
        )
        self._max_retained_tasks = max(
            1, max_retained_tasks if max_retained_tasks is not None else cfg.max_retained_tasks
        )
        self._shared_session: BrowserSession | None = None
        self._shared_session_lock: asyncio.Lock | None = None
        self._shared_session_lock_loop: asyncio.AbstractEventLoop | None = None
        self._shared_worker_loop: asyncio.AbstractEventLoop | None = None
        self._shared_worker_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._active_task_ids: set[str] = set()
        self._queued_tasks: deque[_ManagedTask] = deque()
        self._tasks: dict[str, _ManagedTask] = {}
        self._archived_audit_log: list[PermissionAuditEntry] = []
        self._popup_subscribed_bridges: set[int] = set()
        self._event_bus: Any | None = None
        self._repo: Any | None = None

    def attach_event_bus(self, event_bus: Any) -> None:
        self._event_bus = event_bus

    def attach_repository(self, repo: Any) -> None:
        self._repo = repo

    async def load_persisted_tasks(self, *, limit: int = 200) -> int:
        """Load recovered tasks from PostgreSQL into memory so GET /api/tasks includes history."""
        if self._repo is None:
            return 0
        rows = await self._repo.list_tasks(limit=limit)
        loaded = 0
        for row in rows:
            if row.id in self._tasks:
                continue
            try:
                status = TaskStatus(row.status)
            except ValueError:
                status = TaskStatus.FAILED
            state = TaskState(
                task_id=row.id,
                objective=row.objective,
                status=status,
                assigned_tab_id=row.assigned_tab_id,
                current_url=row.current_url or "",
                final_answer=row.result,
                error=row.error or row.interruption_reason,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
            state.metrics.total_steps = row.current_step or 0
            dummy_loop = AgentLoop(
                adapter=PlaywrightBrowserAdapter(session=BrowserSession(headless=True)),
                permissions=PermissionEngine(policy=self._policy_factory()),
                decider=self._decider_factory(),
            )
            self._tasks[row.id] = _ManagedTask(
                state=state,
                loop=dummy_loop,
                close_session_on_finish=False,
                audit_archived=True,
            )
            loaded += 1
        return loaded

    async def _flush_audit_logs(self, managed: _ManagedTask) -> None:
        if self._repo is None or managed.loop is None:
            return
        log = managed.loop.permissions.audit_log
        if managed.persisted_audit_count >= len(log):
            return
        new_entries = log[managed.persisted_audit_count :]
        for entry in new_entries:
            try:
                await self._repo.append_audit_log(
                    task_id=entry.task_id or managed.state.task_id,
                    category=entry.category.value,
                    action=entry.action_name,
                    decision=entry.status.value,
                    rule_id=entry.rule_id,
                    reason=entry.reason,
                    payload_hash=entry.payload_hash,
                    page_url=entry.page_url,
                )
            except Exception as exc:
                logger.warning("Failed to persist audit entry for task %s: %s", managed.state.task_id, exc)
                break
            managed.persisted_audit_count += 1

    async def _persist_broadcast_event(self, managed: _ManagedTask, event: dict[str, Any], event_id: str) -> None:
        if self._repo is None:
            return
        ev_type = str(event.get("event") or "task_updated")
        task_id = managed.state.task_id
        step_num = int(event.get("step") or len(managed.state.history))
        safe_data = {
            k: v
            for k, v in event.items()
            if k not in {"event", "task_id", "status", "step", "current_url", "screenshot_b64"}
        }
        try:
            await self._repo.append_event(
                task_id=task_id,
                event_type=ev_type,
                message=str(event.get("error") or event.get("summary") or ev_type),
                step_number=step_num,
                data=safe_data,
                event_id=event_id,
            )
            if ev_type == "task_started":
                await self._repo.update_task(
                    task_id,
                    status="running",
                    assigned_tab_id=managed.state.assigned_tab_id,
                    current_url=managed.state.current_url,
                    started_at=datetime.now(timezone.utc),
                )
            elif ev_type == "awaiting_approval" and managed.state.pending_approval is not None:
                pa = managed.state.pending_approval
                appr_id = f"appr_{uuid.uuid4().hex[:12]}"
                ttl = managed.loop.permissions.policy.approval_ttl_seconds
                await self._repo.create_approval(
                    approval_id=appr_id,
                    raw_token=pa.token_id,
                    task_id=task_id,
                    requested_action=pa.action,
                    payload_hash=pa.payload_hash,
                    expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
                    metadata={"rule_id": pa.rule_id, "reason": pa.reason, "page_url": pa.page_url},
                )
                managed.last_approval_id = appr_id
                await self._repo.update_task(
                    task_id,
                    status="awaiting_approval",
                    current_step=step_num,
                    assigned_tab_id=managed.state.assigned_tab_id,
                    current_url=managed.state.current_url,
                )
            elif ev_type in {"step_completed", "step_error", "action_blocked", "awaiting_user"}:
                await self._repo.update_task(
                    task_id,
                    status=managed.state.status.value,
                    current_step=step_num,
                    assigned_tab_id=managed.state.assigned_tab_id,
                    current_url=managed.state.current_url,
                )
            await self._flush_audit_logs(managed)
        except Exception as exc:
            logger.warning("Failed to persist event '%s' for task %s: %s", ev_type, task_id, exc)

    def _publish_global(self, event_type: str, state: TaskState, *, event_id: str | None = None, **data: Any) -> None:
        if self._event_bus is None:
            return
        try:
            self._event_bus.publish(
                event_type=event_type,
                task_id=state.task_id,
                event_id=event_id,
                data={
                    "status": state.status.value,
                    "step": len(state.history),
                    "current_url": state.current_url,
                    **data,
                },
            )
        except Exception as exc:
            logger.debug("Ignored global event publish error: %s", exc)

    def _ensure_bridge_popup_listener(self, bridge: ExtensionBridge) -> None:
        bid = id(bridge)
        if bid in self._popup_subscribed_bridges:
            return
        self._popup_subscribed_bridges.add(bid)
        bridge.on_popup(self._handle_extension_popup)

    def _handle_extension_popup(self, payload: dict[str, Any]) -> None:
        """Rebind a task's assigned_tab_id strictly when its own tab opens a popup."""
        task_id = payload.get("task_id")
        opener_tab_id = payload.get("opener_tab_id")
        new_tab_id = payload.get("tab_id")
        if not task_id or not new_tab_id:
            return
        managed = self._tasks.get(str(task_id))
        if managed is None or managed.state.status in TERMINAL_TASK_STATUSES:
            return
        # Only rebind when opener matches the task's currently assigned tab (prevent cross-task hijack).
        if opener_tab_id and managed.state.assigned_tab_id and managed.state.assigned_tab_id != opener_tab_id:
            logger.warning(
                "Ignoring popup_created for task %s: opener %s != assigned %s",
                task_id,
                opener_tab_id,
                managed.state.assigned_tab_id,
            )
            return
        managed.state.assigned_tab_id = str(new_tab_id)
        if payload.get("url"):
            managed.state.current_url = str(payload["url"])
        managed.state.touch()

    def _get_session_init_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._shared_session_lock is None or self._shared_session_lock_loop is not loop:
            self._shared_session_lock = asyncio.Lock()
            self._shared_session_lock_loop = loop
        return self._shared_session_lock

    async def _get_or_create_shared_session(self) -> BrowserSession:
        """Synchronized, idempotent creation of the shared browser session."""
        async with self._get_session_init_lock():
            if self._shared_session is not None:
                return self._shared_session
            session = self._session_factory()
            self._shared_session = session
            return session

    def get_shared_session(self) -> BrowserSession | None:
        if self._shared_session is not None and self._shared_session.is_connected:
            return self._shared_session
        return None

    def get_audit_log(self) -> list[PermissionAuditEntry]:
        """Return archived + live permission audit entries across all tasks."""
        entries = list(self._archived_audit_log)
        for managed in list(self._tasks.values()):
            if not managed.audit_archived:
                entries.extend(managed.loop.permissions.audit_log)
        return entries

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
        ev_type = str(event.get("event") or "task_updated")
        event_id = uuid.uuid4().hex
        await self._persist_broadcast_event(managed, event, event_id)
        self._publish_global(
            ev_type,
            managed.state,
            event_id=event_id,
            **{k: v for k, v in event.items() if k not in {"event", "task_id", "status", "step", "current_url"}},
        )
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

    def _signal_cancel_event(self, managed: _ManagedTask) -> None:
        """Thread-safely set `managed.cancel_event` on its owning event loop."""
        target_loop = managed.runner_loop
        if target_loop is None or not target_loop.is_running():
            managed.cancel_event.set()
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is target_loop:
            managed.cancel_event.set()
        else:
            target_loop.call_soon_threadsafe(managed.cancel_event.set)

    def _archive_audit(self, managed: _ManagedTask) -> None:
        if not managed.audit_archived:
            self._archived_audit_log.extend(managed.loop.permissions.audit_log)
            managed.audit_archived = True

    def _evict_completed_tasks(self) -> None:
        """Keep at most `_max_retained_tasks` terminal tasks in memory without losing audit logs."""
        with self._state_lock:
            if len(self._tasks) <= self._max_retained_tasks:
                return
            candidates = [
                m
                for m in self._tasks.values()
                if m.state.status in TERMINAL_TASK_STATUSES
                and m.state.pending_approval is None
                and m.state.task_id not in self._active_task_ids
            ]
            candidates.sort(key=lambda m: m.state.updated_at)
            excess = len(self._tasks) - self._max_retained_tasks
            for managed in candidates[:excess]:
                self._archive_audit(managed)
                self._tasks.pop(managed.state.task_id, None)

    def resolved_browser_mode(self) -> str:
        raw = (self._browser_mode_override or get_settings().browser_mode or "managed").strip().lower()
        if raw in {"playwright", "managed"}:
            return "playwright"
        if raw in {"cdp", "extension"}:
            return raw
        raise ValueError(f"Unsupported BROWSER_MODE '{raw}'. Expected 'playwright', 'managed', 'cdp', or 'extension'.")

    def _release_task_resources(self, managed: _ManagedTask) -> None:
        """Idempotently release tab locks/reservations and non-shared sessions for a finished task."""
        task_id = managed.state.task_id
        with self._state_lock:
            self._active_task_ids.discard(task_id)
        if managed.state.status not in _PAUSED_STATUSES:
            if managed.session is not None:
                managed.session.tab_registry.release_all_for_task(task_id)
            if managed.state.status in TERMINAL_TASK_STATUSES:
                self._evict_completed_tasks()

    async def _finalize_task(self, managed: _ManagedTask) -> None:
        task_id = managed.state.task_id
        with self._state_lock:
            self._active_task_ids.discard(task_id)

        if self._repo is not None:
            try:
                is_terminal = managed.state.status in TERMINAL_TASK_STATUSES
                await self._repo.update_task(
                    task_id,
                    status=managed.state.status.value,
                    current_step=len(managed.state.history),
                    assigned_tab_id=managed.state.assigned_tab_id,
                    current_url=managed.state.current_url,
                    result=managed.state.final_answer,
                    error=managed.state.error,
                    interruption_reason=managed.state.error if managed.state.status == TaskStatus.INTERRUPTED else None,
                    completed_at=datetime.now(timezone.utc) if is_terminal else None,
                )
                await self._flush_audit_logs(managed)
            except Exception as exc:
                logger.warning("Failed to persist final state for task %s: %s", task_id, exc)

        if managed.state.status not in _PAUSED_STATUSES:
            if managed.session is not None:
                managed.session.tab_registry.release_all_for_task(task_id)
                if managed.close_session_on_finish:
                    await managed.session.close()
                    self._stop_worker_loop(managed)
            elif managed.adapter is not None:
                await managed.adapter.release_task_tabs(task_id)
            if managed.state.status in TERMINAL_TASK_STATUSES:
                self._evict_completed_tasks()

        await self._drain_queued_tasks()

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

        if managed.session is None or not self._uses_windows_selector_loop():
            async def _broadcast_same_loop(ev: dict[str, Any]) -> None:
                await self._broadcast(managed, ev)

            managed.runner_loop = main_loop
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
        managed.runner_loop = target_loop
        asyncio.run_coroutine_threadsafe(coro_factory(_broadcast_threadsafe), target_loop)

    def _build_initial_runner(
        self, managed: _ManagedTask
    ) -> Callable[[Callable[[dict[str, Any]], Coroutine[Any, Any, None]]], Coroutine[Any, Any, None]]:
        state = managed.state
        task_id = state.task_id
        session = managed.session
        loop = managed.loop
        resolved_strategy = managed.resolved_strategy
        start_url = managed.pending_start_url
        permissions = loop.permissions
        executor = loop.executor

        async def _runner(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            managed.emit_ref["fn"] = emit_fn
            assigned_tab_id: str | None = None
            adapter = managed.adapter
            try:
                # Extension mode: execute directly through ExtensionBrowserAdapter (never launch Chromium).
                if session is None and adapter is not None:
                    if not adapter.is_connected:
                        raise ConnectionError(
                            "Browser extension is not connected. Open Brave/Chrome with the DEEPDIVE extension enabled."
                        )
                    safe_start_url = None
                    if start_url:
                        from app.browser.actions import NavigateAction
                        perm = permissions.evaluate(NavigateAction(url=start_url), task_id=task_id)
                        if perm.status.value != "allow":
                            state.status = TaskStatus.FAILED
                            state.error = f"Start URL blocked: {perm.reason}"
                            state.touch()
                            await emit_fn({
                                "event": "task_failed",
                                "task_id": task_id,
                                "status": state.status.value,
                                "error": state.error,
                            })
                            return
                        safe_start_url = start_url
                    tab = None
                    if resolved_strategy in {"reuse_active", "reuse_existing"}:
                        try:
                            existing_tabs = await adapter.get_tabs()
                            tab = _select_reusable_extension_tab(
                                existing_tabs,
                                objective=state.objective,
                                start_url=safe_start_url,
                                resolved_strategy=resolved_strategy,
                            )
                        except Exception as exc:
                            logger.warning("Extension get_tabs failed during tab reuse check: %s", exc)
                            tab = None
                    if tab is None:
                        tab = await adapter.create_tab(safe_start_url, task_id=task_id, focus=False)
                    assigned_tab_id = tab.tab_id
                    state.assigned_tab_id = assigned_tab_id
                    state.current_url = tab.url
                    await loop.run(
                        state,
                        cancel_event=managed.cancel_event,
                        instruction_queue=managed.instruction_queue,
                    )
                    return

                assert session is not None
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
                            state.touch()
                            await emit_fn({
                                "event": "task_failed",
                                "task_id": task_id,
                                "status": state.status.value,
                                "error": state.error,
                            })
                            return

                    await loop.run(
                        state,
                        cancel_event=managed.cancel_event,
                        instruction_queue=managed.instruction_queue,
                    )
            except Exception as exc:
                logger.exception("Task %s crashed", task_id)
                connected = session.is_connected if session is not None else (adapter.is_connected if adapter is not None else False)
                if not connected:
                    state.status = TaskStatus.INTERRUPTED
                else:
                    state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({
                    "event": "task_failed",
                    "task_id": task_id,
                    "status": state.status.value,
                    "error": state.error,
                })
            finally:
                await self._finalize_task(managed)

        return _runner

    async def _drain_queued_tasks(self) -> None:
        to_start: list[_ManagedTask] = []
        with self._state_lock:
            while self._queued_tasks and len(self._active_task_ids) < self._max_concurrent_tasks:
                candidate = self._queued_tasks.popleft()
                if candidate.state.status != TaskStatus.QUEUED:
                    continue
                self._active_task_ids.add(candidate.state.task_id)
                to_start.append(candidate)
        for managed in to_start:
            self._spawn_runner(managed, self._build_initial_runner(managed))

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

        mode = self.resolved_browser_mode()
        should_keep_open = self._keep_tabs_open if keep_tabs_open is None else keep_tabs_open

        session: BrowserSession | None = None
        adapter: BrowserAdapter | None = None
        if mode == "extension":
            if self._extension_bridge_getter is None:
                from app.api.extension import get_default_bridge
                bridge = get_default_bridge()
            else:
                bridge = self._extension_bridge_getter()
            if not bridge.is_connected:
                raise ConnectionError(
                    "BROWSER_MODE=extension is enabled, but no browser extension is connected. "
                    "Open Brave/Chrome/Edge with the DEEPDIVE extension enabled and wait for 'Bridge online'."
                )
            self._ensure_bridge_popup_listener(bridge)
            adapter = ExtensionBrowserAdapter(bridge)
            should_keep_open = True
        else:
            # Reuse shared session when keep_tabs_open is enabled so tabs stay alive across tasks.
            if should_keep_open:
                session = await self._get_or_create_shared_session()
            else:
                session = self._session_factory()
            adapter = PlaywrightBrowserAdapter(session=session)

        observer = PageObserver()
        executor = ActionExecutor()
        if isinstance(adapter, PlaywrightBrowserAdapter):
            adapter.observer = observer
            adapter.executor = executor
        permissions = PermissionEngine(policy=self._policy_factory())
        decider = self._decider_factory()

        emit_ref: dict[str, Callable[[dict[str, Any]], Coroutine[Any, Any, None]]] = {}

        async def _on_event(event: dict[str, Any]) -> None:
            emitter = emit_ref.get("fn")
            if emitter is not None:
                await emitter(event)

        loop = AgentLoop(
            adapter=adapter,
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
            adapter=adapter,
            close_session_on_finish=(session is not None and not should_keep_open),
            emit_ref=emit_ref,
            pending_start_url=start_url,
            resolved_strategy=resolved_strategy,
        )

        start_now = False
        with self._state_lock:
            self._tasks[task_id] = managed
            if len(self._active_task_ids) < self._max_concurrent_tasks:
                self._active_task_ids.add(task_id)
                start_now = True
            else:
                state.status = TaskStatus.QUEUED
                state.touch()
                self._queued_tasks.append(managed)

        if self._repo is not None:
            try:
                await self._repo.create_task(
                    task_id=state.task_id,
                    objective=state.objective,
                    status=state.status.value,
                    browser_mode=mode,
                )
                await self._repo.append_event(
                    task_id=state.task_id,
                    event_type="task_created" if start_now else "task_queued",
                    message=state.objective[:200],
                    step_number=0,
                    data={"status": state.status.value, "browser_mode": mode},
                )
            except Exception as exc:
                logger.warning("Failed to persist task %s: %s", state.task_id, exc)

        if start_now:
            self._publish_global("task_created", state, objective=state.objective)
            self._spawn_runner(managed, self._build_initial_runner(managed))
        else:
            self._publish_global("task_queued", state, objective=state.objective)
        return state

    async def add_instruction(self, task_id: str, instruction: str) -> TaskState:
        """Queue a follow-up instruction to be consumed safely between agent steps."""
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if managed.state.status in TERMINAL_TASK_STATUSES:
            raise ValueError(
                f"Cannot add instruction to terminal task '{task_id}' (status={managed.state.status.value})."
            )
        cleaned = instruction.strip()
        if not cleaned:
            raise ValueError("Instruction cannot be empty.")

        target_loop = managed.runner_loop
        if target_loop is not None and target_loop.is_running():
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if current_loop is target_loop:
                managed.instruction_queue.put_nowait(cleaned)
            else:
                target_loop.call_soon_threadsafe(managed.instruction_queue.put_nowait, cleaned)
        else:
            managed.instruction_queue.put_nowait(cleaned)
        return managed.state

    async def approve_or_reject(self, task_id: str, *, approved: bool) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        state = managed.state
        if state.status != TaskStatus.AWAITING_APPROVAL or state.pending_approval is None:
            raise ValueError(f"Task '{task_id}' is not awaiting approval (status={state.status.value}).")

        if self._repo is not None and managed.last_approval_id is not None:
            try:
                await self._repo.resolve_approval(
                    managed.last_approval_id,
                    status="approved" if approved else "rejected",
                    resolved_by="user",
                )
            except Exception as exc:
                logger.warning("Failed to resolve approval %s in DB: %s", managed.last_approval_id, exc)

        if not approved:
            state.pending_approval = None
            state.status = TaskStatus.CANCELLED
            state.error = "User rejected the sensitive action."
            state.touch()
            await self._broadcast(
                managed,
                {"event": "approval_rejected", "task_id": task_id, "status": state.status.value},
            )
            await self._finalize_task(managed)
            return state

        token_id = state.pending_approval.token_id

        with self._state_lock:
            self._active_task_ids.add(task_id)

        async def _resume(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            managed.emit_ref["fn"] = emit_fn
            tab_lock: asyncio.Lock | None = None
            if managed.loop.browser_context is not None:
                tab_lock = managed.loop.browser_context.lock
            try:
                if tab_lock is not None:
                    async with tab_lock:
                        await managed.loop.run(
                            state,
                            cancel_event=managed.cancel_event,
                            approval_token_id=token_id,
                            instruction_queue=managed.instruction_queue,
                        )
                else:
                    await managed.loop.run(
                        state,
                        cancel_event=managed.cancel_event,
                        approval_token_id=token_id,
                        instruction_queue=managed.instruction_queue,
                    )
            except Exception as exc:
                logger.exception("Task %s failed after approval", task_id)
                connected = (
                    managed.session.is_connected
                    if managed.session is not None
                    else (managed.adapter.is_connected if managed.adapter is not None else False)
                )
                if not connected:
                    state.status = TaskStatus.INTERRUPTED
                else:
                    state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({
                    "event": "task_failed",
                    "task_id": task_id,
                    "status": state.status.value,
                    "error": state.error,
                })
            finally:
                await self._finalize_task(managed)

        self._spawn_runner(managed, _resume)
        return state

    async def resume_after_user(self, task_id: str, *, user_response: str | None = None) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        state = managed.state
        if state.status not in {TaskStatus.AWAITING_USER, TaskStatus.PAUSED, TaskStatus.INTERRUPTED}:
            raise ValueError(f"Task '{task_id}' is not awaiting user input (status={state.status.value}).")

        with self._state_lock:
            self._active_task_ids.add(task_id)

        async def _resume_user(emit_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]) -> None:
            managed.emit_ref["fn"] = emit_fn
            tab_lock: asyncio.Lock | None = None
            if managed.loop.browser_context is not None:
                tab_lock = managed.loop.browser_context.lock
            try:
                if tab_lock is not None:
                    async with tab_lock:
                        await managed.loop.run(
                            state,
                            cancel_event=managed.cancel_event,
                            user_response=user_response or "User completed manual step; continue the task.",
                            instruction_queue=managed.instruction_queue,
                        )
                else:
                    await managed.loop.run(
                        state,
                        cancel_event=managed.cancel_event,
                        user_response=user_response or "User completed manual step; continue the task.",
                        instruction_queue=managed.instruction_queue,
                    )
            except Exception as exc:
                logger.exception("Task %s failed after user resume", task_id)
                connected = (
                    managed.session.is_connected
                    if managed.session is not None
                    else (managed.adapter.is_connected if managed.adapter is not None else False)
                )
                if not connected:
                    state.status = TaskStatus.INTERRUPTED
                else:
                    state.status = TaskStatus.FAILED
                state.error = str(exc)
                state.touch()
                await emit_fn({
                    "event": "task_failed",
                    "task_id": task_id,
                    "status": state.status.value,
                    "error": state.error,
                })
            finally:
                await self._finalize_task(managed)

        self._spawn_runner(managed, _resume_user)
        return state

    async def cancel_task(self, task_id: str) -> TaskState:
        managed = self._tasks.get(task_id)
        if managed is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if managed.state.status in TERMINAL_TASK_STATUSES:
            return managed.state

        self._signal_cancel_event(managed)
        if managed.state.status in {
            TaskStatus.QUEUED,
            TaskStatus.PENDING,
            TaskStatus.PAUSED,
            TaskStatus.AWAITING_APPROVAL,
            TaskStatus.AWAITING_USER,
            TaskStatus.INTERRUPTED,
        }:
            managed.state.status = TaskStatus.CANCELLED
            managed.state.pending_approval = None
            managed.state.touch()
            await self._broadcast(
                managed,
                {"event": "task_cancelled", "task_id": task_id, "status": managed.state.status.value},
            )
            await self._finalize_task(managed)
        return managed.state

    async def shutdown(self) -> None:
        """Gracefully cancel active tasks, close the shared session, and stop worker threads."""
        for task_id in list(self._tasks.keys()):
            managed = self._tasks.get(task_id)
            if managed is not None and managed.state.status not in TERMINAL_TASK_STATUSES:
                try:
                    await self.cancel_task(task_id)
                except Exception:
                    pass
        if self._shared_session is not None:
            try:
                if self._shared_worker_loop is not None and self._shared_worker_loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(
                        self._shared_session.close(), self._shared_worker_loop
                    )
                    await asyncio.wrap_future(fut)
                else:
                    await self._shared_session.close()
            except Exception as exc:
                logger.debug("Ignored error closing shared session on shutdown: %s", exc)
            self._shared_session = None
        if self._shared_worker_loop is not None and self._shared_worker_loop.is_running():
            self._shared_worker_loop.call_soon_threadsafe(self._shared_worker_loop.stop)
        self._shared_worker_loop = None
        self._shared_worker_thread = None
