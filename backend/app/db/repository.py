import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import asc, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    ApprovalRecord,
    PermissionAuditRecord,
    TaskEventRecord,
    TaskRecord,
)


def hash_approval_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of an approval token so raw secrets are never stored."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class TaskRepository:
    """Async repository for durable tasks, events, approvals, and append-only audit logs."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_task(
        self,
        *,
        task_id: str,
        objective: str,
        status: str = "pending",
        browser_mode: str = "managed",
        assigned_tab_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskRecord:
        async with self._session_factory() as session:
            async with session.begin():
                rec = TaskRecord(
                    id=task_id,
                    objective=objective,
                    status=status,
                    browser_mode=browser_mode,
                    assigned_tab_id=assigned_tab_id,
                    metadata_json=metadata or {},
                )
                session.add(rec)
            return rec

    async def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        current_step: int | None = None,
        assigned_tab_id: str | None = None,
        current_url: str | None = None,
        result: str | None = None,
        error: str | None = None,
        interruption_reason: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        values: dict[str, Any] = {"updated_at": _utcnow()}
        if status is not None:
            values["status"] = status
        if current_step is not None:
            values["current_step"] = current_step
        if assigned_tab_id is not None:
            values["assigned_tab_id"] = assigned_tab_id
        if current_url is not None:
            values["current_url"] = current_url
        if result is not None:
            values["result"] = result
        if error is not None:
            values["error"] = error
        if interruption_reason is not None:
            values["interruption_reason"] = interruption_reason
        if started_at is not None:
            values["started_at"] = started_at
        if completed_at is not None:
            values["completed_at"] = completed_at

        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(TaskRecord).where(TaskRecord.id == task_id).values(**values)
                )

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with self._session_factory() as session:
            return await session.get(TaskRecord, task_id)

    async def list_tasks(self, *, limit: int = 200) -> list[TaskRecord]:
        async with self._session_factory() as session:
            stmt = select(TaskRecord).order_by(asc(TaskRecord.created_at)).limit(limit)
            rows = await session.execute(stmt)
            return list(rows.scalars().all())

    async def append_event(
        self,
        *,
        task_id: str,
        event_type: str,
        message: str = "",
        step_number: int = 0,
        data: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> TaskEventRecord:
        async with self._session_factory() as session:
            async with session.begin():
                ev = TaskEventRecord(
                    event_id=event_id or uuid.uuid4().hex,
                    task_id=task_id,
                    event_type=event_type,
                    message=message,
                    step_number=step_number,
                    data_json=data or {},
                )
                session.add(ev)
            return ev

    async def list_events_since(
        self,
        *,
        after_id: int = 0,
        limit: int = 200,
    ) -> list[TaskEventRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(TaskEventRecord)
                .where(TaskEventRecord.id > after_id)
                .order_by(asc(TaskEventRecord.id))
                .limit(limit)
            )
            rows = await session.execute(stmt)
            return list(rows.scalars().all())

    async def create_approval(
        self,
        *,
        approval_id: str,
        raw_token: str,
        task_id: str,
        requested_action: dict[str, Any],
        payload_hash: str,
        expires_at: datetime,
        approval_type: str = "sensitive_action",
        metadata: dict[str, Any] | None = None,
    ) -> ApprovalRecord:
        async with self._session_factory() as session:
            async with session.begin():
                rec = ApprovalRecord(
                    id=approval_id,
                    token_hash=hash_approval_token(raw_token),
                    task_id=task_id,
                    approval_type=approval_type,
                    status="pending",
                    requested_action_json=requested_action,
                    payload_hash=payload_hash,
                    expires_at=_as_utc(expires_at),
                    metadata_json=metadata or {},
                )
                session.add(rec)
            return rec

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        status: str,
        resolved_by: str = "user",
    ) -> None:
        async with self._session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(ApprovalRecord)
                    .where(ApprovalRecord.id == approval_id)
                    .values(
                        status=status,
                        resolved_at=_utcnow(),
                        resolved_by=resolved_by,
                    )
                )

    async def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        async with self._session_factory() as session:
            return await session.get(ApprovalRecord, approval_id)

    async def get_pending_approvals(self) -> list[ApprovalRecord]:
        async with self._session_factory() as session:
            stmt = select(ApprovalRecord).where(ApprovalRecord.status == "pending")
            rows = await session.execute(stmt)
            return list(rows.scalars().all())

    async def append_audit_log(
        self,
        *,
        task_id: str | None,
        category: str,
        action: str,
        decision: str,
        rule_id: str = "",
        reason: str = "",
        payload_hash: str = "",
        page_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PermissionAuditRecord:
        """Append-only insert; audit records are never updated or deleted by normal task ops."""
        async with self._session_factory() as session:
            async with session.begin():
                rec = PermissionAuditRecord(
                    task_id=task_id,
                    category=category,
                    action=action,
                    decision=decision,
                    rule_id=rule_id,
                    reason=reason,
                    payload_hash=payload_hash,
                    page_url=page_url,
                    metadata_json=metadata or {},
                )
                session.add(rec)
            return rec

    async def list_audit_logs(
        self,
        *,
        task_id: str | None = None,
        limit: int = 200,
    ) -> list[PermissionAuditRecord]:
        async with self._session_factory() as session:
            stmt = select(PermissionAuditRecord).order_by(asc(PermissionAuditRecord.id)).limit(limit)
            if task_id is not None:
                stmt = stmt.where(PermissionAuditRecord.task_id == task_id)
            rows = await session.execute(stmt)
            return list(rows.scalars().all())

    async def recover_on_startup(self, *, now: datetime | None = None) -> dict[str, int]:
        """Reconcile durable state after a backend restart without blindly replaying actions.

        - Marks previously `running` tasks as `interrupted` with an explicit restart reason.
        - Marks previously `queued` tasks as `interrupted` because in-memory runner queues are lost.
        - Expires stale pending approvals whose `expires_at` has passed, and marks their
          `awaiting_approval` tasks as `interrupted`.
        - Preserves `completed`, `failed`, `cancelled`, `paused`, and `awaiting_user` tasks.
        """
        current = _as_utc(now or _utcnow())
        interrupted_count = 0
        interrupted_queued = 0
        expired_approvals = 0
        expired_task_ids: set[str] = set()

        async with self._session_factory() as session:
            async with session.begin():
                running_rows = await session.execute(
                    select(TaskRecord).where(TaskRecord.status.in_(["running", "queued"]))
                )
                for task in running_rows.scalars().all():
                    was_queued = task.status == "queued"
                    task.status = "interrupted"
                    if was_queued:
                        task.interruption_reason = (
                            "Backend restarted while task was queued; execution context could not be safely reconstructed."
                        )
                        interrupted_queued += 1
                    else:
                        task.interruption_reason = (
                            "Backend restarted while task was running; action not auto-replayed."
                        )
                    task.updated_at = current
                    session.add(
                        TaskEventRecord(
                            event_id=uuid.uuid4().hex,
                            task_id=task.id,
                            event_type="task_interrupted",
                            message=task.interruption_reason,
                            step_number=task.current_step,
                            data_json={"reason": "backend_restart", "previous_status": "queued" if was_queued else "running"},
                        )
                    )
                    interrupted_count += 1

                pending_rows = await session.execute(
                    select(ApprovalRecord).where(ApprovalRecord.status == "pending")
                )
                for appr in pending_rows.scalars().all():
                    if _as_utc(appr.expires_at) <= current:
                        appr.status = "expired"
                        appr.resolved_at = current
                        appr.resolved_by = "system_recovery"
                        expired_approvals += 1
                        expired_task_ids.add(appr.task_id)

                if expired_task_ids:
                    awaiting_rows = await session.execute(
                        select(TaskRecord).where(
                            TaskRecord.id.in_(expired_task_ids),
                            TaskRecord.status == "awaiting_approval",
                        )
                    )
                    for task in awaiting_rows.scalars().all():
                        task.status = "interrupted"
                        task.interruption_reason = "Pending approval expired during backend restart."
                        task.updated_at = current
                        session.add(
                            TaskEventRecord(
                                event_id=uuid.uuid4().hex,
                                task_id=task.id,
                                event_type="task_interrupted",
                                message=task.interruption_reason,
                                step_number=task.current_step,
                                data_json={"reason": "approval_expired_on_restart"},
                            )
                        )
                        interrupted_count += 1

        return {
            "interrupted_tasks": interrupted_count,
            "interrupted_queued": interrupted_queued,
            "expired_approvals": expired_approvals,
        }
