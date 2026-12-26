# LLM Providers (Phase 2 — Multi-Provider Integration)

DEEPDIVE uses the model-independent `ActionDecider` protocol (`backend/app/agent/provider.py`) with **no automatic cross-provider fallback**, keeping benchmarking and failure behaviour strictly isolated.

- **Default / primary provider:** Google Gemini (`LLM_PROVIDER=gemini`)
- **Experimental provider:** Groq / Qwen (`LLM_PROVIDER=groq`, model `qwen/qwen3.8-27b`)
- **No automatic fallback** between Gemini and Groq exists.
- **Not production-ready as a Gemini replacement:** Qwen has demonstrated strict org-level TPM limitations (`1,000 TPM`) on large pages such as full Wikipedia articles.

---

## Provider Selection Flow

```mermaid
flowchart TD
    ENV["backend/.env\nLLM_PROVIDER"] --> CFG["Settings (config.py)"]
    CFG --> FACT["create_action_decider(settings)"]
    FACT -->|"gemini" (default)| GEM["GeminiActionDecider\n(Client Reuse + Semaphore)"]
    FACT -->|"groq"| CHK{"GROQ_API_KEY set?"}
    CHK -->|Yes| GROQ["GroqQwenActionDecider\n(Strict JSON Schema + max_completion_tokens)"]
    CHK -->|No| ERR["Raise ValueError\n(No silent fallback)"]
    FACT -->|Other| ERR
    CFG --> HEALTH["GET /health\nactive_provider, active_model,\nprovider_configured (no keys)"]
    HEALTH --> UI["MV3 Extension Side Panel\nOnline · Provider · Model"]
```

**Explanation:** `TaskManager` calls `create_action_decider(get_settings())` so the backend is the single source of truth for both execution and `/health` status display. The extension side panel renders `Online · <Provider> · <Model>` directly from `/health` without hardcoding model names or reading secrets.

---

## Strict Structured Output Flow (`GroqQwenActionDecider`)

```mermaid
flowchart LR
    PYD["ModelStepOutput\n(30 fields)"] --> COPY["copy.deepcopy()\n(never mutate original)"]
    COPY --> NORM["Enforce Groq Strict Subset:\n• All 30 properties required\n• additionalProperties: false\n• Strip default values\n• Preserve anyOf nullables"]
    NORM --> CALL["chat.completions.create()\nresponse_format: json_schema\nstrict: true\nmax_completion_tokens: 512"]
    CALL --> VAL["ModelStepOutput.model_validate_json()\n→ AgentDecision + BrowserAction"]
```

---

## Required Environment Variables

### Gemini (Default)
```env
LLM_PROVIDER=gemini
GEMINI_API_KEY=<your-key>
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_FALLBACK_MODEL=gemini-3.5-flash-lite
GEMINI_TIMEOUT_SECONDS=20.0
```

### Groq / Qwen (Experimental)
```env
LLM_PROVIDER=groq
GROQ_API_KEY=<your-key>
GROQ_MODEL=qwen/qwen3.8-27b
GROQ_TIMEOUT_SECONDS=20.0
GROQ_MAX_COMPLETION_TOKENS=512
```

- `GROQ_MAX_COMPLETION_TOKENS` is validated by Pydantic (`128 <= value <= 8192`, default `512`).
- Rationale: `512` tokens fits all 30 `ModelStepOutput` JSON fields (~180–350 typical) without inflating output-token reservations on TPM-limited tiers.
- Never commit API keys or `.env`.

---

## Error Handling & Security

- **Client reuse & concurrency:** Reuses a single `groq.Groq` client behind a `threading.Lock` via `asyncio.to_thread()`, bounded by the shared per-event-loop `_get_shared_llm_semaphore(max_concurrent_llm_calls)`.
- **Transient retries:** Bounded exponential backoff honoring `Retry-After` headers for transient `429` / `503` / `504` errors.
- **No blind retries on permanent or oversized errors:**
  - `400` / `401` / `403` authentication or invalid-request errors fail immediately.
  - Single-request TPM rejections (`Request too large ... tokens per minute (TPM)`) fail immediately instead of retrying the identical oversized payload.
  - Explicit `RuntimeError` if a Groq model rejects `image_url` payloads alongside `strict: true` JSON Schema (never silently discards screenshots).
- **Secret redaction:** `_redact_secret()` strips `GROQ_API_KEY` from exception messages before raising; `/health` never returns API keys.

---

## Verified Test & Live Results

| Provider / Check | Type | Result | Notes |
|---|---|---|---|
| **Groq Unit & Error Handling** (`tests/test_groq_provider.py`) | Mocked unit | **8/8 passed** | Schema (30 required, `additionalProperties: false`, nullable `anyOf`), token budget validation, TPM no-retry, `429` retry, `401` no-retry, secret redaction, concurrency cap, invalid/empty/missing/timeout responses, Gemini default regression |
| **Provider Status** (`tests/test_health.py`) | Unit / API | **12/12 passed** | Reports active provider/model for Gemini & Groq without exposing keys |
| **Groq Text-Only Live** (`qwen/qwen3.8-27b`) | Live API | **PASS** (`1.73s`–`1.80s`) | Strict JSON Schema accepted; `1,160` total tokens with `max_completion_tokens=512` on Wikipedia title probe |
| **Groq Vision + Strict JSON Schema** (`tests/test_groq_live_vision.py`) | Opt-in live API | **PASS** (`1.88s`, `2,421` tokens) | 32×32 purple PNG correctly identified and parsed into `DoneAction` (note: images <32×32 px are rejected by Groq) |
| **Live Browser Benchmark (Playwright)** | Live E2E | **Mixed** | Completed nav (`1.84s`) and 6-step workflow (`ALPHA-42`/`BETA-99`/`GAMMA-7`); paused on Category B submit; chose `request_approval` prematurely on canvas click test |
| **Full Backend Suite** (`pytest backend/tests -q`) | Unit + integration | **114 passed, 1 skipped** | Skipped = opt-in `test_groq_live_vision.py`; 1 pre-existing Windows subprocess teardown warning |
| **Extension Tests** (`node extension/tests/sidepanel.test.js`) | Mock DOM/WS | **PASS** | Multi-task dashboard & WS lifecycle |

---

## Known Limitations

- **Experimental status:** Keep `LLM_PROVIDER=gemini` as the default.
- **Groq org TPM cap:** On a `1,000 TPM` Groq limit, large pages such as full Wikipedia articles exceed `1,000` *input* tokens (system prompt ~870 tokens + strict 30-property schema ~800 tokens + page DOM/excerpt). Setting `max_completion_tokens=512` prevents oversized output reservations and wasteful retries, but cannot make a 1,640-token request fit inside a 1,000-TPM org limit.
- **No automatic cross-provider fallback:** Intentionally omitted for isolated benchmarking.
- **Visual grounding behavior:** While Groq accepts `image_url` + strict JSON Schema, `qwen/qwen3.8-27b` is less consistent than Gemini on canvas `click_at` decisions.
