# DEEPDIVE — M2 Persistence & Event Infrastructure Learning Notes

This guide explains **how and why** M2 upgraded DEEPDIVE from in-memory task tracking to durable **PostgreSQL 18** persistence, **SQLAlchemy 2.0 async**, **Alembic** migrations, **global WebSocket events**, and **safe restart recovery**.

---

## 1. Why Persistence Was Needed

Before M2, all task states, step histories, approval tokens, and permission audit logs lived exclusively in Python dicts (`TaskManager._tasks`, `ApprovalStore._tokens`). Restarting FastAPI erased all history and audit trails. For an autonomous work assistant, durability matters—but **recovering state is NOT the same as blindly replaying browser actions**: if a backend restarts between clicking "Pay" and verifying the outcome, auto-replaying could trigger duplicate side effects.

---

## 2. PostgreSQL, SQLAlchemy Async & Alembic

- **PostgreSQL 18.3** provides ACID transactions, foreign keys, JSON columns, and reliable indexing on `127.0.0.1:5432/deepdive`.
- **SQLAlchemy 2.0 (`asyncpg`)** provides non-blocking async ORM queries compatible with FastAPI's event loop, connection pooling (`DATABASE_POOL_SIZE=10`, `DATABASE_MAX_OVERFLOW=5`, `pool_pre_ping=True`), and clean transaction boundaries.
- **Alembic** manages version-controlled schema migrations (`backend/alembic/versions/0001_initial_m2_schema.py`), reading `DATABASE_URL` strictly from `backend/.env` at runtime (no hardcoded credentials in `alembic.ini`).

---

## 3. Database Architecture & ER Diagram

`DatabaseManager` (`app/db/session.py`) manages the engine lifecycle and redacts passwords via `mask_database_url()`. `TaskRepository` (`app/db/repository.py`) encapsulates all SQL queries behind explicit async transactions.

```mermaid
erDiagram
    TASKS ||--o{ TASK_EVENTS : records
    TASKS ||--o{ APPROVALS : requires

    TASKS {
        varchar id PK
        text objective
        varchar status
        timestamptz created_at
        timestamptz started_at
        timestamptz completed_at
        timestamptz updated_at
        int current_step
        varchar assigned_tab_id
        varchar browser_mode
        text current_url
        text result
        text error
        text interruption_reason
        json metadata
    }

    TASK_EVENTS {
        int id PK
        varchar event_id UK
        varchar task_id FK
        varchar event_type
        text message
        timestamptz timestamp
        int step_number
        json metadata
    }

    APPROVALS {
        varchar id PK
        varchar token_hash UK
        varchar task_id FK
        varchar approval_type
        varchar status
        json requested_action
        varchar payload_hash
        timestamptz created_at
        timestamptz expires_at
        timestamptz resolved_at
        varchar resolved_by
        json metadata
    }

    PERMISSION_AUDIT_LOGS {
        int id PK
        varchar task_id
        varchar category
        varchar action
        varchar decision
        varchar rule_id
        text reason
        varchar payload_hash
        text page_url
        timestamptz timestamp
        json metadata
    }
```

**Explanation:** `task_events` and `approvals` reference `tasks.id` with `ON DELETE CASCADE`. `permission_audit_logs` intentionally has no cascading delete and is strictly append-only so historical security decisions survive task eviction. `approvals` stores only `token_hash` (SHA-256), never plaintext approval secrets.

---

## 4. Database Transaction & Task Persistence Flow

```mermaid
flowchart LR
    CREATE["POST /api/tasks"] --> DB_CREATE["1. Repo.create_task()\n+ append_event(task_created)\n[COMMIT]"]
    DB_CREATE --> SPAWN["2. Spawn AgentLoop Runner"]
    SPAWN --> EV["3. _broadcast(event)\n→ append_event() + update_task()\n→ flush_audit_logs()\n[COMMIT]"]
    EV --> PUB["4. GlobalEventBus.publish()\n→ /ws/events + /ws/tasks/{id}"]
    SPAWN --> FIN["5. _finalize_task()\n→ update_task(status, result,\ncompleted_at) + flush_audit_logs()\n[COMMIT]"]
```

**Explanation:** Writing the `tasks` row *before* spawning the runner prevents foreign-key races and guarantees the frontend never observes an unpersisted task. Large binary screenshots (`screenshot_b64`) are explicitly stripped before persisting `task_events` metadata.

---

## 5. Global Event Infrastructure & Replay

