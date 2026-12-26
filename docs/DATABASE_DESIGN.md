# Database Design (M2 Implemented)

> **Implementation Status:** Implemented and verified against PostgreSQL 18.3 (`asyncpg` + SQLAlchemy 2.0 async + Alembic). Migration revision: `0001_initial_m2`.

---

## Implemented PostgreSQL Schema

Tables managed by Alembic (`backend/alembic/versions/0001_initial_m2_schema.py`):

1. **`tasks`** — Durable task records (`id`, `objective`, `status`, `created_at`, `started_at`, `completed_at`, `updated_at`, `current_step`, `assigned_tab_id`, `browser_mode`, `current_url`, `result`, `error`, `interruption_reason`, `metadata`).
   - Indexes: `ix_tasks_status`, `ix_tasks_created_at`.
2. **`task_events`** — Ordered task execution & lifecycle events (`id`, `event_id` unique, `task_id` FK `CASCADE`, `event_type`, `message`, `timestamp`, `step_number`, `metadata`).
   - Indexes: `ix_task_events_task_id`, `ix_task_events_timestamp`.
3. **`approvals`** — Persistent approval records storing only SHA-256 `token_hash` (never raw tokens) (`id`, `token_hash` unique, `task_id` FK `CASCADE`, `approval_type`, `status`, `requested_action`, `payload_hash`, `created_at`, `expires_at`, `resolved_at`, `resolved_by`, `metadata`).
   - Indexes: `ix_approvals_task_id`, `ix_approvals_status`.
4. **`permission_audit_logs`** — Append-only permission decision log (`id`, `task_id`, `category`, `action`, `decision`, `rule_id`, `reason`, `payload_hash`, `page_url`, `timestamp`, `metadata`).
   - Indexes: `ix_permission_audit_task_id`, `ix_permission_audit_timestamp`.
5. **`alembic_version`** — Managed by Alembic.

---

## Environment Configuration

In `backend/.env` (never commit credentials):

```env
DATABASE_URL=postgresql+asyncpg://<user>:<password>@127.0.0.1:5432/deepdive
DATABASE_POOL_SIZE=10
DATABASE_MAX_OVERFLOW=5
```

`mask_database_url()` redacts passwords before any log output.

---

## Migration Commands

From `C:\DeepDive\backend`:

```powershell
# Apply migrations
.\.venv\Scripts\alembic.exe upgrade head

# Check current revision
.\.venv\Scripts\alembic.exe current
```

---

## Startup, Shutdown & Recovery Semantics

FastAPI lifespan (`app/main.py`):
1. Initializes `DatabaseManager` with connection pooling (`pool_pre_ping=True`).
2. Runs `TaskRepository.recover_on_startup()`:
   - `completed`, `failed`, `cancelled`: **preserved unchanged**.
   - `running`: marked **`interrupted`** with restart reason + durable `task_interrupted` event (never auto-replayed).
   - `queued`: marked **`interrupted`** with restart reason (in-memory runner queue cannot be safely reconstructed).
   - `paused` / `awaiting_user`: **preserved** (explicit user action required to resume).
   - `pending` approvals with `expires_at <= now`: marked **`expired`** (`resolved_by="system_recovery"`), and their `awaiting_approval` task is marked **`interrupted`**.
3. Loads persisted tasks via `TaskManager.load_persisted_tasks()` so `GET /api/tasks` exposes recovered history immediately.
4. On shutdown, disposes the SQLAlchemy async engine cleanly.

---

## Running Integration Tests

```powershell
# Unit tests (isolated SQLite via aiosqlite)
.\.venv\Scripts\pytest.exe tests/test_m2_persistence_and_events.py -v

# Live PostgreSQL 18 integration tests (uses DATABASE_URL from backend/.env; cleans up m2_pg_* rows)
.\.venv\Scripts\pytest.exe tests/test_m2_postgres_integration.py -v
```
