# Task Management & Real-Time Streaming

Task orchestration is handled by `TaskManager` in `backend/app/agent/manager.py`, exposed via `backend/app/api/tasks.py`.

## Responsibilities of `TaskManager`

1. **Task Lifecycle Management**:
   - Creates `TaskState` records with unique 12-character hex `task_id`s.
   - Tracks `status`: `queued`, `pending`, `running`, `paused`, `awaiting_approval`, `awaiting_user`, `interrupted`, `completed`, `failed`, `cancelled`, with validated transitions (`VALID_TRANSITIONS` / `transition_to`).
   - Stores step timelines, reasoning summaries, token counts, and final extracted results in memory with bounded retention (`max_retained_tasks`, default `200`).
   - Archives `PermissionEngine.audit_log` entries before evicting terminal tasks (`get_audit_log()`), and never evicts active or approval-pending tasks.
2. **Browser Session & Tab Continuity**:
   - Lazily starts and maintains the shared `BrowserSession` under `_shared_session_lock` and `BrowserSession._lifecycle_lock` so concurrent task starts cannot race.
   - Preserves tabs between tasks (`keep_tabs_open=True`) and detects follow-up prompts (`looks_like_followup`) to continue work in the same tab when appropriate.
3. **Concurrency, Locking & Safe Cancellation**:
   - Caps simultaneous active tasks with `max_concurrent_tasks` (default `3`); additional tasks enter `queued` until a slot opens.
   - Uses `TabOwnershipRegistry` (identity-verified page tracking, `reassign_task_tab`, `release_all_for_task`) so two tasks never mutate the same `Page` simultaneously.
   - Each task runs in its own `TaskBrowserContext` with its own `PageObserver`, `ActionExecutor`, and per-tab `asyncio.Lock`.
   - `approve_or_reject` and `resume_after_user` both restore `emit_ref`, acquire the task's tab lock, and idempotently release all task-owned tabs on completion, failure, or cancellation.
   - `cancel_task` signals `cancel_event` via `runner_loop.call_soon_threadsafe` when crossing threads (e.g., Windows `--reload` `SelectorEventLoop` -> `ProactorEventLoop`).
   - `add_instruction(task_id, text)` queues follow-up instructions onto the task's `instruction_queue`, drained safely between agent steps.
4. **Windows Event Loop Compatibility**:
   - On Windows, `TaskManager` runs a persistent background thread with `ProactorEventLoop`.
   - `uvicorn --reload` uses `SelectorEventLoop` on its main thread, which cannot spawn Playwright subprocesses; scheduling task coroutines onto the Proactor thread via `asyncio.run_coroutine_threadsafe` resolves this cleanly.
5. **LLM Concurrency Controls**:
   - `GeminiActionDecider` reuses a single `genai.Client`, performs async exponential backoff (honoring `Retry-After`) only on transient errors, and respects a per-loop `asyncio.Semaphore` capped by `max_concurrent_llm_calls` (default `3`).
6. **WebSocket Event Broadcasting**:
   - Maintains per-task subscriber queues (`subscribers`) and bridges events from the background runner loop to FastAPI WebSocket handlers using `asyncio.run_coroutine_threadsafe`.

---

## WebSocket Event Types (`/ws/tasks/{task_id}`)

| Event Type | Trigger |
|---|---|
| `connected` | Initial snapshot sent on WebSocket connect (`status`, `current_url`, `steps`, `pending_approval`) |
| `task_started` | Task begins execution |
| `step_started` / `observation` | `PageObserver` completes an observation |
| `action_decided` | Gemini returns a `BrowserAction` |
| `action_executed` | `ActionExecutor` finishes + verification result |
| `approval_required` | Category B action pauses execution with `ApprovalRequest` |
| `approval_resolved` | User approves or rejects the pending action |
| `user_input_required` | Agent invokes `ask_user` (e.g., manual login) |
| `task_resumed` | User resumes `AWAITING_USER` task |
| `task_completed` | Objective completed and verified |
| `task_failed` | Error, loop detection, or max-steps reached |
| `task_cancelled` | User cancelled the task |
