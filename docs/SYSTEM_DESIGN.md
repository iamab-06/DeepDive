# System Design

This document explains the design decisions, invariants, and end-to-end data flows across DEEPDIVE.

## Design Principles

1. **Structured Action Protocol**: Rather than letting an LLM emit raw Playwright code or CSS/XPath selectors, DEEPDIVE constrains decisions to a discriminated Pydantic union (`BrowserAction` in `backend/app/browser/actions.py`) referencing ephemeral observation-scoped IDs (`e1`, `e2`, ...) or validated viewport coordinates.
2. **Observation-Scoped Grounding (`observation_id`)**: Every `PageObserver.observe()` call stamps interactive DOM elements with `data-deepdive-obs` and returns a unique `observation_id` (e.g., `obs_32ec111b`). `ActionExecutor` verifies that the target element or coordinate belongs to the latest observation on that specific `Page` before acting.
3. **Hybrid Interaction Hierarchy**:
   - **Primary**: Accessible DOM/ARIA element IDs (`click`, `type`, `select`).
   - **Specialized**: 3-tier range/slider interaction (`set_range`, `adjust_slider`) for native `<input type="range">` and custom ARIA sliders.
   - **Fallback / Visual**: Coordinate-Based Visual Interaction (`click_at`, `drag_between`, `move_mouse`) for `<canvas>`, `<svg>`, and custom web components.
4. **Fail-Safe Defaults**:
   - Loopback-only CDP URLs (`localhost`, `127.0.0.1`, `::1`).
   - Dedicated authorized browser profile (`start_authorized_browser.ps1`), never silently attaching to the user's default profile.
   - Disconnecting DEEPDIVE in CDP mode does not close the user's browser (`keep_tabs_open=True` by default).

---

## End-to-End Task Execution Flow

```mermaid
sequenceDiagram
    participant U as User / UI
    participant API as FastAPI (/api/tasks)
    participant TM as TaskManager
    participant CTX as TaskBrowserContext
    participant LOOP as AgentLoop
    participant GEM as GeminiActionDecider
    participant PERM as PermissionEngine
    participant EXE as ActionExecutor

    U->>API: POST /api/tasks {objective}
    API->>TM: create_and_start_task()
    TM->>CTX: acquire tab + lock (TabOwnershipRegistry)
    API-->>U: 201 Created {task_id}
    U->>API: WS /ws/tasks/{task_id}

    loop Until done / failed / cancelled / max_steps
        LOOP->>CTX: observe(include_screenshot?)
        CTX-->>LOOP: PageObservation (elements, sliders, visual_regions)
        LOOP->>GEM: decide_next_action(observation, history, objective)
        GEM-->>LOOP: BrowserAction + reasoning
        LOOP->>PERM: evaluate(action, context)
        alt Category C (Blocked)
            PERM-->>LOOP: BLOCK -> record error & retry/fail
        else Category B (Approval Required)
            PERM-->>LOOP: REQUIRE_APPROVAL (SHA-256 token)
            LOOP-->>U: WS event: approval_required
            U->>API: POST /api/tasks/{id}/approve {token, approved}
        else Category A (Allowed)
            LOOP->>EXE: execute(action, observation_id)
            EXE-->>LOOP: ActionExecutionResult + verification
            LOOP-->>U: WS event: step_completed
        end
    end
```

---

## Routing Between Standard `AgentLoop` and Visual `VisualTaskRunner`

When a task is created in `TaskManager` (`backend/app/agent/manager.py`), visual/drawing intent is detected via `is_visual_drawing_task()` (`backend/app/agent/visual/runner.py`):

- **Standard web tasks** (search, flight lookup, form filling, Gmail drafting, Lichess moves) run through `AgentLoop` (`backend/app/agent/loop.py`).
- **Visual/canvas creation tasks** (e.g., `"Draw a simple house..."` on a drawing app) navigate to the canvas if needed and hand off to `VisualTaskRunner` (`backend/app/agent/visual/runner.py`), which decomposes the prompt into geometric components, plans normalized canvas coordinates, draws them via `ActionExecutor`, and verifies each component visually before completing.
