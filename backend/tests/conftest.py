import os

# Keep unit/integration tests deterministic even when backend/.env sets BROWSER_MODE=extension.
os.environ.setdefault("BROWSER_MODE", "managed")
