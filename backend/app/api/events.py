import asyncio
import logging
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])


class GlobalEventBus:
    """Bounded, multi-client global event broadcaster for `/ws/events` with replay cursor."""

    def __init__(self, *, max_history: int = 500, max_queue_size: int = 200) -> None:
        self._max_queue_size = max_queue_size
        self._seq = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def latest_seq(self) -> int:
        return self._seq

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def events_since(self, after_seq: int = 0) -> list[dict[str, Any]]:
        return [ev for ev in self._history if ev.get("seq", 0) > after_seq]

    def publish(
        self,
        *,
        event_type: str,
        task_id: str | None = None,
        data: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        envelope: dict[str, Any] = {
            "event_id": event_id or uuid.uuid4().hex,
            "seq": self._seq,
            "event_type": event_type,
            "task_id": task_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data or {},
        }
        self._history.append(envelope)
        for q in list(self._subscribers):
            try:
                q.put_nowait(envelope)
            except asyncio.QueueFull:
                logger.warning("Dropping global WS event for slow client (seq=%s)", self._seq)
        return envelope

    def clear_subscribers(self) -> None:
        self._subscribers.clear()


_default_event_bus = GlobalEventBus()


def get_default_event_bus() -> GlobalEventBus:
    return _default_event_bus


def _get_event_bus(obj: object) -> GlobalEventBus:
    app = getattr(obj, "app", None)
    if app is not None and hasattr(app.state, "event_bus"):
        return app.state.event_bus  # type: ignore[no-any-return]
    return _default_event_bus


@router.get("/api/events")
async def list_recent_events(request: Request, after_seq: int = 0) -> dict[str, Any]:
    bus = _get_event_bus(request)
    events = bus.events_since(after_seq)
    if not events and hasattr(request.app.state, "task_repo"):
        repo = request.app.state.task_repo
        try:
            rows = await repo.list_events_since(after_id=after_seq, limit=200)
            db_events = [
                {
                    "event_id": r.event_id,
                    "seq": r.id,
                    "event_type": r.event_type,
                    "task_id": r.task_id,
                    "timestamp": r.timestamp.isoformat(),
                    "data": {**(r.data_json or {}), "step": r.step_number, "message": r.message},
                }
                for r in rows
            ]
            if db_events:
                return {
                    "latest_seq": db_events[-1]["seq"],
                    "events": db_events,
                    "source": "database",
                }
        except Exception as exc:
            logger.warning("Failed to query durable events from DB: %s", exc)
    return {
        "latest_seq": bus.latest_seq,
        "events": events,
    }


@router.websocket("/ws/events")
async def global_events_ws(websocket: WebSocket) -> None:
    bus = _get_event_bus(websocket)
    after_raw = websocket.query_params.get("after_seq", "0")
    try:
        after_seq = max(0, int(after_raw))
    except ValueError:
        after_seq = 0

    await websocket.accept()
    queue = bus.subscribe()

    # Send initial sync envelope + any missed events since `after_seq`.
    await websocket.send_json(
        {
            "event_type": "connected",
            "latest_seq": bus.latest_seq,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    if after_seq > 0:
        for missed in bus.events_since(after_seq):
            await websocket.send_json(missed)

    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15.0)
                await websocket.send_json(event)
            except asyncio.TimeoutError:
                await websocket.send_json(
                    {
                        "event_type": "heartbeat",
                        "latest_seq": bus.latest_seq,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(queue)
