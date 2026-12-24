# System Architecture

DEEPDIVE is built around a strict separation between **AI reasoning**, **deterministic security enforcement**, **task-isolated browser observation/execution**, and **real-time UI streaming**.

## High-Level Component Architecture

```mermaid
flowchart TB
    subgraph Clients["Client Interfaces"]
        UI["React 19 Web Console (frontend/)"]
        EXT["Chrome MV3 Side Panel (extension/)"]
    end

    subgraph API["FastAPI Layer (backend/app/)"]
        MAIN["main.py (/health, /api/echo, /api/ai/analyze)"]
        TASKS_API["api/tasks.py (/api/tasks, /api/browser/tabs, /ws/tasks/{id})"]
    end

    subgraph Orchestration["Agent & Task Orchestration"]
        TM["TaskManager (agent/manager.py)"]
        LOOP["AgentLoop (agent/loop.py)"]
        VPR["VisualTaskRunner (agent/visual/runner.py)"]
        OBJ["ObjectiveValidator (agent/objective.py)"]
        DEC["GeminiActionDecider (agent/provider.py)"]
    end

    subgraph Security["Independent Security Layer"]
        PE["PermissionEngine (permissions/engine.py)"]
        URLV["URL Validator (permissions/url_validator.py)"]
        APP["ApprovalStore (permissions/approvals.py)"]
    end

    subgraph Browser["Task-Bound Browser Engine"]
        CTX["TaskBrowserContext (browser/context.py)"]
        TAB["TabOwnershipRegistry (browser/tab_manager.py)"]
        OBS["PageObserver (browser/observer.py)"]
        EXE["ActionExecutor (browser/executor.py)"]
        SESS["BrowserSession (browser/session.py)"]
    end

    UI <-->|REST + WebSocket| TASKS_API
    EXT <-->|REST + WebSocket| TASKS_API
    TASKS_API --> TM
    TM --> TAB
    TM --> CTX
    TM --> LOOP
    TM --> VPR
    LOOP --> DEC
    LOOP --> OBJ
    LOOP --> PE
    VPR --> PE
    PE --> URLV
    PE --> APP
    LOOP --> CTX
    VPR --> CTX
    CTX --> OBS
    CTX --> EXE
    OBS --> SESS
    EXE --> SESS
```

---

## Core Architectural Boundaries

### 1. Reasoning vs. Execution Separation
- `GeminiActionDecider` (`backend/app/agent/provider.py`) and `GeminiVisualPlanner` (`backend/app/agent/visual/planner.py`) only produce structured Pydantic schemas (`BrowserAction`, `VisualTaskPlan`, `VisualVerificationResult`).
- The LLM has **no access** to `eval()`, arbitrary Python execution, Playwright `Page` objects, or filesystem/network APIs.

### 2. Independent Permission Boundary
- Every proposed `BrowserAction` passes through `PermissionEngine.evaluate()` (`backend/app/permissions/engine.py`) before `ActionExecutor.execute()` is ever called.
- Category B actions generate a single-use SHA-256 token bound to the exact serialized action payload (`ApprovalStore` in `backend/app/permissions/approvals.py`). Modifying a URL, coordinate, or text value invalidates the token.

### 3. Task-Bound Browser Isolation
- `TaskManager` (`backend/app/agent/manager.py`) acquires a `TabReservation` from `TabOwnershipRegistry` (`backend/app/browser/tab_manager.py`) and constructs a `TaskBrowserContext` (`backend/app/browser/context.py`).
- `TaskBrowserContext` binds a task exclusively to its assigned Playwright `Page`, `tab_id`, `PageObserver`, `ActionExecutor`, and per-tab `asyncio.Lock`.
- Tasks never read a global active-page pointer after binding, preventing cross-tab races when concurrent tasks run or when a user clicks a different browser tab manually.

### 4. Windows Event Loop Architecture
- On Windows, `uvicorn --reload` starts with `SelectorEventLoop`, which raises `NotImplementedError` for `asyncio.create_subprocess_exec` (required by Playwright).
- `TaskManager` creates a dedicated daemon thread running `WindowsProactorEventLoopPolicy` (`backend/app/agent/manager.py`) so all Playwright operations execute reliably even under `--reload`, while WebSocket events are bridged safely back to client subscribers.

---

## Repository Directory Layout

```text
DeepDive/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app factory, CORS, exception handlers
│   │   ├── config.py            # Pydantic Settings (.env loader)
│   │   ├── api/tasks.py         # Task REST + WebSocket + browser tab endpoints
│   │   ├── schemas/common.py    # Shared API schemas (Health, Echo, AI Analyze)
│   │   ├── agent/               # AgentLoop, TaskManager, ObjectiveValidator, Gemini provider
│   │   │   └── visual/          # VPVE: models, geometry, planner, verifier, runner
│   │   ├── browser/             # BrowserSession, PageObserver, ActionExecutor, TabManager, Context
│   │   └── permissions/         # PermissionEngine, URL validator, ApprovalStore
│   ├── tests/                   # 13 pytest files (62 automated tests)
│   ├── run_live_demo.py         # Live Google Flights evaluation harness
│   ├── run_cbvi_live_eval.py    # Live Kleki & Lichess CBVI evaluation harness
│   ├── run_vpve_kleki_eval.py   # Live Kleki VPVE 4-test suite harness
│   └── start_authorized_browser.ps1  # Loopback CDP browser launcher
├── frontend/                    # React 19 + TypeScript + Vite + Tailwind v4 UI
├── extension/                   # Chrome Manifest V3 side panel extension
└── docs/                        # Technical documentation suite
```
