from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.events import GlobalEventBus
from app.db import DatabaseManager, TaskRepository, hash_approval_token, mask_database_url
from app.main import create_app
from app.permissions import PermissionDecisionStatus, PermissionEngine, PermissionPolicy
from app.browser.actions import BoundingBox, ObservedElement, PageObservation, TypeAction


async def _make_repo(tmp_path: Path) -> tuple[DatabaseManager, TaskRepository]:
    db_file = tmp_path / "m2_test.db"
    db = DatabaseManager(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await db.create_schema()
    assert db.session_factory is not None
    return db, TaskRepository(db.session_factory)


def test_mask_database_url_redacts_password():
    raw = "postgresql+asyncpg://deepdive:supersecret@127.0.0.1:5432/deepdive"
    masked = mask_database_url(raw)
    assert "supersecret" not in masked
    assert "***" in masked
    assert "127.0.0.1:5432/deepdive" in masked


def test_password_entry_blocked_by_default_and_opt_in_allowed():
    obs = PageObservation(
        observation_id="obs_pw",
        url="https://accounts.example.com",
        title="Login",
        active_tab_index=0,
        tabs=[],
        elements=[
            ObservedElement(
                element_id="e1",
                tag="input",
                name="password",
                input_type="password",
                bbox=BoundingBox(x=0, y=0, width=100, height=30),
            )
        ],
        element_count=1,
        observation_latency_ms=1.0,
    )
    default_engine = PermissionEngine()
    assert default_engine.policy.allow_password_entry is False
    d = default_engine.evaluate(TypeAction(element_id="e1", text="secret"), observation=obs)
    assert d.status == PermissionDecisionStatus.BLOCK
    assert d.rule_id == "password_entry_blocked"

    opt_in = PermissionEngine(policy=PermissionPolicy(allow_password_entry=True))
    d2 = opt_in.evaluate(TypeAction(element_id="e1", text="secret"), observation=obs)
    assert d2.status == PermissionDecisionStatus.ALLOW


async def test_persistence_crud_events_audit_and_hashed_approvals(tmp_path: Path):
    db, repo = await _make_repo(tmp_path)
    try:
        # Task create & update
        await repo.create_task(task_id="t1", objective="Research AI", status="pending", browser_mode="extension")
        await repo.update_task("t1", status="running", current_step=2, current_url="https://example.com")
        await repo.update_task("t1", status="completed", result="Found 5 items")

        loaded = await repo.get_task("t1")
        assert loaded is not None
        assert loaded.status == "completed"
        assert loaded.current_step == 2
        assert loaded.result == "Found 5 items"

        # Events ordered by autoincrement id
        e1 = await repo.append_event(task_id="t1", event_type="task_created", message="created")
        e2 = await repo.append_event(task_id="t1", event_type="task_completed", message="done")
        assert e2.id > e1.id
        since = await repo.list_events_since(after_id=e1.id)
        assert [e.event_type for e in since] == ["task_completed"]

        # Approvals store ONLY SHA-256 hash of raw token
        raw_secret = "tok_raw_secret_value_123456"
        exp = datetime.now(timezone.utc) + timedelta(minutes=5)
        await repo.create_approval(
            approval_id="ap_1",
            raw_token=raw_secret,
            task_id="t1",
            requested_action={"action": "click", "element_id": "e1"},
            payload_hash="ph_1",
            expires_at=exp,
        )
        appr = await repo.get_approval("ap_1")
        assert appr is not None
        assert appr.token_hash == hash_approval_token(raw_secret)
        assert raw_secret not in appr.token_hash

        await repo.resolve_approval("ap_1", status="approved", resolved_by="user")
        appr2 = await repo.get_approval("ap_1")
        assert appr2 is not None and appr2.status == "approved"

        # Append-only audit logs
        await repo.append_audit_log(
            task_id="t1",
            category="B",
            action="click",
            decision="require_approval",
            rule_id="click_sensitive_element",
            reason="Sensitive button",
            payload_hash="ph_1",
            page_url="https://example.com",
        )
        audits = await repo.list_audit_logs(task_id="t1")
        assert len(audits) == 1
        assert audits[0].decision == "require_approval"
    finally:
        await db.close()


async def test_startup_recovery_interrupts_running_and_expires_stale_approvals(tmp_path: Path):
    db, repo = await _make_repo(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        await repo.create_task(task_id="t_done", objective="Done", status="completed")
        await repo.create_task(task_id="t_fail", objective="Fail", status="failed")
        await repo.create_task(task_id="t_cancel", objective="Cancel", status="cancelled")
        await repo.create_task(task_id="t_run", objective="Running when crash", status="running")

        await repo.create_approval(
            approval_id="ap_exp",
            raw_token="secret_exp",
            task_id="t_run",
            requested_action={"action": "click"},
            payload_hash="h1",
            expires_at=now - timedelta(seconds=10),
        )
        await repo.create_approval(
            approval_id="ap_valid",
            raw_token="secret_valid",
            task_id="t_run",
            requested_action={"action": "click"},
            payload_hash="h2",
            expires_at=now + timedelta(minutes=5),
        )

        summary = await repo.recover_on_startup(now=now)
        assert summary == {"interrupted_tasks": 1, "interrupted_queued": 0, "expired_approvals": 1}

        assert (await repo.get_task("t_done")).status == "completed"  # type: ignore[union-attr]
        assert (await repo.get_task("t_fail")).status == "failed"  # type: ignore[union-attr]
        assert (await repo.get_task("t_cancel")).status == "cancelled"  # type: ignore[union-attr]

        t_run = await repo.get_task("t_run")
        assert t_run is not None
        assert t_run.status == "interrupted"
        assert "restart" in (t_run.interruption_reason or "").lower()

        assert (await repo.get_approval("ap_exp")).status == "expired"  # type: ignore[union-attr]
        assert (await repo.get_approval("ap_valid")).status == "pending"  # type: ignore[union-attr]

        # Recovery recorded durable task_interrupted event
        events = await repo.list_events_since(after_id=0)
        assert any(e.task_id == "t_run" and e.event_type == "task_interrupted" for e in events)
    finally:
        await db.close()


def test_global_events_ws_multiclient_ordering_and_replay():
    bus = GlobalEventBus()
    app = create_app()
    app.state.event_bus = bus

    with TestClient(app) as client:
        with client.websocket_connect("/ws/events") as ws1, client.websocket_connect("/ws/events") as ws2:
            c1 = ws1.receive_json()
            c2 = ws2.receive_json()
            assert c1["event_type"] == "connected"
            assert c2["event_type"] == "connected"

            ev1 = bus.publish(event_type="task_created", task_id="t1", data={"status": "pending"})
            ev2 = bus.publish(event_type="task_started", task_id="t1", data={"status": "running"})

            for ws in (ws1, ws2):
                m1 = ws.receive_json()
                m2 = ws.receive_json()
                assert m1["event_id"] == ev1["event_id"]
                assert m2["event_id"] == ev2["event_id"]
                assert m2["seq"] > m1["seq"]

        # Reconnect with cursor ?after_seq=1 replays missed event #2
        with client.websocket_connect("/ws/events?after_seq=1") as ws_replay:
            conn = ws_replay.receive_json()
            assert conn["event_type"] == "connected"
            replayed = ws_replay.receive_json()
            assert replayed["seq"] == 2
            assert replayed["event_type"] == "task_started"

        # REST replay endpoint matches
        rest = client.get("/api/events?after_seq=1")
        assert rest.status_code == 200
        assert len(rest.json()["events"]) == 1
        assert rest.json()["events"][0]["event_type"] == "task_started"
