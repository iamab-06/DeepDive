# DEEPDIVE AI

**An autonomous browser execution agent and personal AI work assistant powered by Gemini, Playwright, an MV3 browser extension bridge, PostgreSQL 18, and an independent deterministic permission engine.**

---

## Current Status

| Milestone | Status |
|---|---|
| **Phase 1 — Core Agent Foundation** (Browser Driver, Permissions, AgentLoop, CBVI, VPVE, M1 Concurrency, M4/M4.1 Extension Bridge, M7/M7.1/M7.1.2 Chess Grounding & Inspector) | **COMPLETE AND DOCUMENTED** |
| **M2 — Persistent Backend & Event Infrastructure** (PostgreSQL 18, SQLAlchemy 2.0 Async, Alembic, Startup Recovery, Hashed Approvals, Append-Only Audit Logs, `/ws/events`) | **COMPLETE AND DOCUMENTED** |
| **Phase 2 — Multi-Provider LLM Integration** (`LLM_PROVIDER=gemini\|groq`, experimental `GroqQwenActionDecider`, strict JSON Schema, `GROQ_MAX_COMPLETION_TOKENS`, backend-authoritative `/health` status) | **COMPLETE (Qwen experimental)** |
| **M3 — Unified Dashboard & Follow-Up UX** | **NOT STARTED** |

**Verified Test Results:** Backend **114 passed, 1 skipped** (opt-in live Groq vision test passed separately) · Extension tests **PASS** · Frontend production build **PASS**.

---

## Key Capabilities

- **Autonomous Agent Loop**: `OBSERVE → DECIDE → CHECK PERMISSIONS → ACT → VERIFY → REPEAT` with semantic loop detection, objective constraint validation, and follow-up `instruction_queue`.
- **Hybrid Browser Execution (`BrowserAdapter`)**:
  - **Existing Browser (`BROWSER_MODE=extension`)**: Controls your open Brave/Chrome/Edge tabs and login sessions through an authenticated loopback WebSocket bridge (`chrome.tabs`, `chrome.scripting`, and scoped `chrome.debugger` leases).
  - **Managed / CDP Chromium (`BROWSER_MODE=managed` or `cdp`)**: Preserved Playwright adapter for automated tests, canvas/CBVI, and slider controls.
- **Multi-Task Concurrency (M1)**: Up to 3 concurrent tasks with FIFO queueing (`QUEUED`), per-tab ownership locks, thread-safe cross-loop cancellation, shared Gemini client + semaphore, and bounded task retention.
- **Multi-Task MV3 Side Panel**: Submit multiple objectives concurrently, monitor independent status/URL/tab/activity cards, approve/reject sensitive actions, and cancel tasks independently.
- **Independent Deterministic Permission Engine**: Category A/B/C policy outside the LLM, URL/IP validation, `allow_password_entry=False` by default, and single-use expiring SHA-256 payload-bound approval tokens.
- **Durable PostgreSQL 18 Persistence (M2)**: Async SQLAlchemy 2.0 + Alembic (`0001_initial_m2`) persisting `tasks`, `task_events`, `approvals` (hashed tokens only), and append-only `permission_audit_logs`, with safe startup recovery (`running`/`queued` → `interrupted`, never auto-replaying uncertain browser actions).
- **Global Event Infrastructure (M2)**: `/ws/events` and `GET /api/events?after_seq=N` with monotonic sequence numbers, multi-client broadcasting, and durable database replay.
- **Multi-Provider LLM Support (Phase 2)**:
  - **Primary / default (`LLM_PROVIDER=gemini`)**: `GeminiActionDecider` (client reuse, fallback, concurrency semaphore).
  - **Experimental (`LLM_PROVIDER=groq`)**: `GroqQwenActionDecider` (`qwen/qwen3.8-27b`) with strict 30-field JSON Schema, `image_url` multimodal support (≥32×32 px), `GROQ_MAX_COMPLETION_TOKENS=512`, non-retried TPM `Request too large` detection, and secret redaction. **No automatic cross-provider fallback.**
  - **Authoritative Status**: `/health` reports `active_provider`, `active_model`, and `provider_configured` (never keys), rendered directly by the MV3 side panel.
