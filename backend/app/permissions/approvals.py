import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from app.browser.actions import BrowserAction
from app.permissions.models import ApprovalToken


def canonicalize_payload(action: BrowserAction | dict[str, Any], page_url: str | None = None) -> str:
    """Produce a deterministic JSON string for hashing."""
    action_data = action.model_dump(mode="json") if isinstance(action, BrowserAction.__args__[0]) or hasattr(action, "model_dump") else dict(action)
    envelope = {
        "action": action_data,
        "page_url": page_url or "",
    }
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_action_hash(action: BrowserAction | dict[str, Any], page_url: str | None = None) -> str:
    """Compute SHA-256 hex digest bound to the exact action, parameters, and page URL."""
    canonical = canonicalize_payload(action, page_url)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalStore:
    """Issues and verifies expiring, single-use, SHA-256 payload-bound approval tokens."""

    def __init__(self, default_ttl_seconds: int = 300) -> None:
        self._default_ttl_seconds = default_ttl_seconds
        self._tokens: dict[str, ApprovalToken] = {}

    def issue(
        self,
        *,
        task_id: str,
        action: BrowserAction | dict[str, Any],
        action_summary: str,
        page_url: str | None = None,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> ApprovalToken:
        created = now or datetime.now(timezone.utc)
        ttl = ttl_seconds if ttl_seconds is not None else self._default_ttl_seconds
        token = ApprovalToken(
            token_id=secrets.token_urlsafe(24),
            task_id=task_id,
            payload_hash=compute_action_hash(action, page_url),
            action_summary=action_summary,
            created_at=created,
            expires_at=created + timedelta(seconds=ttl),
            used=False,
        )
        self._tokens[token.token_id] = token
        return token

    def verify_and_consume(
        self,
        *,
        token_id: str,
        task_id: str | None,
        expected_payload_hash: str,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Verify that token exists, matches task_id & exact payload hash, is unexpired and unused.

        Consumes the token on success so approvals cannot be replayed.
        """
        token = self._tokens.get(token_id)
        if token is None:
            return False, "Approval token not found or invalid."

        if token.used:
            return False, "Approval token has already been used."

        current = now or datetime.now(timezone.utc)
        if current > token.expires_at:
            return False, "Approval token has expired."

        if task_id is not None and token.task_id != task_id:
            return False, "Approval token does not belong to this task."

        if not hmac.compare_digest(token.payload_hash, expected_payload_hash):
            return False, "Action or parameters changed after approval. Re-approval required."

        token.used = True
        return True, "Approval verified and consumed."
