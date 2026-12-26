from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from app.browser.actions import (
    ActionExecutionResult,
    BrowserAction,
    ClickAction,
    CloseTabAction,
    NavigateAction,
    NewTabAction,
    PageObservation,
    PressKeyAction,
    ScrollAction,
    SwitchTabAction,
    TypeAction,
)
from app.browser.executor import ActionExecutor
from app.browser.observer import PageObserver
from app.browser.session import BrowserSession
from app.browser.tab_manager import ManagedTabInfo


@runtime_checkable
class BrowserAdapter(Protocol):
    """Backend-agnostic browser control interface used by DEEPDIVE."""

    @property
    def is_connected(self) -> bool: ...

    @property
    def mode(self) -> str: ...

    async def get_tabs(self) -> list[ManagedTabInfo]: ...

    async def create_tab(
        self,
        url: str | None = None,
        *,
        task_id: str | None = None,
        focus: bool = False,
    ) -> ManagedTabInfo: ...

    async def navigate(
        self,
        tab_id: str,
        url: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def observe(
        self,
        tab_id: str,
        *,
        include_screenshot: bool = False,
        annotate_screenshot: bool = True,
        max_elements: int = 80,
    ) -> PageObservation: ...

    async def click(
        self,
        tab_id: str,
        element_id: str,
        *,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def type(
        self,
        tab_id: str,
        element_id: str,
        text: str,
        *,
        clear_first: bool = True,
        press_enter: bool = False,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def scroll(
        self,
        tab_id: str,
        *,
        direction: str = "down",
        amount: int = 600,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def press_key(
        self,
        tab_id: str,
        key: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def switch_tab(
        self,
        tab_id: str,
        tab_index: int,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def close_tab(
        self,
        tab_id: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def execute_action(
        self,
        tab_id: str,
        action: BrowserAction,
        *,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult: ...

    async def release_task_tabs(self, task_id: str) -> None: ...


class PlaywrightBrowserAdapter:
    """Adapter wrapping the existing Playwright BrowserSession, PageObserver, and ActionExecutor."""

    def __init__(
        self,
        session: BrowserSession,
        observer: PageObserver | None = None,
        executor: ActionExecutor | None = None,
    ) -> None:
        self.session = session
        self.observer = observer or PageObserver()
        self.executor = executor or ActionExecutor()

    @property
    def is_connected(self) -> bool:
        return self.session.is_connected

    @property
    def mode(self) -> str:
        return "cdp" if self.session.attached_via_cdp else "managed"

    def _require_page(self, tab_id: str):
        page = self.session.get_page_for_tab(tab_id)
        if page is None or page.is_closed():
            raise RuntimeError(f"Tab '{tab_id}' is not open.")
        return page

    async def get_tabs(self) -> list[ManagedTabInfo]:
        return await self.session.list_managed_tabs()

    async def create_tab(
        self,
        url: str | None = None,
        *,
        task_id: str | None = None,
        focus: bool = False,
    ) -> ManagedTabInfo:
        page = await self.session.new_tab(url, owner="agent", task_id=task_id, focus=focus)
        rec = self.session.tab_registry.register(page, owner="agent", task_id=task_id)
        try:
            title = await page.title()
        except Exception:
            title = ""
        idx = self.session.pages.index(page) if page in self.session.pages else 0
        return ManagedTabInfo(
            tab_id=rec.tab_id,
            index=idx,
            url=page.url,
            title=title,
            owner=rec.owner,
            active=(idx == self.session.get_active_tab_index()),
            state=rec.state,
            assigned_task_id=rec.assigned_task_id,
            last_task_id=rec.last_task_id,
        )

    async def navigate(
        self,
        tab_id: str,
        url: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        return await self.execute_action(tab_id, NavigateAction(url=url), task_id=task_id)

    async def observe(
        self,
        tab_id: str,
        *,
        include_screenshot: bool = False,
        annotate_screenshot: bool = True,
        max_elements: int = 80,
    ) -> PageObservation:
        page = self._require_page(tab_id)
        return await self.observer.observe(
            self.session,
            target_page=page,
            include_screenshot=include_screenshot,
            annotate_screenshot=annotate_screenshot,
        )

    async def click(
        self,
        tab_id: str,
        element_id: str,
        *,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        return await self.execute_action(
            tab_id,
            ClickAction(element_id=element_id),
            expected_observation_id=expected_observation_id,
            task_id=task_id,
        )

    async def type(
        self,
        tab_id: str,
        element_id: str,
        text: str,
        *,
        clear_first: bool = True,
        press_enter: bool = False,
        expected_observation_id: str | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        return await self.execute_action(
            tab_id,
            TypeAction(
                element_id=element_id,
                text=text,
                clear_first=clear_first,
                press_enter=press_enter,
            ),
            expected_observation_id=expected_observation_id,
            task_id=task_id,
        )

    async def scroll(
        self,
        tab_id: str,
        *,
        direction: str = "down",
        amount: int = 600,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        dir_val = "up" if direction == "up" else "down"
        return await self.execute_action(
            tab_id,
            ScrollAction(direction=dir_val, amount=amount),
            task_id=task_id,
        )

    async def press_key(
        self,
        tab_id: str,
        key: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        return await self.execute_action(
            tab_id,
            PressKeyAction(key=key),
            task_id=task_id,
        )

    async def switch_tab(
        self,
        tab_id: str,
        tab_index: int,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        return await self.execute_action(
            tab_id,
            SwitchTabAction(tab_index=tab_index),
            task_id=task_id,
        )

    async def close_tab(
        self,
        tab_id: str,
        *,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        page = self._require_page(tab_id)
        pages = self.session.pages
        if page not in pages:
            return ActionExecutionResult(
                action="close_tab",
                success=False,
                latency_ms=0.0,
                url_before="",
                url_after="",
                error=f"Tab '{tab_id}' not found.",
            )
        idx = pages.index(page)
        return await self.execute_action(
            tab_id,
            CloseTabAction(tab_index=idx),
            task_id=task_id,
        )

    async def execute_action(
        self,
        tab_id: str,
        action: BrowserAction,
        *,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
        task_id: str | None = None,
    ) -> ActionExecutionResult:
        page = self._require_page(tab_id)
        return await self.executor.execute(
            self.session,
            action,
            target_page=page,
            expected_observation_id=expected_observation_id,
            current_observation=current_observation,
            cancel_event=cancel_event,
            requesting_task_id=task_id,
        )

    async def release_task_tabs(self, task_id: str) -> None:
        self.session.tab_registry.release_all_for_task(task_id)
