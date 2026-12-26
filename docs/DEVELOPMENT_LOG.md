# Development Log

Chronological summary of engineering batches implemented in DEEPDIVE.

- **Phase 1 — Foundation**: Initialized FastAPI backend (`main.py`, `config.py`), React 19 + TypeScript + Vite + Tailwind v4 frontend, and Gemini structured integration (`/health`, `/api/echo`, `/api/ai/analyze`).
- **Batch A — Browser Driver**: Implemented `BrowserSession`, `PageObserver`, and `ActionExecutor` with Playwright `async_api` and ephemeral `data-deepdive-id` element grounding.
- **Batch B — Independent Permission Engine**: Built `PermissionEngine` (Category A/B/C), `validate_url()`, and `ApprovalStore` with SHA-256 payload-bound single-use tokens.
- **Batch C — Autonomous Agent Loop**: Implemented `AgentLoop`, `TaskState`, `TaskManager`, `GeminiActionDecider`, REST task endpoints, and `/ws/tasks/{task_id}` WebSocket streaming.
- **Batch D & E — Live Demo, Windows Proactor Fix & MV3 Extension**: Diagnosed `uvicorn --reload` `SelectorEventLoop` subprocess crash on Windows and isolated Playwright onto a `WindowsProactorEventLoopPolicy` thread; built the Chrome Manifest V3 side panel extension (`extension/`).
- **Batch F — Existing Browser Integration (CDP)**: Extended `BrowserSession` with loopback-validated `cdp` mode, multi-tab listing (`/api/browser/tabs`), and `start_authorized_browser.ps1`.
- **Batch G — Visual Grounding + Objective Validation**: Added Set-of-Mark screenshot overlays, open-modal scoping, and `ObjectiveValidator` (`TaskObjective`) to prevent silent constraint drift (e.g., date mismatches).
- **Batch H — Advanced Range Controls**: Added `RangeMetadata` extraction and 3-tier `set_range` / `adjust_slider` execution for native and custom ARIA sliders.
- **Batch I & I.1 — Intelligent Tab Management & Task-Bound Execution**: Added `TabOwnershipRegistry`, `detect_tab_strategy()`, `looks_like_followup()`, `keep_tabs_open`, and `TaskBrowserContext` so concurrent tasks never share a mutable active-page pointer.
- **Navigation Stability Fix**: Hardened `PageObserver` and `ActionExecutor` against `Execution context was destroyed` during full-page and SPA navigations, invalidating stale `observation_id`s without repeating clicks.
- **Batch CBVI — Coordinate-Based Visual Interaction**: Added `ClickAtAction`, `DragBetweenAction`, `MoveMouseAction`, `VisualRegion` detection, and viewport/DPR coordinate validation; verified live on Kleki and Lichess.
- **Batch VPVE — Visual Planning & Task Verification Engine**: Added `backend/app/agent/visual/` (`GeminiVisualPlanner`, `geometry.py`, `VisualTaskVerifier`, `VisualTaskRunner`) for multi-component canvas planning and pixel-delta + vision verification.
- **Phase 2 M1 — Concurrency Hardening & Bug Fixes**: Fixed approval-resume tab-lock leak & event callback restoration, cross-thread `cancel_event` signalling (`call_soon_threadsafe`), `BrowserSession.start()` & shared-session initialization races, popup tab ownership drift (`reassign_task_tab`, `update_page`), and task-scoped `NewTabAction`/`SwitchTabAction` isolation; hardened `GeminiActionDecider` with client reuse, async retries (`Retry-After`), and shared `asyncio.Semaphore`; added `QUEUED`/`PAUSED`/`INTERRUPTED` states with `VALID_TRANSITIONS`, `instruction_queue`, bounded task retention with audit preservation, and M1 concurrency regression tests.
