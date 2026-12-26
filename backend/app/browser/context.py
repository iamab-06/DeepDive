import asyncio
from dataclasses import dataclass
from playwright.async_api import Page

from app.browser.session import BrowserSession


@dataclass
class TaskBrowserContext:
    """Task-scoped handle binding one AgentLoop strictly to its assigned Page.

    Once assigned, the task never relies on `BrowserSession.get_active_page()`
    so manual user tab switches or concurrent tasks cannot redirect it.
    """

    session: BrowserSession
    task_id: str
    tab_id: str
    page: Page
    lock: asyncio.Lock

    @property
    def is_alive(self) -> bool:
        return self.session.is_connected and not self.page.is_closed()

    def get_page(self) -> Page:
        if not self.session.is_connected:
            raise RuntimeError(f"Browser disconnected while running task '{self.task_id}'.")
        if self.page.is_closed():
            raise RuntimeError(
                f"Assigned tab '{self.tab_id}' for task '{self.task_id}' was closed."
            )
        return self.page

    def update_page(self, new_tab_id: str, new_page: Page, new_lock: asyncio.Lock) -> None:
        """Atomically rebind this task context to a newly opened popup tab owned by the task."""
        self.tab_id = new_tab_id
        self.page = new_page
        self.lock = new_lock

    def get_tab_index(self) -> int:
        if self.page.is_closed():
            return -1
        pages = self.session.pages
        if self.page in pages:
            return pages.index(self.page)
        return -1
