# API Reference

Base URL (default): `http://127.0.0.1:8000`

## Health & Utility Endpoints (`backend/app/main.py`)

### `GET /health`
Returns service health and runtime metadata (`status`, `app_name`, `environment`, `gemini_configured`, `gemini_model`, `browser_mode`).

### `POST /api/echo`
Echoes a `message` payload (`EchoRequest` -> `EchoResponse`) for connectivity testing.

### `POST /api/ai/analyze`
Runs a single structured Gemini analysis request (`AIAnalyzeRequest` -> `AIAnalyzeResponse`) with model latency and token usage metadata.

---

## Browser & Task Endpoints (`backend/app/api/tasks.py`)

### `GET /api/browser/tabs`
Lists open browser tabs tracked by `BrowserSession` / `TabOwnershipRegistry`, including `tab_id`, `url`, `title`, `is_active`, and `owner_task_id`.

### `POST /api/tasks` (HTTP `201 Created`)
Creates and starts a new autonomous browser task.

**Request Body (`CreateTaskRequest`):**
```json
{
  "objective": "Find the cheapest flight from Bangalore to Jammu on 7 Jan 2027",
  "max_steps": 18,
  "headless": false,
  "target_tab_id": null
}
```

**Response (`TaskResponse`):** Returns `task_id`, `objective`, `status`, `current_url`, `steps`, `final_result`, `error`, and timing/token metrics.

### `GET /api/tasks`
Lists all tasks in memory.

### `GET /api/tasks/{task_id}`
Returns the current `TaskState` snapshot for `task_id` (`404` if not found).

### `POST /api/tasks/{task_id}/approve`
Resolves a pending Category B `ApprovalRequest` when task status is `awaiting_approval`.

**Request Body (`ApproveTaskRequest`):**
```json
{
  "token": "<sha256-bound-token>",
  "approved": true,
  "note": "Approved by user"
}
```

### `POST /api/tasks/{task_id}/cancel`
Requests cancellation of a running or paused task (`status -> cancelled`).

### `POST /api/tasks/{task_id}/resume`
Resumes a task paused in `awaiting_user` (for example, after manual authentication).

**Request Body (`ResumeTaskRequest`):**
```json
{
  "note": "Signed in manually"
}
```

---

## WebSocket Streaming

### `WS /ws/tasks/{task_id}`
Streams real-time JSON events for `task_id`:
- Sends an initial `connected` snapshot immediately upon connection.
- Streams `task_started`, `observation`, `action_decided`, `action_executed`, `approval_required`, `approval_resolved`, `user_input_required`, `task_resumed`, `task_completed`, `task_failed`, and `task_cancelled`.
- Closes with code `4004` if `task_id` does not exist.
