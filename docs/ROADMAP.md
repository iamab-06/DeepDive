# Roadmap

Planned milestones beyond the current implementation:

1. **PostgreSQL Persistence & Audit History**
   - Implement the schema in [`DATABASE_DESIGN.md`](DATABASE_DESIGN.md) using `SQLAlchemy` + `Alembic` so task history, step timelines, and approval audit logs survive backend restarts.
2. **Local / Pluggable Model Providers**
   - Extend `GeminiActionDecider` behind a clean model-router interface to support local VLMs (e.g., Ollama / vLLM) alongside Gemini.
3. **Enhanced Multi-Tab Parallel Research**
   - Expand `multi_tab` orchestration so comparison tasks (e.g., comparing prices across 3+ sites) can run parallel sub-observers and aggregate structured tables.
4. **Improved Canvas Tool & Color Switching in VPVE**
   - Extend `VisualTaskRunner` with explicit brush/color/shape-tool selection awareness and higher-precision aspect-ratio validation.
5. **User Profile & Vault Integration**
   - Optional encrypted local autofill profile for repetitive job/form applications without exposing raw credentials to the LLM prompt.