```mermaid
sequenceDiagram
    participant C1 as Client 1
    participant C2 as Client 2
    participant API as /ws/events & /api/events
    participant BUS as GlobalEventBus (RAM ring)
    participant DB as PostgreSQL (task_events)

    C1->>API: WS /ws/events?after_seq=0
    C2->>API: WS /ws/events?after_seq=0
    API-->>C1: {event_type: "connected", latest_seq}
    API-->>C2: {event_type: "connected", latest_seq}

    Note over BUS,DB: TaskManager persists event to DB first, then publishes to BUS
    DB-->>BUS: event_id propagated
    BUS-->>C1: {seq: 1, event_id, event_type, task_id, data}
    BUS-->>C2: {seq: 1, event_id, event_type, task_id, data}

    Note over C2: C2 disconnects, misses seq=2, reconnects
    C2->>API: WS /ws/events?after_seq=1
    API->>BUS: events_since(1)
    BUS-->>C2: Replay {seq: 2, ...}

    Note over API,DB: After restart (RAM buffer empty)
    C1->>API: GET /api/events?after_seq=0
    API->>DB: list_events_since(after_id=0)
    DB-->>C1: Durable events (source: "database")
```

**Explanation:** `GlobalEventBus` uses bounded per-client `asyncio.Queue`s and monotonic `seq` cursors so slow or disconnected clients never block task execution. When the in-memory ring buffer is empty after a restart, `GET /api/events` falls back to PostgreSQL `task_events`.

**Known Frontend Limitation:** The backend `/ws/events` stream and durable replay endpoint are complete and tested, but `extension/sidepanel.js` still subscribes via per-task `/ws/tasks/{task_id}` WebSockets plus a 5-second `GET /api/tasks` poll. Migrating the UI to `/ws/events` is deferred to M3.

---

## 6. Startup Recovery Flowchart

```mermaid
flowchart TD
    BOOT["FastAPI Lifespan Startup"] --> DBSTART["DatabaseManager.start()\n(asyncpg pool)"]
    DBSTART --> REC["TaskRepository.recover_on_startup()"]

    REC --> T_TERM{"completed / failed /\ncancelled?"}
    T_TERM -->|Yes| KEEP["Preserve unchanged"]

    REC --> T_RUN{"running or queued?"}
    T_RUN -->|Yes| INT["Mark INTERRUPTED\nWrite task_interrupted event\n(Never auto-replay)"]

    REC --> T_PAUSE{"paused or awaiting_user?"}
    T_PAUSE -->|Yes| KEEP_P["Preserve for explicit\nuser resume"]

    REC --> APPR{"pending approval\nexpires_at <= now?"}
    APPR -->|Yes| EXP["Mark approval EXPIRED\n(system_recovery)\nMark parent task INTERRUPTED"]
    APPR -->|No| KEEP_A["Keep pending"]

    KEEP & INT & KEEP_P & EXP & KEEP_A --> LOAD["TaskManager.load_persisted_tasks()\n(Populate GET /api/tasks)"]
```

**Verified Recovery Matrix:**

| Previous State | Recovered State |
|---|---|
| `COMPLETED` | `COMPLETED` |
| `FAILED` | `FAILED` |
| `CANCELLED` | `CANCELLED` |
| `RUNNING` | `INTERRUPTED` |
| `QUEUED` | `INTERRUPTED` |
| `PAUSED` | `PAUSED` |
| `AWAITING_APPROVAL` (expired token) | `INTERRUPTED` (approval `expired`) |
| `AWAITING_APPROVAL` (valid token) | `AWAITING_APPROVAL` (approval `pending`) |

---

## 7. Testing Summary

- **Unit Tests (`aiosqlite`)**: `tests/test_m2_persistence_and_events.py` (5/5 passed) — URL password masking, default `allow_password_entry=False`, CRUD/events/hashed approvals/append-only audit, startup recovery, and multi-client `/ws/events` ordering + replay.
- **Live PostgreSQL 18 Integration**: `tests/test_m2_postgres_integration.py` (1/1 passed) — verifies schema, Alembic revision `0001_initial_m2`, all 8 recovery state transitions, transaction rollback on `IntegrityError`, 5 concurrent updates, and `TaskManager.load_persisted_tasks()`.
- **Full Regression Suite**: `pytest backend/tests -q` → **105 passed, 0 failed** (2 pre-existing Windows subprocess teardown warnings).
- **Extension & Frontend**: `node extension/tests/sidepanel.test.js` → **PASS**; `npm run build` → **PASS**.
