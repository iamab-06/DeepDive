# Browser Engine

The browser engine in `backend/app/browser/` manages browser lifecycles, tab ownership, page observation, and safe action execution.

## Modules

| Module | Responsibility |
|---|---|
| `session.py` | `BrowserSession` for `managed` Playwright Chromium and `cdp` loopback browser connections; `validate_cdp_url()` |
| `tab_manager.py` | `TabOwnershipRegistry`, per-tab `asyncio.Lock`, `detect_tab_strategy()`, `looks_like_followup()` |
| `context.py` | `TaskBrowserContext` binding a task to its assigned `Page`, `tab_id`, `PageObserver`, `ActionExecutor`, and lock |
| `observer.py` | `PageObserver` for DOM/ARIA extraction, `RangeMetadata`, `VisualRegion` detection, and Set-of-Mark overlays |
| `executor.py` | `ActionExecutor` for DOM actions, 3-tier slider control, CBVI pointer actions, and navigation safety |
| `actions.py` | `BrowserAction` discriminated union and observation/result Pydantic models |

---

## 1. `BrowserSession` & CDP Connectivity (`session.py`)

DEEPDIVE supports two browser modes configured via `BROWSER_MODE`:

- **`managed` (default)**: Launches a Playwright Chromium instance (`headless=False` by default for live visibility), optionally using `BROWSER_PROFILE_DIR`.
- **`cdp`**: Connects to an already-running authorized Chrome/Brave/Edge browser over Chrome DevTools Protocol (`connect_over_cdp(cdp_url)`).

### Security & Lifecycle Rules
- `validate_cdp_url()` enforces `http://` or `https://` and restricts hosts strictly to loopback addresses (`127.0.0.1`, `localhost`, `::1`). Non-loopback CDP URLs are rejected.
- Closing DEEPDIVE in CDP mode disconnects Playwright without terminating the user's browser process.
- `keep_tabs_open=True` ensures completed tasks leave their tabs open for user inspection.

---

## 2. Tab Management & Task-Bound Isolation (`tab_manager.py`, `context.py`)

### Intelligent Tab Strategy (`detect_tab_strategy`)
Prompts are analyzed to select a tab strategy:
- `reuse_active` (default): Reuses the current active tab for normal instructions and follow-up commands (`looks_like_followup()`).
- `new_tab`: Triggered when the user explicitly asks to open a new tab.
- `multi_tab`: Triggered for comparison workflows (e.g., comparing two sites).

### `TabOwnershipRegistry` & `TaskBrowserContext`
- Tracks active tabs (`TabInfo`), assigns each running task a dedicated `tab_id` and Playwright `Page`, and wraps execution in a per-tab `asyncio.Lock`.
- `PageObserver` and `ActionExecutor` receive the task's bound `Page` directly—never reading a shared global active-page pointer after task assignment.

---

## 3. `PageObserver` (`observer.py`)

`PageObserver.observe()` extracts a structured `PageObservation`:
- **Interactive DOM/ARIA elements** (`max_elements=160`): Buttons, links, inputs, textareas, selects, tabs, menu items, and clickable `[role]` elements, stamped with `data-deepdive-id="e1"` and `data-deepdive-obs="<observation_id>"`.
- **Open-modal scoping**: When a `dialog[open]` or `[aria-modal="true"]` is visible, observation prioritizes elements inside the modal so background elements do not confuse the model.
- **Range controls (`RangeMetadata`)**: Detects `<input type="range">` and `[role="slider"]` controls, extracting `min_value`, `max_value`, `current_value`, `step`, `orientation`, `disabled`, and `handle_count`.
- **Visual regions (`VisualRegion`)**: Detects `<canvas>`, `<svg>`, `[role="application"]`, and custom board/grid elements, reporting bounding boxes for CBVI/VPVE.
- **Set-of-Mark overlays**: Draws temporary labeled bounding boxes (`deepdive-som-overlay`) matching `e1`, `e2`, ... onto screenshots and removes them immediately after capture so the underlying page layout is unchanged.
- **Navigation resilience**: Retries `Page.evaluate()` up to `max_nav_retries=4` times if the execution context is destroyed mid-navigation.

---

## 4. `ActionExecutor` (`executor.py`)

Supported `BrowserAction` types:
- **Navigation & Tabs**: `navigate`, `new_tab`, `switch_tab`, `close_tab`, `wait`
- **DOM Interaction**: `click`, `type`, `select`, `scroll`, `press_key`, `extract`
- **Range Controls**: `set_range`, `adjust_slider` (3-tier execution: native `.fill()` + events → keyboard arrow/Home/End steps → pointer drag fallback)
- **Visual Coordinates (CBVI)**: `click_at`, `drag_between`, `move_mouse` (with guaranteed `mouse.up()` in `finally` blocks)
- **Control Flow**: `ask_user`, `request_approval`, `done`, `fail`
