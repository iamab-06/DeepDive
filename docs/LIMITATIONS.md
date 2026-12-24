# Known Limitations

1. **In-Memory State Only**: Tasks, WebSocket history, and approval tokens are stored in memory inside `TaskManager` and `ApprovalStore`. Restarting the backend clears active and historical tasks (PostgreSQL persistence is planned).
2. **Anti-Bot & Captcha Protections**: Public websites (such as Google Search `/sorry` or Google Flights `"Oops, something went wrong"`) may block or throttle automated sessions even over CDP. DEEPDIVE does not bypass CAPTCHAs; it pauses or fails safely when blocked.
3. **Gemini API Rate Limits & Latency**: Free-tier Gemini keys frequently hit `429 RESOURCE_EXHAUSTED`, `503 UNAVAILABLE`, or `504 DEADLINE_EXCEEDED`. `GeminiActionDecider` retries and falls back to `GEMINI_FALLBACK_MODEL`, which increases step latency.
4. **Complex Canvas Geometry Precision**: In VPVE live evaluations on Kleki, freehand mouse-dragged squares can occasionally resemble rectangles to the vision verifier, or thin strokes can yield low pixel deltas (`pixel_delta` threshold rejections).
5. **Single-Host Loopback CDP**: By design, CDP mode only connects to loopback addresses (`127.0.0.1`, `localhost`, `::1`) and requires the user to start an authorized debugging browser (`start_authorized_browser.ps1`).
