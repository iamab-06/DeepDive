# DEEPDIVE AI

**An autonomous browser execution agent powered by Gemini, Playwright, and an independent deterministic permission engine.**

DEEPDIVE translates natural-language objectives into verified browser interactions. Instead of replying with step-by-step instructions, it observes live web pages (via DOM/accessibility extraction and Set-of-Mark visual grounding), plans structured actions, validates every action through a deterministic security layer, executes against managed Chromium or an authorized local Chrome/Brave/Edge session via CDP, and verifies outcomes before declaring completion.

---

## Table of Contents

1. [Vision & Motivation](#vision--motivation)
2. [Key Features](#key-features)
3. [Architecture Overview](#architecture-overview)
4. [Technology Stack](#technology-stack)
5. [How DEEPDIVE Works](#how-deepdive-works)
6. [Installation](#installation)
7. [Environment Configuration](#environment-configuration)
8. [Running the Application](#running-the-application)
9. [Connecting an Existing Browser (CDP)](#connecting-an-existing-browser-cdp)
10. [Chrome Extension Side Panel](#chrome-extension-side-panel)
11. [Example Natural-Language Tasks](#example-natural-language-tasks)
12. [Testing](#testing)
13. [Implementation Status & Limitations](#implementation-status--limitations)
14. [Documentation Index](#documentation-index)
15. [License](#license)

---

## Vision & Motivation

Most AI assistants are passive: they describe how to click through a website or write brittle, site-specific scripts that break when a layout changes. DEEPDIVE is designed as an **autonomous, security-bounded browser operator**:

- **Execution over suggestion**: Navigates, fills forms, adjusts range sliders, interacts with `<canvas>`/SVG UIs, and extracts structured results.
- **No site-specific hardcoding**: Operates dynamically from live DOM + visual observations rather than hardcoded selectors per domain.
- **Security by design**: The LLM never receives unrestricted execution privileges. Every proposed action passes through an independent Category A/B/C Permission Engine and SHA-256 payload-bound approval system.
- **Real-time transparency**: Streams every observation, action, permission decision, and verification result to the React dashboard and Manifest V3 side panel over WebSockets.

---

## Key Features

- **Autonomous Agent Loop**: `OBSERVE -> DECIDE -> CHECK PERMISSIONS -> ACT -> VERIFY -> REPEAT` with loop detection, no-progress detection, consecutive-failure limits, and bounded retries.
- **Hybrid DOM + Set-of-Mark Visual Grounding**: Extracts up to 160 visible interactive DOM/ARIA elements tagged with `data-deepdive-id`, detects range controls (`<input type="range">`, `role="slider"`, dual-handle sliders) and visual regions (`<canvas>`, `<svg>`), and captures conditional annotated screenshots.
- **Coordinate-Based Visual Interaction (CBVI)**: Supports `click_at`, `drag_between`, and `move_mouse` grounded against viewport dimensions, device pixel ratio, and screenshot `observation_id`s for canvas apps and non-DOM UIs.
- **Visual Planning & Task Verification Engine (VPVE)**: Decomposes visual/drawing tasks into ordered geometric components, plans normalized canvas strokes (`geometry.py`), executes them, and verifies results using deterministic pixel-delta checks plus Gemini visual inspection with bounded correction retries.
- **Independent Deterministic Permission Engine**: Classifies every action into Category A (auto-allowed), Category B (requires explicit SHA-256 payload-bound user approval), or Category C (blocked), paired with URL/scheme validation.
- **Objective Validation**: Extracts constraints (dates, origins, destinations, time bounds, prices) from the user's prompt into `TaskObjective` and detects constraint drift or silent date/route mismatches during execution.
- **Task-Bound Multi-Tab & CDP Isolation**: Supports both managed Chromium and explicitly authorized local browsers over CDP (`127.0.0.1`), with `TabOwnershipRegistry`, per-tab `asyncio.Lock`s, `TaskBrowserContext` page binding, and `reuse_active` / `new_tab` / `multi_tab` intent detection.
- **React 19 Control Console & MV3 Extension**: Live task submission, WebSocket execution timeline, approval/rejection modals, manual `AWAITING_USER` resume controls, and live tab inspection.

---

## Architecture Overview

```text
User (React Web UI / Chrome MV3 Side Panel)
  │  HTTP REST + WebSocket (/ws/tasks/{task_id})
  ▼
FastAPI Backend (backend/app/main.py, backend/app/api/tasks.py)
  │
  ▼
TaskManager (persistent ProactorEventLoop on Windows, TabOwnershipRegistry)
  │
  ▼
AgentLoop (backend/app/agent/loop.py)
  ├──► GeminiActionDecider / VisualTaskRunner (structured BrowserAction / VPVE)
  ├──► ObjectiveValidator (constraint tracking & drift checks)
  ├──► PermissionEngine + ApprovalStore (Category A/B/C, SHA-256 tokens)
  └──► TaskBrowserContext (isolated Playwright Page + per-tab lock)
         ├── PageObserver (DOM/ARIA + RangeMetadata + VisualRegion + SoM screenshot)
         └── ActionExecutor (DOM actions, 3-tier range control, CBVI pointer actions)
               │
               ▼
         BrowserSession (Managed Chromium or Loopback CDP Browser)
```

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Backend API** | Python 3.12+, FastAPI, Uvicorn, Pydantic v2, `pydantic-settings` |
| **Browser Automation** | Playwright (`async_api`), Chrome DevTools Protocol (CDP) |
| **AI Reasoning** | Google Gemini via `google-genai` (`gemini-3.5-flash-lite` default + fallback support) |
| **Frontend Console** | React 19, TypeScript 5.7, Vite 6, Tailwind CSS v4, Lucide React |
| **Browser Extension** | Chrome Manifest V3 (`sidePanel`, `tabs`, `activeTab`) |
| **Testing** | `pytest`, `pytest-asyncio`, `httpx` |

---

## How DEEPDIVE Works

1. **Task Creation (`POST /api/tasks`)**: `TaskManager` parses the natural-language prompt, determines tab strategy (`reuse_active`, `new_tab`, or `multi_tab`), acquires an isolated `TaskBrowserContext` with a dedicated `Page` and per-tab lock, and starts `AgentLoop` (or `VisualTaskRunner` for visual/canvas objectives).
2. **Observe**: `PageObserver` scans the target `Page` for interactive DOM/ARIA elements, range sliders, and visual regions (`<canvas>`, `<svg>`), stamping temporary `data-deepdive-id` attributes and optionally capturing a Set-of-Mark annotated screenshot.
3. **Decide**: `GeminiActionDecider` sends the compact observation, task history, and objective constraints to Gemini, receiving a strictly validated `BrowserAction` Pydantic model.
4. **Check Permissions**: `PermissionEngine` deterministically evaluates the action and URL independently of Gemini. Category A actions run immediately; Category B actions pause the task (`AWAITING_APPROVAL`) with a SHA-256 payload-bound token; Category C actions are blocked.
5. **Act & Verify**: `ActionExecutor` validates the `observation_id` (preventing stale-element or cross-tab execution), performs the DOM or coordinate action, waits safely across navigations/SPA transitions, and verifies state changes (URL, form values, DOM diffs, or VPVE visual verification).

---

## Installation

### Prerequisites

- Python 3.12+
- Node.js 20+ and `npm`
- Google Gemini API key (`GEMINI_API_KEY`)
- Chromium (installed via Playwright) or Chrome/Brave/Edge for CDP mode

### Backend Setup

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

### Frontend Setup

```powershell
cd frontend
npm install
```

---

## Environment Configuration

Copy `.env.example` to `backend/.env` and configure your credentials:

```powershell
copy .env.example backend\.env
```

Key environment variables (loaded by `backend/app/config.py`):

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | `""` | Google Gemini API key (backend-only, never committed) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Primary Gemini model |
| `GEMINI_FALLBACK_MODEL` | `gemini-3.5-flash-lite` | Fallback model on 429/503/504 |
| `GEMINI_TIMEOUT_SECONDS` | `20.0` | Timeout per Gemini API call |
| `BROWSER_MODE` | `managed` | `managed` (Playwright Chromium) or `cdp` (authorized local browser) |
| `CDP_URL` | `""` | Loopback CDP endpoint, e.g. `http://127.0.0.1:9222` |
| `BROWSER_PROFILE_DIR` | `""` | Optional persistent Playwright profile directory |
| `ALLOWED_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | CORS allowlist |

> **Security note:** Never commit `backend/.env` or `browser_profile/`. Both are excluded in `.gitignore`.

---

## Running the Application

### 1. Start the Backend

```powershell
cd backend
.\.venv\Scripts\uvicorn.exe app.main:app --reload --host 127.0.0.1 --port 8000
```

> On Windows, `TaskManager` runs browser tasks on a dedicated background thread with `WindowsProactorEventLoopPolicy` so Playwright subprocesses work even under `uvicorn --reload`.

### 2. Start the Frontend

```powershell
cd frontend
npm run dev
```

Open `http://localhost:5173` in your browser.

---

## Connecting an Existing Browser (CDP)

To let DEEPDIVE operate inside an explicitly authorized Chrome/Brave/Edge window using a dedicated debugging profile (never your default profile):

1. Launch the authorized browser using the helper script:
   ```powershell
   cd backend
   .\start_authorized_browser.ps1
   ```
   This starts the browser on `127.0.0.1:9222` with a separate `browser_profile` directory.
2. Set `BROWSER_MODE=cdp` and `CDP_URL=http://127.0.0.1:9222` in `backend/.env`.
3. Restart the backend. DEEPDIVE validates that `CDP_URL` points exclusively to a loopback address (`localhost`, `127.0.0.1`, `::1`). Closing DEEPDIVE leaves your browser running.

---

## Chrome Extension Side Panel

An unpacked Chrome Manifest V3 extension is located in `extension/`:

1. Open `chrome://extensions` (or `brave://extensions`) and enable **Developer mode**.
2. Click **Load unpacked** and select `DeepDive/extension`.
3. Open the **DEEPDIVE AI** side panel to submit tasks, view the WebSocket execution timeline, approve/reject Category B actions, and resume `AWAITING_USER` pauses directly alongside any webpage.

---

## Example Natural-Language Tasks

- **Flight & Filter Research**: `"Search for the cheapest flight from Bangalore to Jammu on 7 Jan 2027 departing after 4 PM"`
- **Multi-Tab Price Comparison**: `"Compare laptop prices on Amazon and Flipkart"`
- **Authenticated Drafting (with Human Approval Gate)**: `"Open Gmail in my current tab and draft a collaboration inquiry email without sending"`
- **Coordinate-Based Canvas / Board Interaction**: `"Play 1. e4 on Lichess"` or `"Draw a simple house with a rectangular body, triangular roof, door, two windows, and a sun on Kleki"`

---

## Testing

Run the automated backend regression suite (62 tests across 13 test files using mocked Gemini + local HTML fixtures):

```powershell
cd backend
.\.venv\Scripts\pytest.exe -v
```

Run the frontend TypeScript check and production build:

```powershell
cd frontend
npm run build
```

Optional live evaluation scripts (require `GEMINI_API_KEY` and an active CDP browser on port `9222`):
- `backend/run_live_demo.py`
- `backend/run_cbvi_live_eval.py`
- `backend/run_vpve_kleki_eval.py`

---

## Implementation Status & Limitations

- **Implemented**: FastAPI REST + WebSocket API, Gemini structured action/visual planning, `AgentLoop`, `PageObserver` (DOM + Range + Visual + SoM), `ActionExecutor` (DOM + 3-tier slider + CBVI mouse), `PermissionEngine` + SHA-256 `ApprovalStore`, `ObjectiveValidator`, `TabOwnershipRegistry` + `TaskBrowserContext`, Managed + Loopback CDP `BrowserSession`, React 19 UI, MV3 Extension.
- **In-memory persistence**: Tasks, approvals, and history currently live in memory inside `TaskManager`. PostgreSQL persistence is designed in [`docs/DATABASE_DESIGN.md`](docs/DATABASE_DESIGN.md) and scheduled on the roadmap.
- **Known external constraints**: Bot-detection/CAPTCHAs on public sites (e.g., Google Search `/sorry` or Google Flights `No results returned`), strict `429`/`503`/`504` rate limits on Gemini free tiers, and subtle geometric/pixel-delta precision limits on complex multi-object canvas drawings. See [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) for details.

---

## Documentation Index

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — System architecture & component diagrams
- [`docs/SYSTEM_DESIGN.md`](docs/SYSTEM_DESIGN.md) — End-to-end design principles & data flows
- [`docs/AGENT_LOOP.md`](docs/AGENT_LOOP.md) — Autonomous execution loop, retries, and verification
- [`docs/BROWSER_ENGINE.md`](docs/BROWSER_ENGINE.md) — `BrowserSession`, `PageObserver`, `ActionExecutor`, CDP, and tabs
- [`docs/PERMISSION_ENGINE.md`](docs/PERMISSION_ENGINE.md) — Category A/B/C rules, URL validation, SHA-256 approval tokens
- [`docs/VISUAL_INTERACTION.md`](docs/VISUAL_INTERACTION.md) — Coordinate-Based Visual Interaction (CBVI) & Set-of-Mark
- [`docs/VISUAL_PLANNING.md`](docs/VISUAL_PLANNING.md) — Visual Planning & Task Verification Engine (VPVE)
- [`docs/TASK_MANAGEMENT.md`](docs/TASK_MANAGEMENT.md) — `TaskManager`, concurrency, Windows event loop, and WebSockets
- [`docs/API_REFERENCE.md`](docs/API_REFERENCE.md) — REST & WebSocket API specification
- [`docs/DATABASE_DESIGN.md`](docs/DATABASE_DESIGN.md) — Planned PostgreSQL schema & persistence design
- [`docs/SECURITY.md`](docs/SECURITY.md) — Threat model, security invariants, and secret hygiene
- [`docs/TESTING.md`](docs/TESTING.md) — Automated test suite & live evaluation results
- [`docs/DEVELOPMENT_LOG.md`](docs/DEVELOPMENT_LOG.md) — Batch-by-batch engineering changelog
- [`docs/ROADMAP.md`](docs/ROADMAP.md) — Future milestones & PostgreSQL integration
- [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) — Known technical & external limitations

---

## License

This project is licensed under the MIT License — see [`LICENSE`](LICENSE) for details.
