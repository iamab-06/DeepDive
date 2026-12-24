# Security Architecture

DEEPDIVE is designed around the principle that **an LLM must never hold unrestricted browser execution privileges**.

## Core Security Invariants

1. **No Arbitrary Code Execution**: Gemini only outputs validated `BrowserAction` Pydantic schemas. It cannot generate or run Python, shell commands, or arbitrary `page.evaluate()` JavaScript.
2. **Independent Deterministic Permission Engine**: `PermissionEngine` runs in Python outside the LLM prompt. Even if a webpage contains prompt-injection text instructing Gemini to click "Send", "Delete", or navigate to `javascript:...`, `PermissionEngine` evaluates the resulting action deterministically.
3. **SHA-256 Payload-Bound Approvals**: Sensitive actions (Category B) require explicit human confirmation bound to the exact SHA-256 hash of the action payload (`ApprovalStore`). Tokens are single-use and time-limited.
4. **URL & Scheme Validation (`url_validator.py`)**: Blocks `javascript:`, `data:`, `file:`, `vbscript:`, `blob:`, and internal browser schemes (`chrome://`, `edge://`, `brave://`) from agent `navigate` actions.
5. **Loopback-Only CDP Validation (`validate_cdp_url`)**: CDP connections only accept `http://` or `https://` endpoints on loopback hosts (`127.0.0.1`, `localhost`, `::1`). DEEPDIVE never silently attaches to the user's default browser profile; `start_authorized_browser.ps1` launches a separate `browser_profile` directory.
6. **Backend-Only Secrets**: `GEMINI_API_KEY` is loaded strictly on the backend from `backend/.env` via `Settings` and is never sent to the frontend, browser extension, or Gemini prompts.
7. **Task-Bound Tab Isolation**: Each task executes strictly against its assigned `TaskBrowserContext` (`Page` + per-tab lock), preventing cross-tab action leakage.
8. **Credential & Profile Exclusion**: `.gitignore` excludes `.env`, `browser_profile/`, `*cookies*.json`, `*storage_state*.json`, and `scratch/` outputs.

---

## Threat Mitigations

| Threat | Mitigation |
|---|---|
| **Prompt injection on webpage** | Deterministic `PermissionEngine` + `ObjectiveValidator` independently gate Category B/C actions and constraint drift |
| **Stale / swapped DOM element** | `observation_id` (`data-deepdive-obs`) verified before click/type; rejected if DOM changed |
| **Remote CDP hijacking** | `validate_cdp_url()` rejects non-loopback hosts |
| **Replay / tampered approval** | Single-use expiring tokens + `hmac.compare_digest` on SHA-256 action payload hash |
| **Runaway loops** | Loop detector (3 identical no-progress steps), consecutive failure cap, and `max_steps` |
