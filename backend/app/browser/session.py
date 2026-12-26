import asyncio
import ipaddress
import logging
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from app.browser.actions import TabInfo
from app.browser.tab_manager import ManagedTabInfo, TabOwner, TabOwnershipRegistry

logger = logging.getLogger(__name__)

_ALLOWED_CDP_SCHEMES = {"http", "https", "ws", "wss"}


def validate_cdp_url(cdp_url: str) -> str:
    """Validate that a CDP endpoint is strictly local (loopback-only) and well-formed.

    Never allows connecting to remote/LAN debugging ports or URLs with embedded credentials.
    """
    raw = (cdp_url or "").strip()
    if not raw:
        raise ValueError("CDP URL cannot be empty.")

    parsed = urlparse(raw)
    if parsed.scheme.lower() not in _ALLOWED_CDP_SCHEMES:
        raise ValueError(f"Unsupported CDP scheme '{parsed.scheme}'. Allowed: http, https, ws, wss.")
    if parsed.username or parsed.password:
        raise ValueError("CDP URL must not contain embedded credentials.")

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("CDP URL is missing a hostname.")

    if host != "localhost":
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(
                f"CDP endpoint host '{host}' is not allowed. Only loopback hosts (127.0.0.1, localhost, ::1) are permitted."
            ) from exc
        if not ip.is_loopback:
            raise ValueError(
                f"CDP endpoint IP '{host}' is not a loopback address. Remote debugging ports are blocked."
            )

    return raw


