import asyncio
import re
import uuid
from dataclasses import dataclass, field
from typing import Literal
from playwright.async_api import Page
from pydantic import BaseModel

TabStrategy = Literal["reuse_active", "reuse_existing", "new_tab", "multi_tab"]
TabOwner = Literal["user", "agent"]
TabLifecycleState = Literal["idle", "active", "completed"]


class ManagedTabInfo(BaseModel):
    tab_id: str
    index: int
    url: str
    title: str
    owner: TabOwner
    active: bool
    state: TabLifecycleState = "idle"
    assigned_task_id: str | None = None
    last_task_id: str | None = None


@dataclass
class TabRecord:
    tab_id: str
    page: Page
    owner: TabOwner = "user"
    state: TabLifecycleState = "idle"
    assigned_task_id: str | None = None
    last_task_id: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def detect_tab_strategy(objective: str) -> TabStrategy:
    """Determine default tab strategy from user objective (validated by orchestrator)."""
    low = (objective or "").strip().lower()
    if any(
        phrase in low
        for phrase in (
            "in this tab",
            "same tab",
            "do not open another tab",
            "don't open another tab",
            "without opening a new tab",
        )
    ):
        return "reuse_active"

    if any(
        phrase in low
        for phrase in (
            "separate tabs",
            "multiple tabs",
            "independent tabs",
            "two tabs",
            "three tabs",
            "different tabs",
        )
    ) or (
        re.search(r"\bcompare\b", low)
        and re.search(r"\b(and|vs\.?|versus)\b", low)
        and not re.search(r"\b(their|those|these)\b", low)
    ):
        return "multi_tab"

    if any(
        phrase in low
        for phrase in (
            "in a new tab",
            "new tab",
            "another tab",
            "without disturbing",
        )
    ):
        return "new_tab"

    if any(phrase in low for phrase in ("current tab", "current page")):
        return "reuse_active"

    if any(phrase in low for phrase in ("switch back to", "go back to", "existing tab")):
        return "reuse_existing"

    return "reuse_active"


def looks_like_followup(objective: str) -> bool:
    """Heuristic check for session-continuity follow-up commands."""
    low = (objective or "").strip().lower()
    return bool(
        re.search(
            r"^\s*(now\s+|then\s+)?(compare|which one|which of|show me more|tell me more|explain|continue)",
            low,
        )
        or re.search(r"\b(their|those|these|that one|the previous|same laptops|above)\b", low)
    )


class TabOwnershipRegistry:
    """Tracks tab ownership, task assignment, and per-tab async locks."""

    def __init__(self) -> None:
        self._by_page_id: dict[int, TabRecord] = {}
        self._by_tab_id: dict[str, TabRecord] = {}

    def register(
        self,
        page: Page,
        *,
        owner: TabOwner = "user",
        task_id: str | None = None,
    ) -> TabRecord:
        pid = id(page)
        existing = self._by_page_id.get(pid)
        if existing is not None:
            return existing
        tab_id = f"tab_{uuid.uuid4().hex[:8]}"
        rec = TabRecord(
            tab_id=tab_id,
            page=page,
            owner=owner,
            state="active" if task_id else "idle",
            assigned_task_id=task_id,
            last_task_id=task_id,
        )
        self._by_page_id[pid] = rec
        self._by_tab_id[tab_id] = rec
        return rec

    def get_by_page(self, page: Page) -> TabRecord | None:
        return self._by_page_id.get(id(page))

    def get_by_id(self, tab_id: str) -> TabRecord | None:
        rec = self._by_tab_id.get(tab_id)
        if rec is not None and rec.page.is_closed():
            self.unregister(rec.page)
            return None
        return rec

    def unregister(self, page: Page) -> None:
        rec = self._by_page_id.pop(id(page), None)
        if rec is not None:
            self._by_tab_id.pop(rec.tab_id, None)

    def sync_pages(self, pages: list[Page]) -> list[TabRecord]:
        alive_ids = {id(p) for p in pages if not p.is_closed()}
        for pid in list(self._by_page_id.keys()):
            if pid not in alive_ids:
                rec = self._by_page_id.pop(pid)
                self._by_tab_id.pop(rec.tab_id, None)
        return [self.register(p, owner="user") for p in pages if not p.is_closed()]

    def assign_task(self, tab_id: str, task_id: str) -> None:
        rec = self.get_by_id(tab_id)
        if rec is None:
            raise KeyError(f"Tab '{tab_id}' not found.")
        if rec.assigned_task_id is not None and rec.assigned_task_id != task_id:
            raise RuntimeError(
                f"Tab '{tab_id}' is currently assigned to active task '{rec.assigned_task_id}'."
            )
        rec.assigned_task_id = task_id
        rec.last_task_id = task_id
        rec.state = "active"

    def release_task(self, tab_id: str, task_id: str) -> None:
        rec = self.get_by_id(tab_id)
        if rec is None:
            return
        if rec.assigned_task_id == task_id:
            rec.assigned_task_id = None
            rec.state = "completed"

    def can_close(
        self,
        tab_id: str,
        *,
        requesting_task_id: str | None = None,
        allow_agent_tab_close: bool = False,
    ) -> tuple[bool, str]:
        rec = self.get_by_id(tab_id)
        if rec is None:
            return False, "Tab does not exist."
        if rec.owner == "user":
            return False, "User-owned tabs cannot be closed automatically."
        if rec.assigned_task_id is not None and rec.assigned_task_id != requesting_task_id:
            return False, f"Tab is owned by active task '{rec.assigned_task_id}'."
        if not allow_agent_tab_close:
            return False, "Agent-created tabs remain open by default."
        return True, "Tab may be closed."

    def get_lock(self, tab_id: str) -> asyncio.Lock:
        rec = self.get_by_id(tab_id)
        if rec is None:
            raise KeyError(f"Tab '{tab_id}' not found.")
        return rec.lock
