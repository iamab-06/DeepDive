from datetime import datetime, timezone
from enum import Enum
from pydantic import BaseModel, Field


class PermissionCategory(str, Enum):
    A_READ_ONLY = "A"
    B_SENSITIVE = "B"
    C_PROHIBITED = "C"


class PermissionDecisionStatus(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    BLOCK = "block"


class PermissionPolicy(BaseModel):
    """Deterministic security policy evaluated independently of any LLM."""

    allow_localhost: bool = False
    allow_password_entry: bool = False
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(
        default_factory=lambda: [
            "metadata.google.internal",
            "169.254.169.254",
        ]
    )
    sensitive_element_keywords: list[str] = Field(
        default_factory=lambda: [
            "send",
            "submit",
            "publish",
            "post",
            "purchase",
            "buy now",
            "buy",
            "pay",
            "checkout",
            "confirm",
            "book now",
            "reserve",
            "place order",
            "delete",
            "remove account",
            "transfer",
            "apply now",
            "apply",
        ]
    )
    prohibited_key_combos: list[str] = Field(
        default_factory=lambda: [
            "control+shift+i",
            "control+shift+j",
            "f12",
            "alt+f4",
        ]
    )
    approval_ttl_seconds: int = Field(default=300, ge=10, le=3600)


class PermissionDecision(BaseModel):
    status: PermissionDecisionStatus
    category: PermissionCategory
    rule_id: str
    reason: str
    payload_hash: str
    action_name: str
    matched_keyword: str | None = None
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApprovalToken(BaseModel):
    token_id: str
    task_id: str
    payload_hash: str
    action_summary: str
    created_at: datetime
    expires_at: datetime
    used: bool = False


class PermissionAuditEntry(BaseModel):
    task_id: str | None
    action_name: str
    category: PermissionCategory
    status: PermissionDecisionStatus
    rule_id: str
    reason: str
    payload_hash: str
    page_url: str | None = None
    evaluated_at: datetime
