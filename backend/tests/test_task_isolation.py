import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest

from app.agent.loop import AgentLoop
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import ActionExecutor, BrowserSession, PageObserver, TaskBrowserContext
from app.browser.actions import ClickAction, DoneAction, NavigateAction, PageObservation
from app.permissions import PermissionEngine, PermissionPolicy


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        label = self.path.lstrip("/") or "home"
        html = f"""<!doctype html>
        <html>
          <head><title>Page {label}</title></head>
          <body>
            <h1>PAGE={label}</h1>
            <button id="btn" onclick="document.getElementById('out').innerText='CLICKED={label}'">Action {label}</button>
            <div id="out">IDLE</div>
          </body>
        </html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def iso_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


async def test_scenario_a_concurrent_tasks_and_c_manual_tab_switch(iso_url: str):
    """Task A (Tab 1) & Task B (Tab 2) run concurrently while user switches active tab to Tab 3."""
    session = BrowserSession(headless=True)
    await session.start()
    try:
        page_a = await session.get_active_page()
        rec_a = session.tab_registry.register(page_a, owner="agent", task_id="task-a")

        page_b = await session.new_tab(owner="agent", task_id="task-b", focus=False)
        rec_b = session.tab_registry.register(page_b, owner="agent", task_id="task-b")

        # User manually opens and switches to Tab 3 (must NOT hijack Task A or Task B!)
        page_user = await session.new_tab(url=f"{iso_url}/youtube", owner="user", focus=True)
        assert session.get_active_tab_index() == 2

        ctx_a = TaskBrowserContext(session=session, task_id="task-a", tab_id=rec_a.tab_id, page=page_a, lock=rec_a.lock)
        ctx_b = TaskBrowserContext(session=session, task_id="task-b", tab_id=rec_b.tab_id, page=page_b, lock=rec_b.lock)

        def _make_decider(target_path: str):
            class _D:
                async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
                    if target_path not in observation.url:
                        return AgentDecision(thought="Navigate", action=NavigateAction(url=f"{iso_url}/{target_path}"))
                    if f"CLICKED={target_path}" in observation.text_excerpt:
                        return AgentDecision(thought="Done", action=DoneAction(final_answer=f"DONE={target_path}"))
                    btn = next(e for e in observation.elements if e.tag == "button")
                    return AgentDecision(thought="Click", action=ClickAction(element_id=btn.element_id))
            return _D()

        loop_a = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_make_decider("nvidia"),
            browser_context=ctx_a,
        )
        loop_b = AgentLoop(
            session=session,
            observer=PageObserver(),
            executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_make_decider("amd"),
            browser_context=ctx_b,
        )

        t0 = time.perf_counter()
        res_a, res_b = await asyncio.gather(
            loop_a.run(TaskState(task_id="task-a", objective="Research NVIDIA")),
            loop_b.run(TaskState(task_id="task-b", objective="Research AMD")),
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms > 0

        assert res_a.status == TaskStatus.COMPLETED
        assert res_b.status == TaskStatus.COMPLETED
        assert res_a.final_answer == "DONE=nvidia"
        assert res_b.final_answer == "DONE=amd"

        # User's manually selected Tab 3 (youtube) was never touched!
        assert page_user.url.endswith("/youtube")
        assert session.get_active_tab_index() == 2

        # Cross-task stale observation ID from Page A rejected on Page B
        obs_a = await PageObserver().observe(session, target_page=page_a)
        btn_a = next(e for e in obs_a.elements if e.tag == "button")
        cross_res = await ActionExecutor().execute(
            session,
            ClickAction(element_id=btn_a.element_id),
            target_page=page_b,
            expected_observation_id=obs_a.observation_id,
        )
        assert cross_res.success is False
        assert "Stale element_id" in (cross_res.error or "")
    finally:
        await session.close()


async def test_scenario_d_cancel_and_e_unexpected_tab_close(iso_url: str):
    """Cancelling Task A or closing Tab 1 mid-task must not affect Task B."""
    session = BrowserSession(headless=True)
    await session.start()
    try:
        page_a = await session.get_active_page()
        await page_a.goto(f"{iso_url}/a", wait_until="domcontentloaded")
        rec_a = session.tab_registry.register(page_a, owner="agent", task_id="task-a")

        page_b = await session.new_tab(url=f"{iso_url}/b", owner="agent", task_id="task-b", focus=False)
        rec_b = session.tab_registry.register(page_b, owner="agent", task_id="task-b")

        ctx_a = TaskBrowserContext(session=session, task_id="task-a", tab_id=rec_a.tab_id, page=page_a, lock=rec_a.lock)
        ctx_b = TaskBrowserContext(session=session, task_id="task-b", tab_id=rec_b.tab_id, page=page_b, lock=rec_b.lock)

        # Scenario D: Task A cancelled immediately; Task B completes normally
        cancel_a = asyncio.Event()
        cancel_a.set()

        class _DoneB:
            async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
                return AgentDecision(thought="Done B", action=DoneAction(final_answer=observation.url))

        res_a = await AgentLoop(
            session=session, observer=PageObserver(), executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_DoneB(), browser_context=ctx_a,
        ).run(TaskState(task_id="task-a", objective="Task A"), cancel_event=cancel_a)

        res_b = await AgentLoop(
            session=session, observer=PageObserver(), executor=ActionExecutor(),
            permissions=PermissionEngine(policy=PermissionPolicy(allow_localhost=True)),
            decider=_DoneB(), browser_context=ctx_b,
        ).run(TaskState(task_id="task-b", objective="Task B"))

        assert res_a.status == TaskStatus.CANCELLED
        assert res_b.status == TaskStatus.COMPLETED
        assert res_b.final_answer.endswith("/b")

        # Scenario E: Close Tab A unexpectedly -> Task A raises clean RuntimeError; Tab B unaffected
        await page_a.close()
        assert ctx_a.is_alive is False
        assert ctx_b.is_alive is True
        with pytest.raises(RuntimeError, match="closed"):
            ctx_a.get_page()
    finally:
        await session.close()


async def test_scenario_b_same_tab_lock_serializes_access(iso_url: str):
    """Two coroutines contending on the same tab lock execute strictly one at a time."""
    session = BrowserSession(headless=True)
    await session.start()
    try:
        page = await session.get_active_page()
        rec = session.tab_registry.register(page, owner="agent", task_id="t1")
        order: list[str] = []

        async def worker(name: str, delay: float):
            async with rec.lock:
                order.append(f"{name}-start")
                await asyncio.sleep(delay)
                order.append(f"{name}-end")

        await asyncio.gather(worker("A", 0.08), worker("B", 0.02))
        assert order in (
            ["A-start", "A-end", "B-start", "B-end"],
            ["B-start", "B-end", "A-start", "A-end"],
        )
    finally:
        await session.close()
