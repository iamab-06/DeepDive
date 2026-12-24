# Permission Engine

The independent Permission Engine (`backend/app/permissions/`) enforces deterministic security rules over every `BrowserAction` before `ActionExecutor` can touch the browser.

## Modules

- `models.py`: `PermissionCategory` (`A`, `B`, `C`), `PermissionDecision`, `ApprovalRequest`, `PermissionContext`
- `url_validator.py`: `validate_url()` for URL scheme and host safety
- `approvals.py`: `ApprovalStore` for SHA-256 payload-bound single-use approval tokens
- `engine.py`: `PermissionEngine` deterministic classifier

---

## Category A / B / C Classification

| Category | Meaning | Examples |
|---|---|---|
| **Category A** | Safe, read-only, or non-destructive navigation/interaction; allowed automatically | `navigate` (to validated `http`/`https` URLs), `scroll`, `wait`, `extract`, `click` / `type` / `select` on non-sensitive controls, `set_range`, `adjust_slider`, `click_at` / `drag_between` / `move_mouse` on non-sensitive targets, `new_tab`, `switch_tab`, `done`, `fail`, `ask_user` |
| **Category B** | Sensitive or state-mutating actions; pauses execution and requires explicit user approval | `request_approval`, clicking/submitting controls matching sensitive keywords (`send`, `submit`, `purchase`, `buy`, `pay`, `checkout`, `delete`, `remove`, `publish`, `confirm order`), `close_tab`, or `coordinate_sensitive_target` hits on `click_at` / `drag_between` |
| **Category C** | Prohibited actions; unconditionally blocked | Dangerous URL schemes (`javascript:`, `data:`, `file:`, `vbscript:`, `chrome://`, `about:srcdoc`, etc.), invalid/malformed actions |

> **Configurable Password Entry**: `PermissionEngine` exposes `allow_password_entry` (default `True` so user-requested login flows can fill credentials when instructed, or set `False` to require Category B approval on password fields).

---

## SHA-256 Payload-Bound Approval Tokens (`ApprovalStore`)

When `PermissionEngine` returns `REQUIRE_APPROVAL`:
1. The exact `BrowserAction` payload is canonically serialized (`json.dumps(..., sort_keys=True)`) and hashed with **SHA-256** (`payload_hash`).
2. `ApprovalStore` issues a single-use `ApprovalRequest` with a cryptographic `token` and expiration (`ttl_seconds`).
3. When the user approves via `POST /api/tasks/{task_id}/approve`, `ApprovalStore.verify_and_consume()` verifies:
   - The token exists, has not expired, and has not already been consumed.
   - Re-hashing the action to execute matches `payload_hash` using `hmac.compare_digest` (constant-time comparison).
4. Any modification to the action type, target element, URL, coordinates, or text invalidates the approval token.
