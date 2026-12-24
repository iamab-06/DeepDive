import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest

from app.agent.visual import (
    CanvasBounds,
    ComponentGeometrySpec,
    NormalizedPoint,
    VisualComponent,
    VisualPlan,
    VisualTaskRunner,
    VisualTaskVerifier,
    generate_stroke_segments,
    normalized_to_viewport,
)
from app.agent.visual.verifier import _VisionCheckSchema
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import NavigateAction
from app.permissions import PermissionEngine, PermissionPolicy

CANVAS_FIXTURE_HTML = """<!doctype html>
<html>
  <head><title>VPVE Canvas Fixture</title></head>
  <body style="margin:0; padding:16px; background:#fff;">
    <canvas id="pad" width="500" height="360" style="border:1px solid #222; display:block;"></canvas>
    <script>
      const c = document.getElementById('pad');
      const ctx = c.getContext('2d');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, c.width, c.height);
      let down = false;
      c.addEventListener('mousedown', (e) => {
        down = true;
        const r = c.getBoundingClientRect();
        ctx.beginPath();
        ctx.moveTo(e.clientX - r.left, e.clientY - r.top);
      });
      c.addEventListener('mousemove', (e) => {
        if (!down) return;
        const r = c.getBoundingClientRect();
        ctx.lineTo(e.clientX - r.left, e.clientY - r.top);
        ctx.strokeStyle = '#111111';
        ctx.lineWidth = 3;
        ctx.stroke();
      });
      window.addEventListener('mouseup', () => { down = false; });
    </script>
  </body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(CANVAS_FIXTURE_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def canvas_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_geometry_normalized_bounds_and_shapes():
    bounds = CanvasBounds(x=20, y=40, width=400, height=300, viewport_width=1280, viewport_height=800)

    # Boundary clamping
    x0, y0 = normalized_to_viewport((-0.5, -0.2), bounds, margin_px=10)
    x1, y1 = normalized_to_viewport((1.5, 1.8), bounds, margin_px=10)
    assert x0 == 30.0 and y0 == 50.0
    assert x1 == 410.0 and y1 == 330.0

    # Shapes produce expected segment counts inside canvas bounds
    rect = generate_stroke_segments(ComponentGeometrySpec(shape="rectangle", center_x=0.5, center_y=0.5, width=0.4, height=0.3), bounds)
    tri = generate_stroke_segments(ComponentGeometrySpec(shape="triangle", center_x=0.5, center_y=0.3, width=0.4, height=0.2), bounds)
    circ = generate_stroke_segments(ComponentGeometrySpec(shape="circle", center_x=0.8, center_y=0.2, radius=0.1, segments=12), bounds)
    line = generate_stroke_segments(ComponentGeometrySpec(shape="line", start=NormalizedPoint(x=0.1, y=0.5), end=NormalizedPoint(x=0.9, y=0.5)), bounds)
    poly = generate_stroke_segments(
        ComponentGeometrySpec(
            shape="polygon",
            points=[NormalizedPoint(x=0.2, y=0.2), NormalizedPoint(x=0.4, y=0.2), NormalizedPoint(x=0.3, y=0.4)],
        ),
        bounds,
    )
    assert len(rect) == 4
    assert len(tri) == 3
    assert len(circ) == 12
    assert len(line) == 1
    assert len(poly) == 3
    for segs in (rect, tri, circ, line, poly):
        for (ax, ay), (bx, by) in segs:
            assert bounds.x <= ax <= bounds.x + bounds.width
            assert bounds.y <= ay <= bounds.y + bounds.height
            assert bounds.x <= bx <= bounds.x + bounds.width
            assert bounds.y <= by <= bounds.y + bounds.height


async def test_verifier_rejects_hallucinated_confidence_when_nothing_drawn():
    class _LyingVision:
        async def check_component(self, **kw):
            return _VisionCheckSchema(detected=True, confidence=0.98, issues=[], verified=True), 50

    verifier = VisualTaskVerifier(vision_verifier=_LyingVision())
    comp = VisualComponent(
        component_id="roof",
        description="Triangular roof",
        geometry=ComponentGeometrySpec(shape="triangle", center_x=0.5, center_y=0.3, width=0.3, height=0.2),
    )
    bounds = CanvasBounds(x=0, y=0, width=500, height=400)
    # Identical before/after (nothing drawn) -> must reject regardless of _LyingVision!
    res, tokens = await verifier.verify_component(
        component=comp,
        bounds=bounds,
        before_screenshot_b64="same",
        after_screenshot_b64="same",
    )
    assert res.verified is False
    assert res.deterministic_check_passed is False
    assert tokens == 0


async def test_sequential_execution_dependency_order_and_completion(canvas_url: str):
    class _MockPlanner:
        async def plan(self, *, objective, bounds, screenshot_b64=None):
            # Deliberately out of order: roof depends_on body
            return (
                VisualPlan(
                    objective=objective,
                    components=[
                        VisualComponent(
                            component_id="roof",
                            description="Triangular roof",
                            geometry=ComponentGeometrySpec(shape="triangle", center_x=0.5, center_y=0.3, width=0.3, height=0.2),
                            depends_on=["body"],
                        ),
                        VisualComponent(
                            component_id="body",
                            description="Rectangular body",
                            geometry=ComponentGeometrySpec(shape="rectangle", center_x=0.5, center_y=0.55, width=0.3, height=0.3),
                        ),
                    ],
                ),
                100,
            )

    class _GoodVision:
        async def check_component(self, *, component, screenshot_b64, pixel_delta_ratio):
            return _VisionCheckSchema(detected=True, confidence=0.9, issues=[], verified=True), 40

    session = BrowserSession(headless=True)
    await session.start()
    try:
        await ActionExecutor().execute(session, NavigateAction(url=canvas_url))
        perms = PermissionEngine(policy=PermissionPolicy(allow_localhost=True))
        runner = VisualTaskRunner(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=perms,
            planner=_MockPlanner(),
            verifier=VisualTaskVerifier(vision_verifier=_GoodVision()),
        )
        report = await runner.run(objective="Draw a house body and roof")
        assert report.status == "completed"
        assert [c.component_id for c in report.plan.components] == ["body", "roof"]
        assert all(v.verified for v in report.verifications)
        assert report.total_mouse_actions == 7  # 4 rect + 3 tri
        assert len(perms.audit_log) == 7
        assert report.before_screenshot_b64 is not None
        assert report.after_screenshot_b64 is not None
    finally:
        await session.close()


async def test_correction_retry_limits_partial_and_cancellation(canvas_url: str):
    class _TwoShapesPlanner:
        async def plan(self, *, objective, bounds, screenshot_b64=None):
            return (
                VisualPlan(
                    objective=objective,
                    components=[
                        VisualComponent(
                            component_id="sq",
                            description="Square",
                            geometry=ComponentGeometrySpec(shape="rectangle", center_x=0.3, center_y=0.5, width=0.2, height=0.2),
                        ),
                        VisualComponent(
                            component_id="circ",
                            description="Circle",
                            geometry=ComponentGeometrySpec(shape="circle", center_x=0.7, center_y=0.5, radius=0.1, segments=8),
                        ),
                    ],
                ),
                50,
            )

    class _RejectCircleVision:
        async def check_component(self, *, component, screenshot_b64, pixel_delta_ratio):
            if component.component_id == "sq":
                return _VisionCheckSchema(detected=True, confidence=0.88, issues=[], verified=True), 20
            return _VisionCheckSchema(detected=False, confidence=0.3, issues=["Circle incomplete"], verified=False), 20

    session = BrowserSession(headless=True)
    await session.start()
    try:
        await ActionExecutor().execute(session, NavigateAction(url=canvas_url))
        runner = VisualTaskRunner(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            planner=_TwoShapesPlanner(),
            verifier=VisualTaskVerifier(vision_verifier=_RejectCircleVision()),
            max_corrections_per_component=2,
            max_total_corrections=5,
        )
        report = await runner.run(objective="Draw square and circle")
        assert report.status == "partial"
        assert report.total_corrections == 2
        assert report.plan.components[0].status == "verified"
        assert report.plan.components[1].status == "failed"
        assert report.plan.components[1].correction_attempts == 2

        # Cancellation test
        cancel = asyncio.Event()
        cancel.set()
        cancelled = await runner.run(objective="Cancelled draw", cancel_event=cancel)
        assert cancelled.status == "cancelled"
    finally:
        await session.close()
