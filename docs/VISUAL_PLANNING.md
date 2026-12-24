# Visual Planning & Task Verification Engine (VPVE)

The **Visual Planning & Task Verification Engine (VPVE)** in `backend/app/agent/visual/` enables DEEPDIVE to plan, execute, inspect, and iteratively correct multi-component visual tasks on `<canvas>` applications (such as Kleki) rather than emitting unverified mouse strokes.

## Architecture Pipeline

```text
User Instruction
  │
  ▼
is_visual_drawing_task()
  │
  ▼
GeminiVisualPlanner (planner.py) ──► VisualTaskPlan (ordered VisualComponent list)
  │
  ▼
geometry.py (normalized 0..1 coordinates -> viewport pixel strokes within canvas bounds)
  │
  ▼
PermissionEngine ──► ActionExecutor (drag_between / click_at)
  │
  ▼
VisualTaskVerifier (verifier.py)
  ├── Deterministic pixel-delta check (image diff vs pre-stroke screenshot)
  └── Gemini multimodal verification (compares result vs component criteria)
  │
  ├──► Passed -> Next component
  └──► Failed -> Bounded correction retries -> Final status (completed / partial / failed)
```

---

## Modules (`backend/app/agent/visual/`)

| Module | Responsibility |
|---|---|
| `models.py` | `ShapeType`, `NormalizedPoint`, `VisualComponent`, `VisualTaskPlan`, `VisualVerificationResult`, `VisualTaskReport` |
| `geometry.py` | Clamps normalized coordinates `[0, 1]` into the detected canvas bounding box (`VisualRegion`), generates stroke paths for lines, rectangles, triangles, circles, polygons, and polylines |
| `planner.py` | `GeminiVisualPlanner` decomposes a visual prompt into ordered components with dependencies, normalized positions, sizes, and verification criteria |
| `verifier.py` | `VisualTaskVerifier` computes deterministic PNG pixel-change ratio (`pixel_delta`) and calls Gemini vision to verify whether each component was drawn accurately |
| `runner.py` | `VisualTaskRunner` orchestrates planning, canvas detection, stroke execution, verification, bounded correction loops, and reporting |

---

## Verification & Honesty Guarantee

`VisualTaskRunner` never reports `completed` unless all planned components pass verification:
- If a component produces negligible pixel delta (`pixel_delta` below threshold) or fails Gemini visual inspection after bounded correction attempts, the task finishes with partial/failed component details rather than falsely claiming success.
