import asyncio
import time
from urllib.parse import urlparse
from playwright.async_api import Page

from app.browser.actions import (
    ActionExecutionResult,
    AdjustSliderAction,
    BrowserAction,
    ClickAction,
    ClickAtAction,
    CloseTabAction,
    DragBetweenAction,
    MoveMouseAction,
    NavigateAction,
    NewTabAction,
    PageObservation,
    PressKeyAction,
    ScrollAction,
    SelectOptionAction,
    SetRangeAction,
    SwitchTabAction,
    TypeAction,
    WaitAction,
)
from app.browser.session import BrowserSession

# Hard baseline safety check inside the executor as defense-in-depth
# (the full independent PermissionEngine arrives in Batch B).
_BLOCKED_SCHEMES = {"javascript", "data", "file", "chrome", "edge", "brave", "about", "vbscript"}


def _validate_element_id(element_id: str) -> str:
    if not element_id.startswith("e") or not element_id[1:].isdigit():
        raise ValueError(f"Invalid element_id '{element_id}'. Expected format like 'e1'.")
    return f'[data-deepdive-id="{element_id}"]'


def _validate_url_scheme(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme.lower() in _BLOCKED_SCHEMES:
        raise ValueError(f"Blocked URL scheme: '{parsed.scheme}'.")
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Only http/https URLs are permitted, got '{parsed.scheme or 'none'}'.")


class ActionExecutor:
    """Executes validated structured BrowserAction objects via Playwright."""

    def __init__(self, action_timeout_ms: int = 8_000) -> None:
        self.action_timeout_ms = action_timeout_ms

    async def execute(
        self,
        session: BrowserSession,
        action: BrowserAction,
        *,
        target_page: Page | None = None,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
        requesting_task_id: str | None = None,
    ) -> ActionExecutionResult:
        if target_page is not None:
            if target_page.is_closed():
                return ActionExecutionResult(
                    action=action.action,
                    success=False,
                    latency_ms=0.0,
                    url_before="",
                    url_after="",
                    error="Assigned browser tab was closed.",
                )
            page = target_page
        else:
            page = await session.get_active_page()
        url_before = page.url
        start = time.perf_counter()
        nav_latency_ms: float | None = None

        try:
            pages_before = list(session.pages)
            expect_popup = False
            if isinstance(action, ClickAction):
                try:
                    sel = _validate_element_id(action.element_id)
                    target_attr = await page.locator(sel).first.get_attribute("target", timeout=500)
                    expect_popup = (target_attr or "").lower() == "_blank"
                except Exception:
                    expect_popup = False

            popup_page = None
            detail = f"Executed {action.action}"
            if expect_popup:
                try:
                    async with page.context.expect_page(timeout=3_000) as page_info:
                        detail, nav_latency_ms = await self._dispatch(
                            session,
                            page,
                            action,
                            expected_observation_id=expected_observation_id,
                            current_observation=current_observation,
                            cancel_event=cancel_event,
                            requesting_task_id=requesting_task_id,
                        )
                    popup_page = await page_info.value
                except Exception:
                    popup_page = None
            else:
                detail, nav_latency_ms = await self._dispatch(
                    session,
                    page,
                    action,
                    expected_observation_id=expected_observation_id,
                    current_observation=current_observation,
                    cancel_event=cancel_event,
                    requesting_task_id=requesting_task_id,
                )

            pages_after = list(session.pages)
            new_pages = [
                p
                for p in pages_after
                if not any(p is prev for prev in pages_before)
                and not p.is_closed()
                and session.tab_registry.get_by_page(p) is None
            ]
            if (
                popup_page is not None
                and not popup_page.is_closed()
                and not any(popup_page is np for np in new_pages)
                and session.tab_registry.get_by_page(popup_page) is None
            ):
                new_pages.append(popup_page)

            opened_new_tab = False
            if new_pages and isinstance(action, ClickAction):
                # Follow target="_blank" / popup links opened by a click on the task's page.
                popup = new_pages[-1]
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=5_000)
                except Exception:
                    pass
                opened_new_tab = True
                if requesting_task_id is not None:
                    session.tab_registry.register(popup, owner="agent", task_id=requesting_task_id)
                after_page = popup
                detail = f"{detail} (opened new tab {popup.url})"
            else:
                after_page = target_page if target_page is not None else await session.get_active_page()
            url_after = "" if after_page.is_closed() else after_page.url
            return ActionExecutionResult(
                action=action.action,
                success=True,
                latency_ms=round((time.perf_counter() - start) * 1000, 1),
                navigation_latency_ms=nav_latency_ms,
                url_before=url_before,
                url_after=url_after,
                opened_new_tab=opened_new_tab,
                detail=detail,
            )
        except Exception as exc:
            url_after = ""
            try:
                after_page = target_page if target_page is not None else await session.get_active_page()
                if not after_page.is_closed():
                    url_after = after_page.url
            except Exception:
                pass
            return ActionExecutionResult(
                action=action.action,
                success=False,
                latency_ms=round((time.perf_counter() - start) * 1000, 1),
                navigation_latency_ms=nav_latency_ms,
                url_before=url_before,
                url_after=url_after,
                error=str(exc),
            )

    async def _resolve_element(
        self,
        page: Page,
        element_id: str,
        expected_observation_id: str | None,
    ):
        selector = _validate_element_id(element_id)
        locator = page.locator(selector).first
        if expected_observation_id is not None:
            if await locator.count() == 0:
                raise ValueError(
                    f"Stale element_id '{element_id}' (not found in current DOM; expected observation '{expected_observation_id}'). Re-observe the page."
                )
            actual_obs = await locator.get_attribute("data-deepdive-obs", timeout=self.action_timeout_ms)
            if actual_obs != expected_observation_id:
                raise ValueError(
                    f"Stale element_id '{element_id}' (expected observation '{expected_observation_id}', got '{actual_obs}'). Re-observe the page."
                )
        return locator

    async def _validate_visual_coords(
        self,
        page: Page,
        action_obs_id: str,
        points: list[tuple[float, float]],
        *,
        expected_observation_id: str | None,
        current_observation: PageObservation | None,
    ) -> None:
        if expected_observation_id is not None and action_obs_id != expected_observation_id:
            raise ValueError(
                f"Stale observation_id '{action_obs_id}' (expected '{expected_observation_id}'). Re-observe before acting."
            )
        if current_observation is not None:
            if action_obs_id != current_observation.observation_id:
                raise ValueError(
                    f"Stale observation_id '{action_obs_id}' (expected '{current_observation.observation_id}')."
                )
            if page.url != current_observation.url:
                raise ValueError(
                    f"Page navigated from '{current_observation.url}' to '{page.url}'; old coordinates invalidated."
                )

        vp = await page.evaluate(
            "() => ({ w: window.innerWidth || document.documentElement.clientWidth, h: window.innerHeight || document.documentElement.clientHeight })"
        )
        vw = float(vp["w"])
        vh = float(vp["h"])

        if current_observation is not None and (
            abs(vw - current_observation.viewport_width) > 2
            or abs(vh - current_observation.viewport_height) > 2
        ):
            raise ValueError(
                f"Viewport resized ({current_observation.viewport_width}x{current_observation.viewport_height} -> {vw:.0f}x{vh:.0f}); coordinates invalidated."
            )

        for x, y in points:
            if x < 0 or y < 0 or x >= vw or y >= vh:
                raise ValueError(
                    f"Coordinates ({x:.1f}, {y:.1f}) are outside visible viewport ({vw:.0f}x{vh:.0f})."
                )

    async def _dispatch(
        self,
        session: BrowserSession,
        page: Page,
        action: BrowserAction,
        *,
        expected_observation_id: str | None = None,
        current_observation: PageObservation | None = None,
        cancel_event: asyncio.Event | None = None,
        requesting_task_id: str | None = None,
    ) -> tuple[str, float | None]:
        if isinstance(action, NavigateAction):
            _validate_url_scheme(action.url)
            nav_start = time.perf_counter()
            await page.goto(action.url, wait_until="domcontentloaded", timeout=self.action_timeout_ms * 2)
            nav_ms = round((time.perf_counter() - nav_start) * 1000, 1)
            return f"Navigated to {page.url}", nav_ms

        if isinstance(action, ClickAction):
            locator = await self._resolve_element(page, action.element_id, expected_observation_id)
            navigated = False

            def _on_nav(frame) -> None:  # type: ignore[no-untyped-def]
                nonlocal navigated
                if frame == page.main_frame:
                    navigated = True

            page.on("framenavigated", _on_nav)
            try:
                await locator.click(timeout=self.action_timeout_ms)
                # Brief settle for closing modals/popovers, SPA updates, or navigation start.
                await asyncio.sleep(0.3)
            finally:
                try:
                    page.remove_listener("framenavigated", _on_nav)
                except Exception:
                    pass

            if navigated:
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5_000)
                except Exception:
                    pass
                return f"Clicked {action.element_id} (navigated to {page.url})", None
            return f"Clicked {action.element_id}", None

        if isinstance(action, TypeAction):
            locator = await self._resolve_element(page, action.element_id, expected_observation_id)
            if action.clear_first:
                await locator.fill(action.text, timeout=self.action_timeout_ms)
            else:
                await locator.type(action.text, timeout=self.action_timeout_ms)
            if action.press_enter:
                await locator.press("Enter", timeout=self.action_timeout_ms)
            # Brief settle for async autocomplete dropdowns and SPA state updates.
            await asyncio.sleep(0.25)
            return f"Typed into {action.element_id}", None

        if isinstance(action, SelectOptionAction):
            locator = await self._resolve_element(page, action.element_id, expected_observation_id)
            await locator.select_option(value=action.value, timeout=self.action_timeout_ms)
            return f"Selected '{action.value}' on {action.element_id}", None

        if isinstance(action, AdjustSliderAction):
            locator = await self._resolve_element(page, action.element_id, expected_observation_id)
            detail = await self._adjust_single_slider(page, locator, action.element_id, action.target_value)
            return detail, None

        if isinstance(action, SetRangeAction):
            if action.min_value is None and action.max_value is None:
                raise ValueError("SetRangeAction requires at least one of min_value or max_value.")
            if (
                action.min_value is not None
                and action.max_value is not None
                and action.min_value > action.max_value
            ):
                raise ValueError(
                    f"Invalid range: min_value ({action.min_value}) cannot exceed max_value ({action.max_value})."
                )
            locator = await self._resolve_element(page, action.element_id, expected_observation_id)
            detail = await self._set_range_control(
                page,
                locator,
                action.element_id,
                min_value=action.min_value,
                max_value=action.max_value,
                expected_observation_id=expected_observation_id,
            )
            return detail, None

        if isinstance(action, ScrollAction):
            delta = action.amount if action.direction == "down" else -action.amount
            await page.mouse.wheel(0, delta)
            return f"Scrolled {action.direction} by {action.amount}px", None

        if isinstance(action, PressKeyAction):
            await page.keyboard.press(action.key)
            return f"Pressed key '{action.key}'", None

        if isinstance(action, SwitchTabAction):
            if requesting_task_id is not None:
                open_pages = session.pages
                if action.tab_index < 0 or action.tab_index >= len(open_pages):
                    raise IndexError(f"Tab index {action.tab_index} out of range (0..{len(open_pages) - 1}).")
                candidate = open_pages[action.tab_index]
                rec = session.tab_registry.get_by_page(candidate)
                if rec is None or rec.assigned_task_id != requesting_task_id:
                    owner_desc = (
                        f"task '{rec.assigned_task_id}'"
                        if rec is not None and rec.assigned_task_id
                        else (f"owner='{rec.owner}'" if rec is not None else "unregistered")
                    )
                    raise PermissionError(
                        f"Task '{requesting_task_id}' cannot switch to tab {action.tab_index} ({owner_desc})."
                    )
                # Do not mutate global session._active_page or call bring_to_front() during task execution.
                return f"Verified task-owned tab {action.tab_index}", None
            await session.switch_tab(action.tab_index)
            return f"Switched to tab {action.tab_index}", None

        if isinstance(action, NewTabAction):
            if action.url:
                _validate_url_scheme(action.url)
            nav_start = time.perf_counter()
            new_page = await session.new_tab(
                action.url,
                owner="agent",
                task_id=requesting_task_id,
                focus=(requesting_task_id is None),
            )
            nav_ms = round((time.perf_counter() - nav_start) * 1000, 1) if action.url else None
            return f"Opened new tab ({new_page.url})", nav_ms

        if isinstance(action, CloseTabAction):
            await session.close_tab(action.tab_index, requesting_task_id=requesting_task_id)
            return "Closed tab", None

        if isinstance(action, ClickAtAction):
            await self._validate_visual_coords(
                page,
                action.observation_id,
                [(action.x, action.y)],
                expected_observation_id=expected_observation_id,
                current_observation=current_observation,
            )
            await page.mouse.click(
                action.x,
                action.y,
                button=action.button,
                click_count=action.click_count,
            )
            await asyncio.sleep(0.25)
            return f"Clicked at ({action.x:.0f}, {action.y:.0f}) [{action.button}x{action.click_count}]", None

        if isinstance(action, MoveMouseAction):
            await self._validate_visual_coords(
                page,
                action.observation_id,
                [(action.x, action.y)],
                expected_observation_id=expected_observation_id,
                current_observation=current_observation,
            )
            await page.mouse.move(action.x, action.y)
            return f"Moved mouse to ({action.x:.0f}, {action.y:.0f})", None

        if isinstance(action, DragBetweenAction):
            await self._validate_visual_coords(
                page,
                action.observation_id,
                [(action.start_x, action.start_y), (action.end_x, action.end_y)],
                expected_observation_id=expected_observation_id,
                current_observation=current_observation,
            )
            steps = max(8, min(30, action.duration_ms // 20))
            step_delay = (action.duration_ms / 1000.0) / steps
            mouse_down = False
            await page.mouse.move(action.start_x, action.start_y)
            try:
                await page.mouse.down()
                mouse_down = True
                for i in range(1, steps + 1):
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Drag cancelled mid-operation.")
                    t = i / steps
                    ix = action.start_x + (action.end_x - action.start_x) * t
                    iy = action.start_y + (action.end_y - action.start_y) * t
                    await page.mouse.move(ix, iy)
                    await asyncio.sleep(step_delay)
            finally:
                if mouse_down:
                    try:
                        await page.mouse.up()
                    except Exception:
                        pass
            await asyncio.sleep(0.25)
            return (
                f"Dragged from ({action.start_x:.0f}, {action.start_y:.0f}) "
                f"to ({action.end_x:.0f}, {action.end_y:.0f})",
                None,
            )

        if isinstance(action, WaitAction):
            await asyncio.sleep(action.seconds)
            return f"Waited {action.seconds}s", None

        raise ValueError(f"Action '{action.action}' is a control action and is not executed by ActionExecutor.")

    async def _read_slider_state(self, locator) -> dict:
        return await locator.evaluate(
            """(el) => {
              const parseNum = (v) => {
                if (v === null || v === undefined || v === '') return null;
                const n = Number(v);
                return Number.isFinite(n) ? n : null;
              };
              const rect = el.getBoundingClientRect();
              const track = el.closest('[data-range], .range-slider, [role="group"]') || el.parentElement;
              const tRect = track ? track.getBoundingClientRect() : rect;
              const orientAttr = (el.getAttribute('aria-orientation') || '').toLowerCase();
              const orientation = (orientAttr === 'vertical' || rect.height > rect.width * 1.5 || tRect.height > tRect.width * 1.5)
                ? 'vertical' : 'horizontal';
              const tag = el.tagName.toLowerCase();
              const isNative = tag === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'range';
              return {
                isNative,
                tag,
                orientation,
                min: parseNum(el.getAttribute('aria-valuemin') ?? el.getAttribute('min')),
                max: parseNum(el.getAttribute('aria-valuemax') ?? el.getAttribute('max')),
                val: parseNum(el.getAttribute('aria-valuenow') ?? (typeof el.value === 'string' ? el.value : null)),
                step: parseNum(el.getAttribute('step')) ?? 1,
                disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true',
                bbox: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
                track: { x: tRect.x, y: tRect.y, width: tRect.width, height: tRect.height },
              };
            }"""
        )

    @staticmethod
    def _validate_and_snap_target(state: dict, target: float) -> float:
        if state["disabled"]:
            raise ValueError("Slider control is disabled.")
        min_v = state["min"]
        max_v = state["max"]
        step = state["step"] or 1.0
        if min_v is not None and target < min_v:
            raise ValueError(f"Target value {target} is below slider minimum {min_v}.")
        if max_v is not None and target > max_v:
            raise ValueError(f"Target value {target} is above slider maximum {max_v}.")
        if min_v is not None and step > 0:
            steps = round((target - min_v) / step)
            snapped = min_v + steps * step
            if max_v is not None:
                snapped = min(snapped, max_v)
            snapped = round(max(snapped, min_v), 6)
            return int(snapped) if float(snapped).is_integer() else snapped
        return target

    async def _adjust_single_slider(self, page: Page, locator, element_id: str, target_value: float) -> str:
        state = await self._read_slider_state(locator)
        target = self._validate_and_snap_target(state, target_value)
        min_v = state["min"]
        max_v = state["max"]
        step = state["step"] or 1.0
        tol = max(abs(step) * 0.51, 0.01)

        # Tier 1: Native HTML <input type="range"> using Playwright fill() (trusted input/change events).
        if state["isNative"]:
            str_target = str(int(target)) if float(target).is_integer() else str(target)
            await locator.fill(str_target, timeout=self.action_timeout_ms)
            await asyncio.sleep(0.15)
            after = await self._read_slider_state(locator)
            actual = after["val"]
            if actual is not None and abs(actual - target) <= tol:
                return f"Set native slider {element_id} to {actual:g} (target {target:g})"
            raise ValueError(
                f"Native slider {element_id} value verification failed: got {actual}, expected {target:g}."
            )

        # Tier 2: Keyboard-based adjustment (Home/End/Arrow keys) for ARIA sliders.
        await locator.focus(timeout=self.action_timeout_ms)
        if min_v is not None and target == min_v:
            await page.keyboard.press("Home")
            await asyncio.sleep(0.1)
        elif max_v is not None and target == max_v:
            await page.keyboard.press("End")
            await asyncio.sleep(0.1)
        else:
            cur = state["val"]
            if cur is not None and abs(target - cur) / step <= 60:
                key = "ArrowRight" if target > cur else "ArrowLeft"
                if state["orientation"] == "vertical":
                    key = "ArrowUp" if target > cur else "ArrowDown"
                presses = int(round(abs(target - cur) / step))
                for _ in range(presses):
                    await page.keyboard.press(key)
                await asyncio.sleep(0.1)

        after_kb = await self._read_slider_state(locator)
        if after_kb["val"] is not None and abs(after_kb["val"] - target) <= tol:
            return f"Adjusted slider {element_id} via keyboard to {after_kb['val']:g} (target {target:g})"

        # Tier 3: Coordinate-based pointer drag on track bounding box (orientation-aware).
        if min_v is None or max_v is None or max_v <= min_v:
            raise ValueError(
                f"Slider {element_id} could not reach {target:g} (got {after_kb['val']}) and lacks min/max bounds for pointer drag."
            )

        ratio = (target - min_v) / (max_v - min_v)
        b = after_kb["bbox"]
        t = after_kb["track"]
        start_x = b["x"] + b["width"] / 2
        start_y = b["y"] + b["height"] / 2

        if after_kb["orientation"] == "vertical":
            end_x = start_x
            end_y = t["y"] + t["height"] * (1.0 - ratio)
        else:
            end_x = t["x"] + t["width"] * ratio
            end_y = start_y

        await page.mouse.move(start_x, start_y)
        await page.mouse.down()
        await page.mouse.move(end_x, end_y, steps=8)
        await page.mouse.up()
        await asyncio.sleep(0.2)

        after_drag = await self._read_slider_state(locator)
        actual = after_drag["val"]
        if actual is not None and abs(actual - target) <= max(tol, (max_v - min_v) * 0.06):
            return f"Dragged slider {element_id} to {actual:g} (target {target:g})"
        raise ValueError(
            f"Slider {element_id} adjustment verification failed: got {actual}, expected {target:g}."
        )

    async def _set_range_control(
        self,
        page: Page,
        locator,
        element_id: str,
        *,
        min_value: float | None,
        max_value: float | None,
        expected_observation_id: str | None,
    ) -> str:
        # Discover sibling handles inside the same range container.
        handle_ids: list[dict] = await locator.evaluate(
            """(el) => {
              const container = el.closest('[data-range], .range-slider, [role="group"]') || el.parentElement;
              if (!container) return [];
              const nodes = Array.from(container.querySelectorAll('input[type="range"], [role="slider"]'));
              return nodes.map((n, idx) => ({
                id: n.getAttribute('data-deepdive-id') || '',
                name: (n.getAttribute('aria-label') || n.getAttribute('name') || '').toLowerCase(),
                idx,
              }));
            }"""
        )

        if len(handle_ids) < 2:
            target = min_value if min_value is not None else max_value
            assert target is not None
            return await self._adjust_single_slider(page, locator, element_id, target)

        min_entry = next((h for h in handle_ids if any(w in h["name"] for w in ("min", "start", "from", "earliest", "lower"))), handle_ids[0])
        max_entry = next((h for h in handle_ids if any(w in h["name"] for w in ("max", "end", "to", "latest", "upper"))), handle_ids[-1])

        notes: list[str] = []
        if min_value is not None and min_entry["id"]:
            min_loc = await self._resolve_element(page, min_entry["id"], expected_observation_id)
            notes.append(await self._adjust_single_slider(page, min_loc, min_entry["id"], min_value))
        if max_value is not None and max_entry["id"]:
            max_loc = await self._resolve_element(page, max_entry["id"], expected_observation_id)
            notes.append(await self._adjust_single_slider(page, max_loc, max_entry["id"], max_value))
        return " | ".join(notes) or f"Updated range control {element_id}"
