# Coordinate-Based Visual Interaction (CBVI)

DEEPDIVE supports **Coordinate-Based Visual Interaction (CBVI)** so the agent can operate `<canvas>`, `<svg>`, custom web components, game boards, and controls that lack accessible DOM metadata.

## Hybrid Grounding Model

1. **DOM / ARIA Grounding (Primary)**: `PageObserver` extracts up to 160 visible interactive elements with `data-deepdive-id`.
2. **Visual Region Detection**: `PageObserver` detects `<canvas>`, `<svg>`, `[role="application"]`, and custom elements, recording their bounding boxes in `PageObservation.visual_regions`.
3. **Set-of-Mark (SoM) Screenshots**: When visual grounding is needed, `PageObserver` injects temporary `deepdive-som-overlay` bounding boxes + ID labels over detected elements, captures a PNG screenshot, and immediately removes the overlay DOM nodes.
4. **Coordinate Grounding Metadata**: Every visual observation records `viewport_width`, `viewport_height`, `device_pixel_ratio`, `observation_id`, and `screenshot_hash`.

---

## CBVI Browser Actions (`backend/app/browser/actions.py`)

| Action | Fields | Behavior |
|---|---|---|
| `ClickAtAction` (`click_at`) | `x`, `y`, `observation_id`, `button` (`left`/`right`/`middle`), `click_count` (1–3) | Validates `observation_id` and viewport bounds, moves mouse, clicks at `(x, y)` |
| `DragBetweenAction` (`drag_between`) | `start_x`, `start_y`, `end_x`, `end_y`, `observation_id`, `duration_ms` | Validates `observation_id` and both points, interpolates smooth drag steps, guarantees `mouse.up()` in `finally` |
| `MoveMouseAction` (`move_mouse`) | `x`, `y`, `observation_id` | Moves pointer for hover/preview interactions |

## Safety & Accuracy Checks

- **Strict `observation_id` matching**: Coordinates from an old observation are rejected after navigation, resize, or DOM replacement.
- **Viewport bounds check**: `_validate_visual_coords()` in `ActionExecutor` rejects negative coordinates or coordinates outside `(viewport_width, viewport_height)`.
- **Permission Engine integration**: `PermissionEngine` inspects underlying DOM elements at `(x, y)` (`coordinate_sensitive_target`) when available so coordinate clicks cannot bypass Category B sensitive-button gates.