- **Visual Grounding & Chess Foundations (CBVI / VPVE / M7)**: Set-of-Mark annotations, `scale: 1` HiDPI screenshots with SHA-256 hashing, `ChessState` legal-move engine, `ChessGameRunner`, `POST /api/chess/extract`, and the React **Chess Board Inspector**.

---

## Quick Setup (Local Windows)

### 1. Backend

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
copy .env.example .env
```

Set in `backend/.env` (never commit):
- `LLM_PROVIDER=gemini` (default) or `groq` (experimental)
- `GEMINI_API_KEY=<your-key>`
- `GROQ_API_KEY=<your-key>` (only when `LLM_PROVIDER=groq`)
- `GROQ_MAX_COMPLETION_TOKENS=512` (range `128`–`8192`)
- `BROWSER_MODE=extension` (or `managed` / `cdp`)
- `DATABASE_URL=postgresql+asyncpg://<user>:<password>@127.0.0.1:5432/deepdive`

Apply migrations & run:
```powershell
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --reload
```

### 2. Frontend (React 19 + Chess Inspector)

```powershell
cd frontend
npm install
npm run dev
```

### 3. Browser Extension (Brave / Chrome / Edge)

1. Open `brave://extensions` (or `chrome://extensions`), enable **Developer mode**.
2. Click **Load unpacked** and select `C:\DeepDive\extension`.
3. Open the **DEEPDIVE AI** side panel — confirm **`Bridge online (brave)`**.

---

## Testing

```powershell
# Complete backend suite (unit + Playwright + live PostgreSQL 18 integration)
cd backend
.\.venv\Scripts\pytest.exe -q

# Extension multi-task unit & integration tests
node C:\DeepDive\extension\tests\sidepanel.test.js

# Frontend TypeScript check & production build
npm --prefix C:\DeepDive\frontend run build
```

---

## Remaining Known Limitations

- The MV3 sidepanel still subscribes to per-task `/ws/tasks/{task_id}` WebSockets plus a 5s poll; migrating the UI to `/ws/events` is planned for M3.
- Live full-game chess against Stockfish Level 1 has not yet been executed to checkmate in Brave (diagnostic extraction via **Chess Board Inspector** is implemented).
- Extension adapter intentionally returns explicit errors for `adjust_slider` and `set_range` (supported on Playwright adapter).
- Two pre-existing Windows `ProactorBasePipeTransport` / `BaseSubprocessTransport` teardown warnings appear during pytest shutdown.

---

## Documentation Index

- **[Phase 1 Learning Notes](docs/PHASE_1_LEARNING_NOTES.md)** — Complete architecture, execution loop, permissions, visual grounding, concurrency, and extension bridge (with Mermaid diagrams)
- **[M2 Learning Notes](docs/M2_LEARNING_NOTES.md)** — PostgreSQL, SQLAlchemy async, Alembic, ER diagram, transactions, global events, and startup recovery
- **[LLM Providers](docs/LLM_PROVIDERS.md)** — Gemini default, experimental Groq/Qwen integration, strict JSON Schema, token budgets, vision status, and benchmarks
- [`docs/DATABASE_DESIGN.md`](docs/DATABASE_DESIGN.md) — Implemented PostgreSQL schema, migrations, and recovery reference
- [`docs/TASK_MANAGEMENT.md`](docs/TASK_MANAGEMENT.md) — `TaskManager`, concurrency, and WebSockets
- [`docs/PERMISSION_ENGINE.md`](docs/PERMISSION_ENGINE.md) — Category A/B/C rules & approval tokens
- [`docs/BROWSER_ENGINE.md`](docs/BROWSER_ENGINE.md) — Playwright/CDP driver & tab management
- [`docs/VISUAL_INTERACTION.md`](docs/VISUAL_INTERACTION.md) & [`docs/VISUAL_PLANNING.md`](docs/VISUAL_PLANNING.md) — CBVI & VPVE
- [`docs/DEVELOPMENT_LOG.md`](docs/DEVELOPMENT_LOG.md) — Chronological engineering log
- [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md) & [`docs/SECURITY.md`](docs/SECURITY.md)

---

## License

MIT License — see [`LICENSE`](LICENSE).
