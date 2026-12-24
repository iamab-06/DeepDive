# Testing & Evaluation

DEEPDIVE uses a two-tier verification strategy:
1. **Deterministic automated regression suite** (`pytest`) using local HTML fixtures and mocked Gemini responses.
2. **Live browser evaluation harnesses** against real websites over authorized Chrome CDP.

---

## Automated Regression Suite

Run all backend tests:

```powershell
cd backend
.\.venv\Scripts\pytest.exe -v
```

### Test Coverage (`backend/tests/` — 13 Test Files)

| Test File | Scope |
|---|---|
| `test_health.py` | FastAPI `/health`, `/api/echo`, `/api/ai/analyze`, validation & error handling |
| `test_browser.py` | `BrowserSession`, `PageObserver`, `ActionExecutor` DOM actions |
| `test_permissions.py` | Category A/B/C rules, URL validator, SHA-256 `ApprovalStore` tamper/expiry checks |
| `test_agent_loop.py` | `AgentLoop`, retries, loop detection, approval pauses, cancellation, WebSocket streaming |
| `test_batch_g.py` | Set-of-Mark visual grounding + `ObjectiveValidator` constraint drift detection |
| `test_calendar_regression.py` | Date-picker & calendar selection regressions |
| `test_cdp_session.py` | Loopback CDP validation, tab discovery, disconnect/reconnect safety |
| `test_range_controls.py` | `RangeMetadata` detection and 3-tier `set_range` / `adjust_slider` execution |
| `test_tab_management.py` | `detect_tab_strategy()`, `looks_like_followup()`, `keep_tabs_open` |
| `test_task_isolation.py` | `TaskBrowserContext` page binding and concurrent multi-tab locking |
| `test_navigation_stability.py` | `Execution context was destroyed` recovery, SPA vs full navigation, stale `observation_id` rejection |
| `test_visual_interaction.py` | CBVI `click_at`, `drag_between`, `move_mouse`, viewport bounds, `VisualRegion` |
| `test_visual_planning.py` | VPVE `GeminiVisualPlanner`, `geometry.py`, `VisualTaskVerifier`, `VisualTaskRunner` |

---

## Live Browser Evaluations (CDP)

Live evaluations were executed against real websites using `start_authorized_browser.ps1` (`127.0.0.1:9222`):

| Evaluation | Harness | Result | Metrics |
|---|---|---|---|
| **Kleki CBVI** | `run_cbvi_live_eval.py` | `completed` | 4 steps, `24.2s`, `9,293` tokens |
| **Lichess CBVI** | `run_cbvi_live_eval.py` | `completed` | 8 steps, `44.9s`, `22,771` tokens (`1. e4` played, `1... e5` observed) |
| **VPVE House (`test_a_house`)** | `run_vpve_kleki_eval.py` | `completed` | `6/6` components verified, `2` corrections, `40` mouse actions, `112.0s` |
| **VPVE Shapes (`test_b_shapes`)** | `run_vpve_kleki_eval.py` | `partial` | `3/4` verified (`square_shape` rejected as rectangle), `4` corrections, `119.9s` |
| **VPVE Landscape (`test_c_landscape`)** | `run_vpve_kleki_eval.py` | `partial` | `6/8` verified, `5` corrections, `143.7s` |
| **VPVE Correction (`test_d_correction`)** | `run_vpve_kleki_eval.py` | `partial` | `1/2` verified (`square_1` failed pixel delta `0.00030`), `3` corrections, `71.2s` |
| **Google Flights (7 Jan 2027, >4 PM)** | `run_live_demo.py` | `failed` (safe loop stop) | Stopped at Step 13 (`Loop detected`) after Google Flights returned `"No results returned. Oops, something went wrong."` |

---

## Frontend Build Verification

```powershell
cd frontend
npm run build
```

Runs `tsc -b && vite build` to verify TypeScript strict compilation and Vite bundling.
