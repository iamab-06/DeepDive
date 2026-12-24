import math
from pydantic import BaseModel

from app.agent.visual.models import ComponentGeometrySpec, NormalizedPoint
from app.browser.actions import DragBetweenAction


class CanvasBounds(BaseModel):
    x: float
    y: float
    width: float
    height: float
    viewport_width: int = 1280
    viewport_height: int = 800


def normalized_to_viewport(
    pt: NormalizedPoint | tuple[float, float],
    bounds: CanvasBounds,
    *,
    margin_px: float = 8.0,
) -> tuple[float, float]:
    """Convert normalized (0..1) canvas coordinates into clamped viewport pixels."""
    nx, ny = (pt.x, pt.y) if isinstance(pt, NormalizedPoint) else pt
    nx = max(0.0, min(1.0, nx))
    ny = max(0.0, min(1.0, ny))

    usable_w = max(1.0, bounds.width - 2.0 * margin_px)
    usable_h = max(1.0, bounds.height - 2.0 * margin_px)
    vx = bounds.x + margin_px + nx * usable_w
    vy = bounds.y + margin_px + ny * usable_h

    vx = max(0.0, min(float(bounds.viewport_width - 1), vx))
    vy = max(0.0, min(float(bounds.viewport_height - 1), vy))
    return round(vx, 1), round(vy, 1)


def component_viewport_bbox(
    spec: ComponentGeometrySpec,
    bounds: CanvasBounds,
    *,
    margin_px: float = 8.0,
) -> tuple[float, float, float, float]:
    """Return (x1, y1, x2, y2) in viewport coordinates for a component's expected region."""
    if spec.shape == "circle":
        r = spec.radius if spec.radius is not None else min(spec.width, spec.height) / 2.0
        half_w = r
        half_h = r
    else:
        half_w = spec.width / 2.0
        half_h = spec.height / 2.0

    x1, y1 = normalized_to_viewport(
        (spec.center_x - half_w, spec.center_y - half_h), bounds, margin_px=margin_px
    )
    x2, y2 = normalized_to_viewport(
        (spec.center_x + half_w, spec.center_y + half_h), bounds, margin_px=margin_px
    )
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def generate_stroke_segments(
    spec: ComponentGeometrySpec,
    bounds: CanvasBounds,
    *,
    margin_px: float = 8.0,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Deterministically compute viewport stroke segments ((x1,y1), (x2,y2)) for any shape."""
    to_px = lambda nx, ny: normalized_to_viewport((nx, ny), bounds, margin_px=margin_px)  # noqa: E731

    if spec.shape == "line":
        s = spec.start or NormalizedPoint(
            x=max(0.0, spec.center_x - spec.width / 2.0),
            y=spec.center_y,
        )
        e = spec.end or NormalizedPoint(
            x=min(1.0, spec.center_x + spec.width / 2.0),
            y=spec.center_y,
        )
        return [(to_px(s.x, s.y), to_px(e.x, e.y))]

    if spec.shape == "rectangle":
        l = max(0.0, spec.center_x - spec.width / 2.0)
        r = min(1.0, spec.center_x + spec.width / 2.0)
        t = max(0.0, spec.center_y - spec.height / 2.0)
        b = min(1.0, spec.center_y + spec.height / 2.0)
        tl, tr, br, bl = to_px(l, t), to_px(r, t), to_px(r, b), to_px(l, b)
        return [(tl, tr), (tr, br), (br, bl), (bl, tl)]

    if spec.shape == "triangle":
        l = max(0.0, spec.center_x - spec.width / 2.0)
        r = min(1.0, spec.center_x + spec.width / 2.0)
        t = max(0.0, spec.center_y - spec.height / 2.0)
        b = min(1.0, spec.center_y + spec.height / 2.0)
        apex = to_px(spec.center_x, t)
        br = to_px(r, b)
        bl = to_px(l, b)
        return [(apex, br), (br, bl), (bl, apex)]

    if spec.shape == "circle":
        rad = spec.radius if spec.radius is not None else min(spec.width, spec.height) / 2.0
        # Adjust vertical radius by canvas aspect ratio so circles look circular in pixels.
        aspect = (bounds.width / max(1.0, bounds.height))
        rx = rad
        ry = rad * aspect
        n = spec.segments
        pts = [
            to_px(
                spec.center_x + rx * math.cos(2.0 * math.pi * i / n),
                spec.center_y + ry * math.sin(2.0 * math.pi * i / n),
            )
            for i in range(n)
        ]
        return [(pts[i], pts[(i + 1) % n]) for i in range(n)]

    if spec.shape in {"polygon", "curve", "strokes"} and len(spec.points) >= 2:
        pts = [to_px(p.x, p.y) for p in spec.points]
        segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
        if spec.shape == "polygon" and len(pts) >= 3:
            segs.append((pts[-1], pts[0]))
        return segs

    # Fallback: curve arc if no explicit points were given
    l = max(0.0, spec.center_x - spec.width / 2.0)
    r = min(1.0, spec.center_x + spec.width / 2.0)
    pts = [
        to_px(
            l + (r - l) * (i / 6.0),
            spec.center_y - math.sin(math.pi * (i / 6.0)) * (spec.height / 2.0),
        )
        for i in range(7)
    ]
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def strokes_to_drag_actions(
    segments: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    observation_id: str,
    description: str = "",
    duration_ms: int = 160,
) -> list[DragBetweenAction]:
    return [
        DragBetweenAction(
            start_x=p1[0],
            start_y=p1[1],
            end_x=p2[0],
            end_y=p2[1],
            observation_id=observation_id,
            duration_ms=duration_ms,
            reason=description or "Execute geometric stroke",
        )
        for p1, p2 in segments
    ]
