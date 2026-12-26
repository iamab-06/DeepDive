# DEEPDIVE — Phase 3A: Adaptive Execution & Recovery Engine

Phase 3A upgrades DeepDive's core `AgentLoop` into a closed-loop execution architecture that understands **what changed**, **why an action failed**, and **which external side effects were already dispatched** — without adding website-specific forks, disabling loop detection, or weakening `PermissionEngine`.

## Architecture Overview

```mermaid
flowchart LR
    OBS["OBSERVE<br/>(PageObservation)"] --> DEC["DECIDE<br/>(Rich History + ObservationDelta + SideEffectLedger)"]
    DEC --> PERM["CHECK PERMISSIONS<br/>(PermissionEngine + ApprovalManager)"]
    PERM --> LEDGER["RECORD DISPATCH<br/>(executed_side_effects)"]
    LEDGER --> ACT["ACT<br/>(BrowserAdapter)"]
    ACT --> VER["VERIFY<br/>(ObservationDelta + _verify_transition)"]
    VER --> DIAG["DIAGNOSE<br/>(FailureKind + RecoveryDiagnosis)"]
    DIAG --> OBS
```

## Components Added / Upgraded

### 1. `ObservationDelta` (`backend/app/agent/delta.py`)
Compares `obs_before` and `obs_after` using semantic element keys (`tag|role|label`) rather than ephemeral `data-deepdive-id` values:
- Detects `url_changed`, `dialog_appeared` / `dialog_disappeared`, `visual_changed` (`screenshot_hash`), `fields_changed` (exact `before -> after`), `fields_added`, `fields_removed`, and `element_count_delta`.
- Filters cosmetic noise (ignores unrelated timestamp text updates and element-count jitter `< 3`).
- Safely handles missing observations (`None`).
- Stored as `StepRecord.delta_summary` (optional, default `""`, backward compatible).

### 2. Rich Action History (`backend/app/agent/provider.py`)
- `_build_prompt_context()` now passes the last **8 steps** with formatted action signatures (`_format_action_summary()`), explicit verification status (`OK/VERIFIED`, `OK/UNVERIFIED`, `BLOCKED`, `AWAIT_APPROVAL`, `ERR`), `delta_summary`, and `executed_side_effects`.
- Password values remain redacted (`***`).

### 3. `FailureKind` & `RecoveryDiagnosis` (`backend/app/agent/recovery.py`)
Typed failure classification replacing scattered string checks:
- `STALE_ELEMENT`: forces fresh screenshot + forbids reusing old `element_id`.
- `OBSERVATION_STALE`: refreshes observation before re-targeting.
- `WRONG_TARGET`: flags non-editable / hidden / disabled / obscured elements.
- `NO_TRANSITION`: stall warning at repeat 2 guiding `click_at`, trusted `press_key('Enter')`, or fresh screenshot (3-repeat loop cap preserved).
- `DRAFT_INCOMPLETE`: blocks premature approval/send when observed DOM fields are empty or mismatched.
- `UNVERIFIED_SIDE_EFFECT`: forbids blind re-dispatch; instructs observation for confirmation.
- `DISCONNECTED`: preserves `INTERRUPTED` status without retrying.
- `ACTION_REJECTED`: policy refusal from `PermissionEngine`.
- `UNKNOWN`: bounded retry with fresh observation.

### 4. Durable Side-Effect Ledger (`backend/app/agent/state.py`)
- Added `SideEffectStatus` (`PREPARED`, `DISPATCHED`, `CONFIRMED`, `UNCERTAIN`, `FAILED`) and `SideEffectRecord` (`step_number`, `action_name`, `target_label`, `page_url`, `payload_hash`, `status`, `confirmation_evidence`, `timestamp`).
- Added `TaskState.executed_side_effects: list[SideEffectRecord] = []` (backward compatible with legacy task records; no Alembic migration required).
- Category B executable actions are recorded as `DISPATCHED` **before** browser execution, then transitioned to `CONFIRMED`, `UNCERTAIN`, or `FAILED`.

### 5. Supporting Browser & Safety Fixes
- **Extension CDP reliability:** Complete CDP `Input.dispatchKeyEvent` mapping (`rawKeyDown -> char -> keyUp` for `Enter`/`Space`), trusted CDP pointer escalation for dynamic roles (`gridcell`, `option`, `listitem`, `row`), `type(..., press_enter=True)` routed through CDP `Enter`, and `content_observer.js` pre-click checks + `contenteditable` `value`/`role="textbox"` + `[DIALOG]` excerpt priority + `VisualRegion.tag` contract fix.
- **Tab reuse & blank-tab safety:** `detect_tab_strategy()` handles negations (`"do not create a new tab"`), `_select_reusable_extension_tab()` matches idle tabs by URL or objective host/title keyword, and `NewTabAction` on `about:blank` navigates in place.
- **Pre-approval verification & env loading:** `PermissionEngine` checks `el.accessible_name` and gates `type(..., press_enter=True)` on message-compose inputs; `AgentLoop` verifies actual observed draft fields before approval/send and strips trailing objective instructions; `config.py` resolves `backend/.env` relative to `backend/`.

## Engineering Decisions & Trade-Offs
- **General closed-loop architecture over per-site workflows:** Fixes apply uniformly across Gmail, WhatsApp, Contexto, and unfamiliar SPAs without duplicating `AgentLoop` or `PermissionEngine`.
- **At-most-once conservative side-effect ledger:** When an external action disconnects or fails verification, it is marked `UNCERTAIN` and surfaced to the model rather than silently re-dispatched.
- **Additive Pydantic fields:** `delta_summary`, `failure_kind`, and `executed_side_effects` all have defaults so existing PostgreSQL rows and unit tests remain compatible without schema migrations.

## How to Run Tests
```powershell
# Extension checks & unit tests
node --check extension/content_observer.js
node --check extension/background.js
node extension/tests/observer.test.js
node extension/tests/interaction.test.js
node extension/tests/keyboard.test.js
node extension/tests/sidepanel.test.js

# Backend Phase 3A & regression tests
Set-Location C:\DeepDive\backend
.\.venv\Scripts\pytest.exe tests/test_phase3a_delta.py tests/test_phase3a_recovery.py tests/test_phase3a_side_effects.py tests/test_phase3a_chromium_matrix.py -v
.\.venv\Scripts\pytest.exe tests -q

# Frontend production build
Set-Location C:\DeepDive\frontend
npm run build
```

## Changelog (Phase 3A)
- Added `backend/app/agent/delta.py` (`FieldChange`, `ObservationDelta`, `compute_observation_delta`).
- Added `backend/app/agent/recovery.py` (`FailureKind`, `RecoveryDiagnosis`, `diagnose_failure`).
- Extended `StepRecord` (`delta_summary`, `failure_kind`) and `TaskState` (`executed_side_effects`) in `backend/app/agent/state.py`.
- Upgraded `_build_prompt_context()` in `backend/app/agent/provider.py` with rich action history and side-effect ledger.
- Fixed relative `.env` resolution in `backend/app/config.py`.
- Added `test_phase3a_delta.py`, `test_phase3a_recovery.py`, `test_phase3a_side_effects.py`, and `test_phase3a_chromium_matrix.py`.
