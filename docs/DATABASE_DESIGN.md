# Database Design (Planned)

> **Implementation Status:** Currently, `TaskManager` and `ApprovalStore` hold task states, execution steps, and approval records **in memory**. PostgreSQL persistence is **not yet implemented** in the codebase; this document specifies the planned schema for Phase 2 persistence.

---

## Planned PostgreSQL Schema

```mermaid
erDiagram
    TASKS ||--o{ TASK_STEPS : has
    TASKS ||--o{ APPROVAL_RECORDS : requires
    TASKS ||--o{ VISUAL_REPORTS : produces

    TASKS {
        varchar task_id PK
        text objective
        varchar status
        varchar browser_mode
        varchar tab_id
        text current_url
        text final_result
        text error
        int total_tokens
        float duration_seconds
        timestamptz created_at
        timestamptz updated_at
    }

    TASK_STEPS {
        bigserial id PK
        varchar task_id FK
        int step_number
        varchar observation_id
        jsonb action_payload
        varchar permission_decision
        boolean success
        text verification_note
        float latency_ms
        timestamptz created_at
    }

    APPROVAL_RECORDS {
        varchar token_id PK
        varchar task_id FK
        varchar payload_hash
        jsonb action_payload
        varchar decision
        timestamptz expires_at
        timestamptz resolved_at
    }

    VISUAL_REPORTS {
        bigserial id PK
        varchar task_id FK
        jsonb plan_json
        int components_passed
        int components_total
        int corrections_used
        timestamptz created_at
    }
```

## Planned Integration Path

1. Add `sqlalchemy[asyncio]` + `asyncpg` and `alembic` migrations under `backend/alembic/`.
2. Introduce a `TaskRepository` interface injected into `TaskManager` so in-memory tests remain fast while production persists across server restarts.
3. Persist audit trails (`TASK_STEPS`, `APPROVAL_RECORDS`) without storing sensitive form values or credentials in plaintext.
