import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest
from fastapi.testclient import TestClient

from app.agent.manager import TaskManager
from app.agent.provider import AgentDecision
from app.agent.state import TaskState, TaskStatus
from app.browser import BrowserSession
from app.browser.actions import DoneAction, NavigateAction, PageObservation
from app.browser.tab_manager import TabOwnershipRegistry, detect_tab_strategy, looks_like_followup
from app.main import create_app
from app.permissions import PermissionPolicy

PAGE_HTML = """<!doctype html>
<html>
  <head><title>Tab Fixture</title></head>
  <body><h1>Hello Tab</h1></body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(PAGE_HTML.encode("utf-8"))

    def log_message(self, format, *args):  # noqa: A002
        return


@pytest.fixture(scope="module")
def tab_url():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_tab_strategy_detection_and_followup():
    assert detect_tab_strategy("Search for the latest Python tutorials and keep the results open in this tab.") == "reuse_active"
    assert detect_tab_strategy("Find the official React documentation. Do not open another tab.") == "reuse_active"
    assert detect_tab_strategy("Do not create a new tab. Search for Python.") == "reuse_active"
    assert detect_tab_strategy("Don't open a new tab, stay here.") == "reuse_active"
    assert detect_tab_strategy("Without creating a new tab, refresh the page.") == "reuse_active"
    assert detect_tab_strategy(
        "Use the EXISTING browser tab open at https://contexto.me/en/unlimited. Do not create a new tab."
    ) == "reuse_existing"
    assert detect_tab_strategy("Open GitHub in a new tab without disturbing my current page.") == "new_tab"
    assert detect_tab_strategy("Compare laptop prices on Amazon and Flipkart. Use separate tabs.") == "multi_tab"
    assert detect_tab_strategy("Compare NVIDIA and AMD GPUs") == "multi_tab"
    assert detect_tab_strategy("Search for Python tutorials") == "reuse_active"

    assert looks_like_followup("Now compare their GPUs.") is True
    assert looks_like_followup("Which one has the best camera?") is True
    assert looks_like_followup("Search for Python tutorials") is False


async def test_user_owned_tab_protection_and_completed_tab_preservation(tab_url: str):
    session = BrowserSession(headless=True)
    await session.start()
    try:
        # Mark initial tab explicitly as user-owned (same as CDP attach behavior)
        user_page = await session.get_active_page()
        await user_page.goto(tab_url, wait_until="domcontentloaded")
        rec = session.tab_registry.register(user_page, owner="user")
        rec.owner = "user"

        # Refuses to close user-owned tab automatically
        with pytest.raises(PermissionError):
            await session.close_tab(0)

        # Agent-created tab is tracked and can be closed explicitly when requested
        agent_page = await session.new_tab(url=tab_url, owner="agent", task_id="t1")
        agent_rec = session.tab_registry.get_by_page(agent_page)
        assert agent_rec is not None
        assert agent_rec.owner == "agent"
        assert agent_rec.assigned_task_id == "t1"

        # Cannot close tab assigned to a DIFFERENT active task
        with pytest.raises(PermissionError):
            await session.close_tab(1, requesting_task_id="t2")

        # Releasing marks completed but keeps tab open
        session.tab_registry.release_task(agent_rec.tab_id, "t1")
        assert agent_rec.state == "completed"
        assert len(session.pages) == 2

        # Explicit close by allowed policy removes agent tab, leaves user tab intact
        await session.close_tab(1, requesting_task_id="t1")
        assert len(session.pages) == 1
    finally:
        await session.close()


async def test_shared_session_reuse_continuity_and_concurrency(tab_url: str):
    seen_contexts: list[str] = []

    class _ProviderA:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            if state.context_summary:
                seen_contexts.append(state.context_summary)
            if observation.url == "about:blank":
                return AgentDecision(thought="Open fixture", action=NavigateAction(url=tab_url))
            return AgentDecision(
                thought="Done",
                action=DoneAction(final_answer=f"Completed {state.objective}"),
            )

    tm = TaskManager(
        decider_factory=_ProviderA,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
    )
    try:
        # Task 1: reuse_active -> 1 tab, kept open after completion
        t1 = await tm.create_and_start_task(objective="Find five gaming laptops under 80000")
        for _ in range(80):
            await asyncio.sleep(0.1)
            if t1.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
                break
        assert t1.status == TaskStatus.COMPLETED
        assert t1.tab_strategy == "reuse_active"
        shared = tm.get_shared_session()
        assert shared is not None and len(shared.pages) == 1

        # Task 2: follow-up inherits context from Task 1 and reuses same tab
        t2 = await tm.create_and_start_task(objective="Now compare their GPUs.")
        for _ in range(80):
            await asyncio.sleep(0.1)
            if t2.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
                break
        assert t2.status == TaskStatus.COMPLETED
        assert t2.parent_task_id == t1.task_id
        assert len(seen_contexts) >= 1
        assert "Find five gaming laptops" in seen_contexts[0]
        assert len(shared.pages) == 1

        # Task 3: explicit new_tab -> creates second tab, keeps both open
        t3 = await tm.create_and_start_task(objective="Open GitHub in a new tab without disturbing my current page.")
        for _ in range(80):
            await asyncio.sleep(0.1)
            if t3.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
                break
        assert t3.status == TaskStatus.COMPLETED
        assert t3.tab_strategy == "new_tab"
        assert len(shared.pages) == 2

        # Concurrent independent tasks use separate tabs without colliding
        c1 = await tm.create_and_start_task(objective="Search Python tutorials in a new tab")
        c2 = await tm.create_and_start_task(objective="Search JS tutorials in a new tab")
        for _ in range(100):
            await asyncio.sleep(0.1)
            if c1.status == TaskStatus.COMPLETED and c2.status == TaskStatus.COMPLETED:
                break
        assert c1.status == TaskStatus.COMPLETED
        assert c2.status == TaskStatus.COMPLETED
        assert c1.assigned_tab_id != c2.assigned_tab_id
        assert len(shared.pages) >= 4
    finally:
        shared = tm.get_shared_session()
        if shared is not None:
            await shared.close()


def test_browser_tabs_api_and_strategy_validation(tab_url: str):
    class _QuickDecider:
        async def decide(self, *, state: TaskState, observation: PageObservation, feedback=None) -> AgentDecision:
            return AgentDecision(thought="Done", action=DoneAction(final_answer="OK"))

    app = create_app()
    app.state.task_manager = TaskManager(
        decider_factory=_QuickDecider,
        session_factory=lambda: BrowserSession(headless=True),
        policy_factory=lambda: PermissionPolicy(allow_localhost=True),
        keep_tabs_open=True,
    )
    with TestClient(app) as client:
        # Invalid tab_strategy rejected with 422
        bad = client.post("/api/tasks", json={"objective": "Open test", "tab_strategy": "invalid_mode"})
        assert bad.status_code == 422

        tabs_empty = client.get("/api/browser/tabs")
        assert tabs_empty.status_code == 200
        assert tabs_empty.json()["tabs"] == []
