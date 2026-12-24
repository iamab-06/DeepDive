# Task Management & Real-Time Streaming

Task orchestration is handled by `TaskManager` in `backend/app/agent/manager.py`, exposed via `backend/app/api/tasks.py`.

## Responsibilities of `TaskManager`

1. **Task Lifecycle Management**:
   - Creates `TaskState` records with unique 12-character hex `task_id`s.
   - Tracks `status`: `pending`, `running`, `awaiting_approval`, `awaiting_user`, `completed`, `failed`, `cancelled`.
   - Stores step timelines, reasoning summaries, token counts, and final extracted results in memory.
2. **Browser Session & Tab Continuity**:
   - Lazily starts and maintains the `BrowserSession` across tasks.
   - Preserves tabs between tasks (`keep_tabs_open=True`) and detects follow-up prompts (`looks_like_followup`) to continue work in the same tab when appropriate.
3. **Concurrency & Locking**:
   - Uses `TabOwnershipRegistry` so two tasks never mutate the same `Page` simultaneously.
   - Each task runs in its own `TaskBrowserContext` with its own `PageObserver`, `ActionExecutor`, and per-tab `asyncio.Lock`.
4. **Windows Event Loop Compatibility**:
   - On Windows, `TaskManager` runs a persistent background thread with `WindowsProactorEventLoopPolicy`.
   - `uvicorn --reload` uses `SelectorEventLoop` on its main thread, which cannot spawn Playwright subprocesses; scheduling task coroutines onto the Proactor thread via `asyncio.run_coroutine_threadsafe` resolves this cleanly.
5. **WebSocket Event Broadcasting**:
   - Maintains per-task subscriber queues (`_ws_subscribers`) and bridges events from the background runner loop to FastAPI WebSocket handlers using thread-safe `call_soon_threadsafe`.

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
