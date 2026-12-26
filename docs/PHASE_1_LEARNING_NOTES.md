# DEEPDIVE — Phase 1 Engineering & Learning Notes

This guide explains **how and why** DEEPDIVE Phase 1 works under the hood, covering the core browser automation foundation, permission engine, visual grounding, M1 concurrency hardening, and M4 hybrid browser extension bridge.

---

## 1. Overall Architecture

DEEPDIVE is an autonomous, permission-bounded browser agent. Instead of letting an LLM execute arbitrary scripts, it enforces a strict separation between **reasoning** (`GeminiActionDecider`), **safety** (`PermissionEngine`), **orchestration** (`TaskManager`), and **browser execution** (`BrowserAdapter`).

```mermaid
flowchart TD
    subgraph UI["Client Layer"]
        REACT["React 19 Dashboard\n(Chess Inspector + Phase 1 UI)"]
        PANEL["MV3 Extension Side Panel\n(Multi-Task Dashboard)"]
    end

    subgraph API["FastAPI Backend (backend/app/main.py)"]
        REST["REST API\n/api/tasks, /api/browser/tabs,\n/api/chess/extract, /api/events"]
        WS["WebSockets\n/ws/tasks/{id}, /ws/events,\n/ws/extension"]
    end

    subgraph CORE["Execution & Safety Core"]
        TM["TaskManager\n(Concurrency, Queue, Retention)"]
        LOOP["AgentLoop\n(OBSERVE→DECIDE→CHECK→ACT→VERIFY)"]
        DEC["GeminiActionDecider\n(Client Reuse + Semaphore)"]
        VAL["ObjectiveValidator\n(Constraint Tracking)"]
        PERM["PermissionEngine + ApprovalStore\n(Category A/B/C, SHA-256 Tokens)"]
        VPVE["CBVI / VPVE + Chess Modules\n(chess_board.py, chess_runner.py)"]
    end

    subgraph BROWSER["Browser Abstraction"]
        ADAPTER["BrowserAdapter Protocol"]
        EXTAD["ExtensionBrowserAdapter"]
        PWAD["PlaywrightBrowserAdapter"]
        EXTBR["MV3 Extension Bridge\n(Brave / Chrome / Edge)"]
        PW["Playwright Chromium / CDP"]
    end

    DB[("PostgreSQL 18\n(SQLAlchemy Async + Alembic)")]

    REACT --> REST
    REACT --> WS
    PANEL --> REST
    PANEL --> WS
    REST --> TM
    WS --> TM
    TM --> LOOP
    TM --> DB
    LOOP --> DEC
    LOOP --> VAL
    LOOP --> PERM
    LOOP --> VPVE
    LOOP --> ADAPTER
    ADAPTER --> EXTAD
    ADAPTER --> PWAD
    EXTAD --> EXTBR
    PWAD --> PW
```

**Explanation:** Clients interact exclusively through FastAPI REST and WebSocket endpoints. `TaskManager` owns task scheduling, concurrency caps, and persistence (`DatabaseManager`/`TaskRepository`). `AgentLoop` depends only on the `BrowserAdapter` protocol, allowing the same execution and security logic to run in either your existing Brave browser or managed/CDP Playwright Chromium.

---

## 2. Browser Automation & Adapter Architecture

Two execution modes share one `BrowserAdapter` interface (`backend/app/browser/adapter.py`):

- **`PlaywrightBrowserAdapter`** (`BROWSER_MODE=managed` or `cdp`): wraps `BrowserSession`, `PageObserver`, and `ActionExecutor`. Ideal for headless automated tests, full CBVI/VPVE canvas workflows, and slider controls.
- **`ExtensionBrowserAdapter`** (`BROWSER_MODE=extension`): sends authenticated loopback RPC commands over WebSocket to `extension/background.js`, which operates directly inside your existing Brave/Chrome/Edge tabs and login sessions without launching a separate Chromium window or opening a TCP debugging port.

```mermaid
flowchart LR
    LOOP["AgentLoop"] --> IFACE["BrowserAdapter Protocol\nget_tabs, create_tab, navigate,\nobserve, click, type, scroll,\npress_key, switch_tab, close_tab"]

    IFACE --> PW["PlaywrightBrowserAdapter"]
    IFACE --> EXT["ExtensionBrowserAdapter"]

    PW --> PWS["BrowserSession\n(Managed Chromium or Loopback CDP)"]
    PWS --> PWO["PageObserver + ActionExecutor"]

    EXT --> BR["ExtensionBridge\n(WS /ws/extension + Token Auth)"]
    BR --> SW["MV3 background.js\n(chrome.tabs + scripting + debugger)"]
    SW --> CS["content_observer.js\n(Read-Only DOM + Scoped Actions)"]
```

