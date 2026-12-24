import asyncio
import time
from playwright.async_api import Page

from app.agent.visual.geometry import (
    CanvasBounds,
    generate_stroke_segments,
    strokes_to_drag_actions,
)
from app.agent.visual.models import (
    ComponentVerificationResult,
    VisualComponent,
    VisualExecutionReport,
    VisualPlan,
)
from app.agent.visual.planner import VisualPlannerProtocol
from app.agent.visual.verifier import VisualTaskVerifier
from app.browser import ActionExecutor, BrowserSession, PageObserver
from app.browser.actions import PageObservation
from app.permissions import PermissionDecisionStatus, PermissionEngine


class VisualTaskRunner:
    """Sequential visual planning, execution, verification, and bounded correction loop."""

    def __init__(
        self,
        *,
        session: BrowserSession,
        observer: PageObserver,
        executor: ActionExecutor,
        permissions: PermissionEngine,
        planner: VisualPlannerProtocol,
        verifier: VisualTaskVerifier,
        max_corrections_per_component: int = 2,
        max_total_corrections: int = 5,
    ) -> None:
        self.session = session
        self.observer = observer
        self.executor = executor
        self.permissions = permissions
        self.planner = planner
        self.verifier = verifier
        self.max_corrections_per_component = max_corrections_per_component
        self.max_total_corrections = max_total_corrections

    @staticmethod
    def _extract_canvas_bounds(obs: PageObservation) -> CanvasBounds:
        canvas = next((r for r in obs.visual_regions if r.kind == "canvas"), None)
        if canvas is None and obs.visual_regions:
            canvas = obs.visual_regions[0]
        if canvas is None:
            raise RuntimeError("No canvas or drawable visual region detected on the page.")
        return CanvasBounds(
            x=canvas.bbox.x,
            y=canvas.bbox.y,
            width=canvas.bbox.width,
            height=canvas.bbox.height,
            viewport_width=obs.viewport_width,
            viewport_height=obs.viewport_height,
        )

    @staticmethod
    def _order_components(components: list[VisualComponent]) -> list[VisualComponent]:
        by_id = {c.component_id: c for c in components}
        ordered: list[VisualComponent] = []
        visited: set[str] = set()

        def visit(comp: VisualComponent) -> None:
            if comp.component_id in visited:
                return
            visited.add(comp.component_id)
            for dep_id in comp.depends_on:
                if dep_id in by_id:
                    visit(by_id[dep_id])
            ordered.append(comp)

        for c in components:
            visit(c)
        return ordered

    async def run(
        self,
        *,
        objective: str,
        task_id: str = "visual-task",
        target_page: Page | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> VisualExecutionReport:
        t0 = time.perf_counter()
        obs_initial = await self.observer.observe(
            self.session,
            target_page=target_page,
            include_screenshot=True,
            annotate_screenshot=False,
        )
        bounds = self._extract_canvas_bounds(obs_initial)
        before_shot = obs_initial.screenshot_b64

        plan, plan_tokens = await self.planner.plan(
            objective=objective,
            bounds=bounds,
            screenshot_b64=before_shot,
        )
        plan.components = self._order_components(plan.components)

        model_calls = 1
        total_tokens = plan_tokens
        total_mouse_actions = 0
        total_corrections = 0
        verifications: list[ComponentVerificationResult] = []
        current_obs = obs_initial

        for comp in plan.components:
            if cancel_event is not None and cancel_event.is_set():
                return VisualExecutionReport(
                    status="cancelled",
                    plan=plan,
                    verifications=verifications,
                    total_mouse_actions=total_mouse_actions,
                    total_corrections=total_corrections,
                    model_calls=model_calls,
                    total_tokens=total_tokens,
                    duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                    before_screenshot_b64=before_shot,
                    after_screenshot_b64=current_obs.screenshot_b64,
                    summary="Visual task cancelled.",
                )

            comp.status = "in_progress"
            spec = comp.geometry
            comp_verified = False
            last_ver: ComponentVerificationResult | None = None

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    comp.status = "failed"
                    return VisualExecutionReport(
                        status="cancelled",
                        plan=plan,
                        verifications=verifications,
                        total_mouse_actions=total_mouse_actions,
                        total_corrections=total_corrections,
                        model_calls=model_calls,
                        total_tokens=total_tokens,
                        duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                        before_screenshot_b64=before_shot,
                        after_screenshot_b64=current_obs.screenshot_b64,
                        summary="Visual task cancelled mid-component.",
                    )

                comp_before_shot = current_obs.screenshot_b64
                segments = generate_stroke_segments(spec, bounds)
                actions = strokes_to_drag_actions(
                    segments,
                    observation_id=current_obs.observation_id,
                    description=comp.description,
                )

                for act in actions:
                    perm = self.permissions.evaluate(act, observation=current_obs, task_id=task_id)
                    if perm.status != PermissionDecisionStatus.ALLOW:
                        comp.status = "failed"
                        return VisualExecutionReport(
                            status="failed",
                            plan=plan,
                            verifications=verifications,
                            total_mouse_actions=total_mouse_actions,
                            total_corrections=total_corrections,
                            model_calls=model_calls,
                            total_tokens=total_tokens,
                            duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                            before_screenshot_b64=before_shot,
                            after_screenshot_b64=current_obs.screenshot_b64,
                            summary=f"Blocked by PermissionEngine: {perm.reason}",
                        )
                    res = await self.executor.execute(
                        self.session,
                        act,
                        target_page=target_page,
                        expected_observation_id=current_obs.observation_id,
                        current_observation=current_obs,
                        cancel_event=cancel_event,
                        requesting_task_id=task_id,
                    )
                    total_mouse_actions += 1
                    if not res.success:
                        break

                # Capture fresh screenshot after executing component strokes
                current_obs = await self.observer.observe(
                    self.session,
                    target_page=target_page,
                    include_screenshot=True,
                    annotate_screenshot=False,
                )

                ver, ver_tokens = await self.verifier.verify_component(
                    component=comp,
                    bounds=bounds,
                    before_screenshot_b64=comp_before_shot,
                    after_screenshot_b64=current_obs.screenshot_b64,
                )
                if ver_tokens > 0:
                    model_calls += 1
                    total_tokens += ver_tokens
                last_ver = ver

                if ver.verified:
                    comp.status = "verified"
                    comp_verified = True
                    break

                if (
                    comp.correction_attempts < self.max_corrections_per_component
                    and total_corrections < self.max_total_corrections
                ):
                    comp.correction_attempts += 1
                    total_corrections += 1
                    spec = self.verifier.build_correction_geometry(spec, comp.correction_attempts)
                    continue
                break

            if last_ver is not None:
                verifications.append(last_ver)
            if not comp_verified:
                comp.status = "failed"

        verified_count = sum(1 for c in plan.components if c.status == "verified")
        total_count = len(plan.components)
        if verified_count == total_count:
            final_status = "completed"
        elif verified_count > 0:
            final_status = "partial"
        else:
            final_status = "failed"

        return VisualExecutionReport(
            status=final_status,
            plan=plan,
            verifications=verifications,
            total_mouse_actions=total_mouse_actions,
            total_corrections=total_corrections,
            model_calls=model_calls,
            total_tokens=total_tokens,
            duration_ms=round((time.perf_counter() - t0) * 1000, 1),
            before_screenshot_b64=before_shot,
            after_screenshot_b64=current_obs.screenshot_b64,
            summary=f"Verified {verified_count}/{total_count} visual components ({total_corrections} corrections).",
        )
