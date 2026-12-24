# Learning Notes

## 0. Process Separation & Trust Boundaries
- Frontend (browser UI), Backend (local Python server), and Extension (browser privileged context) run in separate sandboxes.
- Keeping secrets and policy enforcement inside the backend prevents untrusted webpages or frontend bundles from leaking API keys or bypassing checks.

## 1. FastAPI, Pydantic, and Async Python
- **FastAPI** builds HTTP APIs with automatic OpenAPI docs (`/docs`) and type-driven request validation.
- **Pydantic** enforces strict schemas at runtime: invalid inputs fail fast with HTTP `422 Unprocessable Entity` before hitting business logic.
- **CORS (Cross-Origin Resource Sharing):** Browsers block `http://localhost:5173` from reading responses from `http://127.0.0.1:8000` unless the server explicitly permits that origin via `Access-Control-Allow-Origin`.

## 2. Structured LLM Outputs & Reliability
- Free-form text from an LLM is fragile to parse. Passing a Pydantic schema (`response_schema`) forces Gemini to return valid, typed JSON matching our contract.
- Every LLM call must be bounded with a **timeout**, handle **rate limits / network failures**, and record **latency & token usage** (prompt tokens, output tokens, total tokens).
- Unit tests should **mock** external LLM calls so CI and local tests are fast, deterministic, and free.

## 3. Browser Engine: Set-of-Mark, Playwright, and CDP
- **Why temporary `data-deepdive-id` tags?** Auto-generated CSS classes (e.g. `.css-1x9abc`) break constantly. Stamping visible interactive elements on each observation step (`e1`, `e2`, …) lets the model reference semantic items cleanly and lets `ActionExecutor` strictly validate the ID format (`e<digits>`) to prevent selector injection.
- **Hybrid observation for speed:** Capturing DOM + ARIA labels takes only a few milliseconds, while PNG screenshots add latency and vision tokens. `PageObserver.observe(..., include_screenshot=False)` lets the agent use the fast DOM path when sufficient and request a screenshot only when visual reasoning is needed.
- **CDP attach vs. Managed launch:** `BrowserSession` accepts `cdp_url` so we can later attach to an existing Chrome/Edge/Brave session without rewriting the agent loop — and `close()` deliberately skips killing the user's browser when attached via CDP.

## 4. Permission Engine & Payload-Bound Approvals
- **Why canonical JSON + SHA-256?** A normal JSON dump can change key order (`{"a":1,"b":2}` vs `{"b":2,"a":1}`). Sorting keys with compact separators gives a deterministic digest so changing *any* field (or the page URL) invalidates the approval token.
- **Why single-use tokens?** Without `token.used = True`, a compromised loop could replay a single user approval to click "Send" or "Buy" multiple times.
- **Why `hmac.compare_digest`?** Constant-time comparison avoids timing side-channels when verifying digests.
- **Why exact domain suffix matching?** `"google.com" in host` is vulnerable to `evil-google.com`. Checking `host == domain or host.endswith(f".{domain}")` prevents spoofing.

## 5. Autonomous Agent Loops, Flat Schemas, and Verification
- **Why a flat `ModelStepOutput` schema?** Deeply nested discriminated unions with arbitrary dicts often degrade LLM structured-output reliability (especially on smaller local models). A flat schema converted deterministically into `BrowserAction` unions works reliably on both Gemini and future Ollama models.
- **Why `ActionDecider` protocol?** Decouples the loop from Gemini so swapping in `OllamaActionDecider` or a model router requires zero changes to `AgentLoop`.
- **Why `<input>.value` diff matters in verification:** Typing into a form changes DOM property `.value` without changing `innerText` or the URL. Checking element value maps prevents false "no progress" flags on form-fill steps.
- **Where latency lives:** Currently, `AgentLoop` observes the page both *after* an action (for verification) and *before* the next model call. Reusing `obs_after` as the next step's `obs_before` is an easy next optimization to cut browser observation overhead in half!

## 6. Visual Grounding (Set-of-Mark) & Objective Validation
- **In-page overlay vs. Pillow:** Drawing temporary `position: fixed; pointer-events: none` bounding boxes inside Chromium guarantees exact pixel alignment with `getBoundingClientRect()`, adds zero Python dependencies, and is always cleaned up in a `finally` block before the next action.
- **Stale ID prevention:** Dynamic SPAs mutate the DOM between steps. Stamping `data-deepdive-obs` alongside `data-deepdive-id` lets `ActionExecutor` reject stale element IDs rather than clicking the wrong element.
- **Three distinct verification layers:**
  1. `execution_success` — Playwright ran without error.
  2. `transition_occurred` — URL, input value, dropdown selection, or DOM actually changed.
  3. `objective_check_note` — The result actually satisfies the user's original constraints (date, origin, destination, concrete data).
