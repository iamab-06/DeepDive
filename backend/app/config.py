from functools import lru_cache
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment variables / backend/.env."""

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "DEEPDIVE AI Backend"
    app_version: str = "0.1.0"

    # Active LLM provider: "gemini" (default) or "groq" (experimental)
    llm_provider: str = "gemini"

    # Gemini settings
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"
    gemini_timeout_seconds: float = 20.0

    # Groq / Qwen settings
    groq_api_key: str = ""
    groq_model: str = "qwen/qwen3.8-27b"
    groq_timeout_seconds: float = 20.0
    # Explicit completion-token budget for Groq strict JSON Schema outputs.
    # 512 tokens comfortably fits all 30 ModelStepOutput fields (~180-350 typical)
    # without inflating output-token reservations on TPM-limited tiers.
    groq_max_completion_tokens: int = Field(default=512, ge=128, le=8192)

    # Agent concurrency settings
    max_concurrent_llm_calls: int = 3
    max_concurrent_tasks: int = 3
    max_retained_tasks: int = 200

    # Browser driver settings:
    # "extension" (MV3 bridge), "managed" (Playwright Chromium), or "cdp"
    browser_mode: str = "managed"
    cdp_url: str = ""
    browser_profile_dir: str = ""
    extension_pairing_token: str = ""
    extension_command_timeout_seconds: float = 20.0

    # PostgreSQL persistence settings
    # Empty database_url disables DB persistence in unit tests.
    database_url: str = ""
    database_pool_size: int = 10
    database_max_overflow: int = 5

    allowed_origins: str = (
        "http://localhost:5173,http://127.0.0.1:5173"
    )

    @property
    def cors_origins(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.allowed_origins.split(",")
            if origin.strip()
        ]

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @property
    def groq_configured(self) -> bool:
        return bool(self.groq_api_key.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()