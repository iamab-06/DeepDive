# Autonomous Agent Loop

The core autonomous runtime lives in `backend/app/agent/loop.py` (`AgentLoop`), supported by `TaskState` (`backend/app/agent/state.py`), `ObjectiveValidator` (`backend/app/agent/objective.py`), and `GeminiActionDecider` (`backend/app/agent/provider.py`).

## Execution Cycle

Every step follows the deterministic cycle:

`OBSERVE -> DECIDE -> CHECK PERMISSIONS -> ACT -> VERIFY -> REPEAT`

### 1. Observe
- Calls `PageObserver.observe()` on the task's bound `Page`.
- Captures URL, page title, viewport dimensions, DPR, interactive DOM elements (`ObservedElement`), `RangeMetadata`, `VisualRegion`s, and visible text snippet.
- Screenshots are captured **conditionally** (on first step, after errors, when `visual_regions` are detected, on range/modal interactions, or when Gemini explicitly requests visual inspection) to reduce latency and vision token cost.

### 2. Decide
- `GeminiActionDecider.decide_next_action()` builds a structured prompt containing:
  - Original user objective and parsed `TaskObjective` constraints.
  - Current URL, title, tab list, and active `tab_id`.
  - Compact element table (`[e1] button "Search"`, range min/max/value, visual region bounds).
  - Recent step history, failures, and verification feedback.
  - Optional Set-of-Mark annotated screenshot (`image/png`).
- Gemini returns a structured JSON payload validated into a `BrowserAction` (`AgentDecision`).
- On `429 RESOURCE_EXHAUSTED`, `503 UNAVAILABLE`, or `504 DEADLINE_EXCEEDED`, `GeminiActionDecider` automatically retries with exponential backoff and falls back to `GEMINI_FALLBACK_MODEL`.

### 3. Check Permissions & Objective Constraints
- **Objective check**: `ObjectiveValidator.validate_action()` checks whether proposed `navigate`, `type`, or `done` actions drift from extracted constraints (e.g., substituting `Jan 1` with `Jan 7`, or declaring `done` when required criteria are unmet).
- **Security check**: `PermissionEngine.evaluate()` classifies the action into Category A, B, or C.
  - Category B pauses `AgentLoop` (`TaskStatus.AWAITING_APPROVAL`), stores a SHA-256 `ApprovalRequest`, emits a WebSocket event, and awaits `POST /api/tasks/{task_id}/approve`.
  - `ask_user` pauses `AgentLoop` (`TaskStatus.AWAITING_USER`) so the human can sign in or provide missing input via `POST /api/tasks/{task_id}/resume`.

### 4. Act
- `ActionExecutor.execute()` runs the action against `TaskBrowserContext.page` under the per-tab `asyncio.Lock`.
- Validates `observation_id` freshness and coordinate bounds before interacting.

### 5. Verify & Recover
After each action, `AgentLoop` verifies progress by comparing pre- and post-action state:
- URL changes (`framenavigated` or SPA hash/path updates).
- Form field / slider value changes (`value`, `aria-valuenow`, selected option).
- Visible DOM text deltas.
- **Navigation recovery**: If a click triggers full-page navigation, `PageObserver` and `ActionExecutor` handle `Execution context was destroyed` errors by waiting for load readiness, invalidating stale `observation_id`s, and re-observing cleanly without repeating the click.

---

## Termination & Safety Guards

| Guard | Default | Behavior |
|---|---|---|
| `max_steps` | Configured per task (default `18` in `TaskState` / API) | Stops task safely if step budget is exhausted |
| **Loop Detection** | 3 identical consecutive actions without progress | Fails with `Loop detected` instead of spinning forever |
| **Consecutive Failure Limit** | Bounded consecutive execution/model errors | Fails cleanly with `Exceeded max consecutive failures` |
| **Cancellation** | `POST /api/tasks/{task_id}/cancel` | Sets cancellation flag, unblocks waits, marks `CANCELLED` |
