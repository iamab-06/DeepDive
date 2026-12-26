from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    QUEUED = "queued"
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_USER = "awaiting_user"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_TASK_STATUSES: frozenset[TaskStatus] = frozenset({
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
})

VALID_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.RUNNING: frozenset({
        TaskStatus.PAUSED,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.AWAITING_USER,
        TaskStatus.INTERRUPTED,
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.PAUSED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.AWAITING_APPROVAL: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.AWAITING_USER: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.INTERRUPTED: frozenset({TaskStatus.RUNNING, TaskStatus.CANCELLED, TaskStatus.FAILED}),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


class StepTimings(BaseModel):
    observe_ms: float = 0.0
    overlay_ms: float = 0.0
    screenshot_ms: float = 0.0
    decide_ms: float = 0.0
    execute_ms: float = 0.0
    verify_ms: float = 0.0


class StepRecord(BaseModel):
    step_number: int
    url_before: str = ""
    url_after: str = ""
    thought: str = ""
    action: dict[str, Any] = Field(default_factory=dict)
    permission_category: str = ""
    permission_status: str = ""
    permission_rule: str = ""
    permission_reason: str = ""
    execution_success: bool | None = None
    execution_detail: str = ""
    error: str | None = None
    transition_occurred: bool | None = None
    verified: bool | None = None
    verification_note: str = ""
    delta_summary: str = ""
    failure_kind: str = ""
    objective_check_note: str = ""
    timings: StepTimings = Field(default_factory=StepTimings)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SideEffectStatus(str, Enum):
    PREPARED = "prepared"
    DISPATCHED = "dispatched"
    CONFIRMED = "confirmed"
    UNCERTAIN = "uncertain"
    FAILED = "failed"


class SideEffectRecord(BaseModel):
    """Durable at-most-once ledger entry for external side-effect actions."""

    step_number: int
    action_name: str
    target_label: str = ""
    page_url: str = ""
    payload_hash: str
    status: SideEffectStatus = SideEffectStatus.PREPARED
    confirmation_evidence: str = ""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PendingApproval(BaseModel):
    token_id: str
    action: dict[str, Any]
    reason: str
    rule_id: str
    payload_hash: str
    page_url: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class TaskMetrics(BaseModel):
    total_steps: int = 0
    total_model_calls: int = 0
    total_browser_actions: int = 0
    total_retries: int = 0
    total_observe_ms: float = 0.0
    total_overlay_ms: float = 0.0
    total_screenshot_ms: float = 0.0
    total_screenshots: int = 0
    reused_observations: int = 0
    total_decide_ms: float = 0.0
    total_execute_ms: float = 0.0
    total_duration_ms: float = 0.0
    total_tokens: int = 0


class TaskState(BaseModel):
    task_id: str
    objective: str
    objective_spec: dict[str, Any] | None = None
    tab_strategy: str = "reuse_active"
    assigned_tab_id: str | None = None
    parent_task_id: str | None = None
    context_summary: str | None = None
    status: TaskStatus = TaskStatus.PENDING
    current_url: str = ""
    history: list[StepRecord] = Field(default_factory=list)
    metrics: TaskMetrics = Field(default_factory=TaskMetrics)
    pending_approval: PendingApproval | None = None
    pending_user_question: str | None = None
    final_answer: str | None = None
    extracted_items: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None
    max_steps: int = Field(default=15, ge=1, le=100)
    max_consecutive_failures: int = Field(default=3, ge=1, le=10)
    consecutive_failures: int = 0
    recent_action_signatures: list[str] = Field(default_factory=list)
    executed_side_effects: list[SideEffectRecord] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def touch(self) -> None:
        self.updated_at = datetime.now(timezone.utc)

    def can_transition(self, target: TaskStatus) -> bool:
        if self.status == target:
            return True
        return target in VALID_TRANSITIONS.get(self.status, frozenset())

    def transition_to(self, target: TaskStatus) -> None:
        if not self.can_transition(target):
            raise ValueError(f"Invalid task state transition: {self.status.value} -> {target.value}")
        self.status = target
        self.touch()
