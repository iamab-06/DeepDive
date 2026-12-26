import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError

from app.agent.manager import TaskManager
from app.agent.state import TaskStatus
from app.config import Settings
from app.db import (
    DatabaseManager,
    PermissionAuditRecord,
    TaskRecord,
    TaskRepository,
    hash_approval_token,
)


def _load_pg_settings() -> Settings:
    env_path = Path(__file__).resolve().parents[1] / ".env"
    return Settings(_env_file=str(env_path)) if env_path.exists() else Settings()


def _require_postgres_url() -> str:
    s = _load_pg_settings()
    if not s.database_url.startswith("postgresql"):
        pytest.skip("PostgreSQL DATABASE_URL not configured in backend/.env")
    return s.database_url


async def _cleanup_prefix(db: DatabaseManager, prefix: str) -> None:
    assert db.session_factory is not None
    async with db.session_factory() as session:
        async with session.begin():
            await session.execute(
                delete(PermissionAuditRecord).where(PermissionAuditRecord.task_id.like(f"{prefix}%"))
            )
            await session.execute(delete(TaskRecord).where(TaskRecord.id.like(f"{prefix}%")))


async def test_postgres_live_persistence_recovery_and_concurrency():
    url = _require_postgres_url()
    s = _load_pg_settings()
    db = DatabaseManager(url, pool_size=s.database_pool_size, max_overflow=s.database_max_overflow)
    prefix = f"m2_pg_{uuid.uuid4().hex[:8]}_"
    await db.start()
    assert db.engine is not None and db.session_factory is not None
    repo = TaskRepository(db.session_factory)

    try:
        # 1. Verify schema and Alembic migration revision.
        async with db.engine.connect() as conn:
            tables = set(
                (await conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")))
                .scalars()
                .all()
            )
            assert {"tasks", "task_events", "approvals", "permission_audit_logs", "alembic_version"} <= tables
            revs = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
            assert "0001_initial_m2" in revs

        # 2. Persist full matrix of task states.
        ids = {k: f"{prefix}{k}" for k in ("done", "fail", "cancel", "run", "queue", "pause", "appr_exp", "appr_ok")}
        await repo.create_task(task_id=ids["done"], objective="Completed task", status="completed")
        await repo.update_task(ids["done"], result="OK_RESULT", completed_at=datetime.now(timezone.utc))
        await repo.create_task(task_id=ids["fail"], objective="Failed task", status="failed")
        await repo.update_task(ids["fail"], error="boom", completed_at=datetime.now(timezone.utc))
        await repo.create_task(task_id=ids["cancel"], objective="Cancelled task", status="cancelled")
        await repo.create_task(task_id=ids["run"], objective="Running at crash", status="running")
        await repo.create_task(task_id=ids["queue"], objective="Queued at crash", status="queued")
        await repo.create_task(task_id=ids["pause"], objective="Paused by user", status="paused")
        await repo.create_task(task_id=ids["appr_exp"], objective="Expired approval", status="awaiting_approval")
        await repo.create_task(task_id=ids["appr_ok"], objective="Valid approval", status="awaiting_approval")

        # 3. Persist events, approvals (SHA-256 hash only), and append-only audit logs.
        ev1 = await repo.append_event(task_id=ids["done"], event_type="task_created", message="created")
        ev2 = await repo.append_event(task_id=ids["done"], event_type="task_completed", message="done")
        assert ev2.id > ev1.id

        now = datetime.now(timezone.utc)
        raw_exp = f"raw_exp_{uuid.uuid4().hex}"
        raw_ok = f"raw_ok_{uuid.uuid4().hex}"
        await repo.create_approval(
            approval_id=f"{prefix}ap_exp",
            raw_token=raw_exp,
            task_id=ids["appr_exp"],
            requested_action={"action": "click"},
            payload_hash="hash_exp",
            expires_at=now - timedelta(seconds=30),
        )
        await repo.create_approval(
            approval_id=f"{prefix}ap_ok",
            raw_token=raw_ok,
            task_id=ids["appr_ok"],
            requested_action={"action": "click"},
            payload_hash="hash_ok",
            expires_at=now + timedelta(minutes=5),
        )
        stored_ok = await repo.get_approval(f"{prefix}ap_ok")
        assert stored_ok is not None
        assert stored_ok.token_hash == hash_approval_token(raw_ok)
        assert raw_ok not in stored_ok.token_hash

        await repo.append_audit_log(
            task_id=ids["done"],
            category="C",
            action="type",
            decision="block",
            rule_id="password_entry_blocked",
            reason="Blocked by default policy",
            payload_hash="pw_hash",
            page_url="https://accounts.example.com",
        )
        audits = await repo.list_audit_logs(task_id=ids["done"])
        assert len(audits) == 1 and audits[0].rule_id == "password_entry_blocked"

        # 4. Transaction rollback safety (duplicate PK fails cleanly).
        with pytest.raises(IntegrityError):
            await repo.create_task(task_id=ids["done"], objective="Duplicate", status="pending")
        assert (await repo.get_task(ids["done"])).result == "OK_RESULT"  # type: ignore[union-attr]

        # 5. Concurrent updates against PostgreSQL.
        await asyncio.gather(
            *[
                repo.update_task(ids["run"], current_step=i, current_url=f"https://example.com/{i}")
                for i in range(1, 6)
            ]
        )

        # 6. Simulate backend restart recovery.
        await repo.recover_on_startup(now=now)
        assert (await repo.get_task(ids["done"])).status == "completed"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["fail"])).status == "failed"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["cancel"])).status == "cancelled"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["run"])).status == "interrupted"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["queue"])).status == "interrupted"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["pause"])).status == "paused"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["appr_exp"])).status == "interrupted"  # type: ignore[union-attr]
        assert (await repo.get_task(ids["appr_ok"])).status == "awaiting_approval"  # type: ignore[union-attr]
        assert (await repo.get_approval(f"{prefix}ap_exp")).status == "expired"  # type: ignore[union-attr]
        assert (await repo.get_approval(f"{prefix}ap_ok")).status == "pending"  # type: ignore[union-attr]

        # 7. TaskManager loads persisted history on startup after restart.
        tm = TaskManager(keep_tabs_open=True)
        tm.attach_repository(repo)
        await tm.load_persisted_tasks(limit=200)
        assert tm.get_task(ids["done"]) is not None
        assert tm.get_task(ids["done"]).status == TaskStatus.COMPLETED  # type: ignore[union-attr]
        assert tm.get_task(ids["run"]).status == TaskStatus.INTERRUPTED  # type: ignore[union-attr]
        assert tm.get_task(ids["queue"]).status == TaskStatus.INTERRUPTED  # type: ignore[union-attr]
    finally:
        await _cleanup_prefix(db, prefix)
        await db.close()