**Explanation:** Injecting `BrowserAdapter` into `AgentLoop` eliminates hard couplings to Playwright objects. Unsupported extension operations (such as `adjust_slider` and `set_range`) return explicit typed error results instead of silently succeeding or silently launching Chromium.

---

## 3. Agent Execution Loop

Every autonomous task runs the deterministic cycle: **OBSERVE → DECIDE → CHECK PERMISSIONS → ACT → VERIFY → REPEAT**.

```mermaid
sequenceDiagram
    participant TM as TaskManager
    participant AL as AgentLoop
    participant BA as BrowserAdapter
    participant LLM as GeminiActionDecider
    participant PE as PermissionEngine

    TM->>AL: run(TaskState, cancel_event, instruction_queue)
    loop While steps < max_steps
        AL->>AL: Drain instruction_queue & check cancel_event
        AL->>BA: observe(tab_id, include_screenshot)
        BA-->>AL: PageObservation (elements, visual_regions, hash)
        AL->>LLM: decide(state, observation, feedback)
        LLM-->>AL: Structured BrowserAction
        AL->>PE: evaluate(action, observation, task_id, token_id)
        alt Category C (BLOCK)
            PE-->>AL: BLOCK (record step & feedback)
        else Category B (REQUIRE_APPROVAL)
            PE-->>AL: REQUIRE_APPROVAL (issue SHA-256 token)
            AL-->>TM: Pause as AWAITING_APPROVAL
        else Category A (ALLOW) or verified token
            AL->>BA: execute_action(tab_id, action)
            BA-->>AL: ActionExecutionResult (incl. new_tab_id)
            AL->>AL: Rebind assigned_tab_id if new_tab opened
            AL->>BA: observe(tab_id) [post-action verify]
            BA-->>AL: obs_after
            AL->>AL: _verify_transition(action, obs_before, obs_after)
        end
    end
```

**Explanation:** Keeping `ObjectiveValidator` and `PermissionEngine` outside the LLM guarantees that prompt injection inside a webpage cannot override user constraints or bypass approvals. If `new_tab` creates a tab in extension mode, `AgentLoop` rebinds `state.assigned_tab_id` *before* post-action observation to prevent duplicate tabs. On browser/extension disconnection during observation, action, or verification, `AgentLoop` marks the task `INTERRUPTED` without blindly retrying uncertain actions.

---

## 4. Permission Engine

Permissions are evaluated deterministically in `backend/app/permissions/engine.py`. The LLM's `reason` string is never trusted.

```mermaid
flowchart TD
    START["Proposed BrowserAction"] --> URL{"Navigate / NewTab?"}
    URL -->|Yes| VALURL["validate_url()\nhttp/https only, no creds,\nno private/metadata IPs"]
    VALURL -->|Invalid| BLOCK["Category C: BLOCK"]
    VALURL -->|Valid| ALLOW["Category A: ALLOW"]

    URL -->|No| ELEM{"Password field?"}
    ELEM -->|Yes & allow_password_entry=False| BLOCK
    ELEM -->|Yes & opt-in policy=True| ALLOW

    ELEM -->|No| SENS{"Submit / sensitive keyword\nor RequestApproval?"}
    SENS -->|Yes| TOK{"Valid unexpired unused\nSHA-256 approval token?"}
    TOK -->|No| PAUSE["Category B: REQUIRE_APPROVAL\n(Pause + issue token)"]
    TOK -->|Yes| ALLOW_B["Category B: ALLOW (consume token)"]

    SENS -->|No| COORD{"Coordinate action?"}
    COORD -->|Out of viewport / stale obs_id| BLOCK
    COORD -->|Hits sensitive control| TOK
    COORD -->|Safe| ALLOW
```

**Explanation:** Default `allow_password_entry` was hardened to `False` in M2. Approval tokens are single-use, expiring, task-bound, and SHA-256 payload-bound (`hmac.compare_digest`), so changing a target element or URL after approval immediately invalidates the token.

---

## 5. Visual Grounding & Chess Foundations