class BrowserSession:
    """Manages a Playwright-backed Chromium browser session.

    Supports two modes:
      1. Managed persistent/ephemeral Chromium (default for MVP and tests).
      2. Attach to an explicitly authorized existing Chromium browser over CDP
         (loopback-only, validated by `validate_cdp_url`). Closing a CDP session
         disconnects Playwright without terminating the user's browser.
    """

    def __init__(
        self,
        *,
        headless: bool = False,
        user_data_dir: str | Path | None = None,
        cdp_url: str | None = None,
        viewport: dict[str, int] | None = None,
        default_timeout_ms: int = 10_000,
    ) -> None:
        self.headless = headless
        self.user_data_dir = str(user_data_dir) if user_data_dir else None
        self.cdp_url = validate_cdp_url(cdp_url) if cdp_url else None
        self.viewport = viewport or {"width": 1280, "height": 800}
        self.default_timeout_ms = default_timeout_ms

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._active_page: Page | None = None
        self._attached_via_cdp: bool = False
        self._disconnected: bool = False
        self._lifecycle_lock: asyncio.Lock | None = None
        self._lifecycle_lock_loop: asyncio.AbstractEventLoop | None = None
        self.tab_registry = TabOwnershipRegistry()

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lifecycle_lock is None or self._lifecycle_lock_loop is not loop:
            self._lifecycle_lock = asyncio.Lock()
            self._lifecycle_lock_loop = loop
        return self._lifecycle_lock

    @property
    def attached_via_cdp(self) -> bool:
        return self._attached_via_cdp

    @property
    def is_started(self) -> bool:
        return self._context is not None and not self._disconnected

    @property
    def is_connected(self) -> bool:
        if self._context is None or self._disconnected:
            return False
        if self._browser is not None:
            return self._browser.is_connected()
        return True

    def _on_browser_disconnected(self) -> None:
        logger.warning("BrowserSession disconnected from browser (cdp=%s)", self._attached_via_cdp)
        self._disconnected = True

    async def start(self) -> None:
        if self.is_connected:
            return

        async with self._get_lifecycle_lock():
            if self.is_connected:
                return

            # Clean up stale state if reconnecting after a disconnect.
            if self._playwright is not None:
                await self.close()

            self._disconnected = False
            try:
                self._playwright = await async_playwright().start()

                if self.cdp_url:
                    validated = validate_cdp_url(self.cdp_url)
                    logger.info("Connecting to authorized browser via CDP: %s", validated)
                    self._browser = await self._playwright.chromium.connect_over_cdp(validated)
                    self._browser.on("disconnected", self._on_browser_disconnected)
                    self._attached_via_cdp = True
                    self._context = (
                        self._browser.contexts[0]
                        if self._browser.contexts
                        else await self._browser.new_context(viewport=self.viewport)
                    )
                elif self.user_data_dir:
                    Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
                    self._context = await self._playwright.chromium.launch_persistent_context(
                        user_data_dir=self.user_data_dir,
                        headless=self.headless,
                        viewport=self.viewport,
                    )
                else:
                    self._browser = await self._playwright.chromium.launch(headless=self.headless)
                    self._browser.on("disconnected", self._on_browser_disconnected)
                    self._context = await self._browser.new_context(viewport=self.viewport)

                self._context.set_default_timeout(self.default_timeout_ms)
                if self._context.pages:
                    self.tab_registry.sync_pages(self._context.pages)
                    self._active_page = self._context.pages[0]
                else:
                    page = await self._context.new_page()
                    self.tab_registry.register(page, owner="agent" if not self._attached_via_cdp else "user")
                    self._active_page = page
                logger.info(
                    "BrowserSession started (cdp=%s, headless=%s, tabs=%d)",
                    self._attached_via_cdp,
                    self.headless,
                    len(self.pages),
                )
            except Exception:
                await self.close()
                raise

    async def reconnect(self) -> None:
        """Disconnect cleanly and re-attach to the configured browser / CDP endpoint."""
        async with self._get_lifecycle_lock():
            await self.close()
        await self.start()

    def _require_context(self) -> BrowserContext:
        if self._context is None or self._disconnected:
            raise RuntimeError("BrowserSession is disconnected. Call await session.start() or reconnect().")
        return self._context

    @property
    def pages(self) -> list[Page]:
        ctx = self._require_context()
        return [p for p in ctx.pages if not p.is_closed()]

    async def get_active_page(self) -> Page:
        ctx = self._require_context()
        if self._active_page is not None and not self._active_page.is_closed():
            return self._active_page
        open_pages = self.pages
        if open_pages:
            self._active_page = open_pages[-1]
        else:
            self._active_page = await ctx.new_page()
        return self._active_page

    def get_active_tab_index(self) -> int:
        open_pages = self.pages
        if self._active_page in open_pages:
            return open_pages.index(self._active_page)
        return 0

    async def list_tabs(self) -> list[TabInfo]:
        open_pages = self.pages
        self.tab_registry.sync_pages(open_pages)
        active_idx = self.get_active_tab_index()
        tabs: list[TabInfo] = []
        for idx, page in enumerate(open_pages):
            try:
                title = await page.title()
            except Exception:
                title = ""
            tabs.append(TabInfo(index=idx, url=page.url, title=title, active=(idx == active_idx)))
        return tabs

    async def list_managed_tabs(self) -> list[ManagedTabInfo]:
        open_pages = self.pages
        records = self.tab_registry.sync_pages(open_pages)
        active_idx = self.get_active_tab_index()
        result: list[ManagedTabInfo] = []
        for idx, rec in enumerate(records):
            try:
                title = await rec.page.title()
            except Exception:
                title = ""
            result.append(
                ManagedTabInfo(
                    tab_id=rec.tab_id,
                    index=idx,
                    url=rec.page.url,
                    title=title,
                    owner=rec.owner,
                    active=(idx == active_idx),
                    state=rec.state,
                    assigned_task_id=rec.assigned_task_id,
                    last_task_id=rec.last_task_id,
                )
            )
        return result

    async def new_tab(
        self,
        url: str | None = None,
        *,
        owner: TabOwner = "agent",
        task_id: str | None = None,
        focus: bool = True,
    ) -> Page:
        ctx = self._require_context()
        page = await ctx.new_page()
        self.tab_registry.register(page, owner=owner, task_id=task_id)
        if focus:
            self._active_page = page
        if url:
            await page.goto(url, wait_until="domcontentloaded")
        return page

    async def switch_tab(self, index: int) -> Page:
        open_pages = self.pages
        if index < 0 or index >= len(open_pages):
            raise IndexError(f"Tab index {index} out of range (0..{len(open_pages) - 1}).")
        self._active_page = open_pages[index]
        await self._active_page.bring_to_front()
        return self._active_page

    async def close_tab(
        self,
        index: int | None = None,
        *,
        requesting_task_id: str | None = None,
        force: bool = False,
    ) -> None:
        open_pages = self.pages
        if not open_pages:
            return
        target_idx = self.get_active_tab_index() if index is None else index
        if target_idx < 0 or target_idx >= len(open_pages):
            raise IndexError(f"Tab index {target_idx} out of range (0..{len(open_pages) - 1}).")
        page = open_pages[target_idx]
        rec = self.tab_registry.register(page, owner="user")
        if not force:
            allowed, reason = self.tab_registry.can_close(
                rec.tab_id,
                requesting_task_id=requesting_task_id,
                allow_agent_tab_close=True,
            )
            if not allowed:
                raise PermissionError(f"Refusing to close tab '{rec.tab_id}': {reason}")
        self.tab_registry.unregister(page)
        await page.close()
        remaining = self.pages
        self._active_page = remaining[-1] if remaining else None

    def get_page_for_tab(self, tab_id: str) -> Page | None:
        rec = self.tab_registry.get_by_id(tab_id)
        return rec.page if rec is not None else None

    async def close(self) -> None:
        try:
            # Never close or kill the user's browser when attached via CDP.
            if self._context is not None and not self._attached_via_cdp and not self._disconnected:
                await self._context.close()
            if self._browser is not None and not self._attached_via_cdp and not self._disconnected:
                await self._browser.close()
        except Exception as exc:
            logger.debug("Ignored error during BrowserSession close: %s", exc)
        finally:
            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
            self._context = None
            self._browser = None
            self._playwright = None
            self._active_page = None
            self._attached_via_cdp = False
            self._disconnected = False
