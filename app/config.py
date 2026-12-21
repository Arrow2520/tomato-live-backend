"""Environment-based application configuration."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_INSECURE_JWT_SECRET = "dev-insecure-jwt-secret-change-me"
DEFAULT_INSECURE_WEBHOOK_SECRET = "dev-insecure-webhook-secret-change-me"

_DISALLOWED_PROD_JWT_SECRETS = frozenset(
    {
        "",
        DEFAULT_INSECURE_JWT_SECRET,
        "change-me-in-production-use-a-long-random-secret",
        "super_secret",
        "secret",
        "changeme",
    }
)
_DISALLOWED_PROD_WEBHOOK_SECRETS = frozenset(
    {
        "",
        DEFAULT_INSECURE_WEBHOOK_SECRET,
        "change-me-in-production",
        "secret",
        "changeme",
    }
)
_ALLOWED_JWT_ALGORITHMS = frozenset({"HS256"})
_MIN_PROD_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    """Typed application settings loaded from environment variables.

    Precedence (highest to lowest):
      1. Explicit constructor kwargs (used in tests)
      2. Process environment variables
      3. Local `.env` file
      4. Field defaults below
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application metadata & runtime mode
    app_name: str = "Tomato Live API"
    app_version: str = "0.2.0"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    debug: bool = False

    # Backing services
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"

    # Authentication
    jwt_secret: str = DEFAULT_INSECURE_JWT_SECRET
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = Field(default=60, gt=0)

    # Evaluation endpoints (disabled by default)
    enable_eval_endpoints: bool = False

    # Payment webhook verification (implemented in a later phase)
    payment_webhook_secret: str = DEFAULT_INSECURE_WEBHOOK_SECRET
    payment_webhook_tolerance_seconds: int = Field(default=300, gt=0)

    # Dispatch rules
    dispatch_radius_km: float = Field(default=5.0, gt=0)
    offer_expiry_seconds: int = Field(default=30, gt=0)
    rider_offline_timeout_seconds: int = Field(default=60, gt=0)

    # Groq LLM configuration (optional)
    groq_api_key: str | None = None
    groq_model: str = "llama-3.3-70b-versatile"

    @field_validator("groq_api_key", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("jwt_algorithm")
    @classmethod
    def _validate_jwt_algorithm(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _ALLOWED_JWT_ALGORITHMS:
            allowed = ", ".join(sorted(_ALLOWED_JWT_ALGORITHMS))
            raise ValueError(f"Unsupported JWT algorithm; expected one of: {allowed}.")
        return normalized

    @model_validator(mode="after")
    def _validate_production_secrets(self) -> "Settings":
        if self.app_env == "production":
            stripped_jwt = self.jwt_secret.strip()
            if (
                stripped_jwt.lower() in _DISALLOWED_PROD_JWT_SECRETS
                or len(stripped_jwt) < _MIN_PROD_JWT_SECRET_LENGTH
            ):
                raise ValueError(
                    "JWT_SECRET must be set to a strong unique secret "
                    f"(at least {_MIN_PROD_JWT_SECRET_LENGTH} characters) in production."
                )
            if self.payment_webhook_secret.strip().lower() in _DISALLOWED_PROD_WEBHOOK_SECRETS:
                raise ValueError(
                    "PAYMENT_WEBHOOK_SECRET must be set to a non-default secret in production."
                )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