```mermaid
flowchart LR
    PAGE["Live Webpage"] --> DOM["DOM Extraction\n(data-deepdive-id + obs_id)"]
    PAGE --> VR["Visual Regions\n(cg-board, canvas, svg)"]
    PAGE --> SHOT["Screenshot (scale: 1)\nSHA-256[:16] hash"]

    DOM --> OBS["PageObservation"]
    VR --> OBS
    SHOT --> OBS

    OBS --> VAL["Stale ID & Viewport Validation\n(CSS px == DPR-normalized coords)"]
    OBS --> VER["_verify_transition()\nIgnores background text ticks\nwhen screenshot_hash exists"]
    OBS --> CHESS["LichessBoardSnapshot\n→ ChessState (FEN, legal moves,\ncheckmate/stalemate)"]
```

**Explanation:** Capturing screenshots at `clip.scale: 1` avoids HiDPI coordinate drift on Windows displays. Computing a deterministic 16-char SHA-256 `screenshot_hash` (in both Playwright `observer.py` and `ExtensionBrowserAdapter.observe()`) allows `_verify_transition()` to reject false-positive background text updates during `click_at`/`drag_between`. For Lichess, `content_observer.js` extracts `<cg-board>` orientation and piece coordinates, validated by `ChessState` and exposed read-only via `POST /api/chess/extract` and the React **Chess Board Inspector**.

---

## 6. Concurrency Architecture (M1)

```mermaid
flowchart TD
    REQ["Multiple POST /api/tasks"] --> TM["TaskManager\n(max_concurrent_tasks = 3)"]
    TM -->|Slot available| RUN["Active Runner Set"]
    TM -->|At capacity| Q["FIFO Queue\n(status = QUEUED)"]

    RUN --> T1["Task 1 → Tab A + asyncio.Lock\n+ instruction_queue"]
    RUN --> T2["Task 2 → Tab B + asyncio.Lock\n+ instruction_queue"]
    RUN --> T3["Task 3 → Tab C + asyncio.Lock\n+ instruction_queue"]

    T1 --> SEM["Shared Per-Loop LLM Semaphore\n(max_concurrent_llm_calls = 3)"]
    T2 --> SEM
    T3 --> SEM

    CANCEL["cancel_task(id)"] -->|call_soon_threadsafe| T1
    FINAL["_finalize_task()"] --> REL["Release Task Tabs\nFlush Audit Logs\nDrain Queue\nEvict > max_retained_tasks"]
```

**Explanation:** Python `asyncio` handles I/O-bound concurrency across browser tabs and Gemini calls without Celery or Redis. M1 fixed approval-resume tab-lock leaks, cross-thread `cancel_event.set()` on Windows `--reload` (`SelectorEventLoop` vs. `ProactorEventLoop`), `BrowserSession.start()` races, popup tab ownership drift, and global `_active_page` mutation in `SwitchTabAction`/`NewTabAction`.

---

## 7. Browser Extension Bridge (M4 / M4.1)

```mermaid
sequenceDiagram
    participant SW as background.js (MV3)
    participant API as FastAPI /api/extension & /ws/extension
    participant BR as ExtensionBridge
    participant AD as ExtensionBrowserAdapter
    participant TAB as Existing Brave Tab

    SW->>API: POST /api/extension/pair (chrome-extension:// origin)
    API-->>SW: pairing_token (loopback only)
    SW->>API: WS /ws/extension?token=...
    API->>BR: verify_token (hmac.compare_digest) + attach()
    SW->>BR: {type: "hello", browser: "brave"}
    BR-->>SW: {type: "hello_ack", ok: true}

    AD->>BR: send_command("observe" / "click" / "extract_chess_board")
    BR->>SW: {type: "command", request_id, method, params}
    SW->>TAB: chrome.scripting / chrome.tabs (no debugger needed)
    TAB-->>SW: DOM / action result
    SW-->>BR: {type: "response", request_id, ok: true, result}
    BR-->>AD: Resolve Future
```

**Explanation:** Ordinary DOM actions (`get_tabs`, `create_tab`, `navigate`, `observe`, `click`, `type`, `scroll`, `extract_chess_board`) run via `chrome.tabs` and `chrome.scripting` without attaching `chrome.debugger`. Only genuine CDP operations (`Page.captureScreenshot`, `click_at`, `move_mouse`, `drag_between`, `press_key`) acquire a ref-counted `withDebugger(tabId, fn)` lease and detach immediately in `finally`. The extension never reads cookies, `localStorage`, `sessionStorage`, or password input values.
