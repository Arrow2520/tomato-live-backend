"""Environment-based application configuration."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application metadata & runtime mode
    app_name: str = "Tomato Live API"
    app_version: str = "0.1.0"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    debug: bool = False

    # Backing services
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"

    # Authentication (implemented in a later phase)
    jwt_secret: str = "dev-insecure-jwt-secret-change-me"
    jwt_access_token_expire_minutes: int = Field(default=60, gt=0)

    # Evaluation endpoints (disabled by default)
    enable_eval_endpoints: bool = False

    # Payment webhook verification (implemented in a later phase)
    payment_webhook_secret: str = "dev-insecure-webhook-secret-change-me"
    payment_webhook_tolerance_seconds: int = Field(default=300, gt=0)

    # Dispatch rules
    dispatch_radius_km: float = Field(default=5.0, gt=0)
    offer_expiry_seconds: int = Field(default=30, gt=0)
    rider_offline_timeout_seconds: int = Field(default=60, gt=0)

    # Groq LLM configuration (optional in Phase 1)
    groq_api_key: str | None = None
    groq_model: str = "llama-3.3-70b-versatile"

    @field_validator("groq_api_key", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
