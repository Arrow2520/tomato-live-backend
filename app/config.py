"""Environment-based application configuration."""

import math
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_INSECURE_JWT_SECRET = "dev-insecure-jwt-secret-change-me"
DEFAULT_INSECURE_WEBHOOK_SECRET = "dev-insecure-webhook-secret-change-me"
EVAL_PAYMENT_WEBHOOK_SECRET = "whsec_aiopen_r2_test"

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
        EVAL_PAYMENT_WEBHOOK_SECRET.lower(),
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
    app_version: str = "0.6.0"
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
    offer_retry_cooldown_seconds: int = Field(default=60, ge=0)
    dispatch_worker_concurrency: int = Field(default=8, gt=0)
    dispatch_poll_interval_seconds: float = Field(default=0.25, gt=0)
    dispatch_lease_seconds: int = Field(default=15, gt=0)
    dispatch_no_rider_retry_seconds: float = Field(default=2.0, gt=0)
    dispatch_error_backoff_seconds: float = Field(default=2.0, gt=0)

    # Live tracking & ETA estimation
    eta_average_speed_kmh: float = Field(default=20.0, gt=0)
    eta_road_distance_factor: float = Field(default=1.3, ge=1.0)
    eta_pickup_buffer_seconds: int = Field(default=120, ge=0)
    sse_heartbeat_seconds: float = Field(default=15.0, gt=0)
    tracking_reconcile_interval_seconds: float = Field(default=5.0, gt=0)

    # Groq LLM configuration (optional)
    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-20b"
    groq_timeout_seconds: float = Field(default=10.0, gt=0)
    groq_max_completion_tokens: int = Field(default=1024, gt=0, le=8192)
    groq_max_retries: int = Field(default=0, ge=0, le=3)

    # Support delay classification thresholds (seconds)
    support_preparation_delay_seconds: int = Field(default=1200, gt=0)
    support_dispatch_delay_seconds: int = Field(default=120, gt=0)
    support_restaurant_acceptance_delay_seconds: int = Field(default=300, gt=0)

    # Distributed Redis rate limiting (per minute)
    enable_rate_limiting: bool = True
    auth_requests_per_minute: int = Field(default=60, gt=0)
    order_creation_requests_per_minute: int = Field(default=120, gt=0)
    rider_location_requests_per_minute: int = Field(default=120, gt=0)
    support_requests_per_minute: int = Field(default=30, gt=0)

    @field_validator("groq_api_key", mode="before")
    @classmethod
    def _empty_string_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "eta_average_speed_kmh",
        "eta_road_distance_factor",
        "sse_heartbeat_seconds",
        "tracking_reconcile_interval_seconds",
        "groq_timeout_seconds",
    )
    @classmethod
    def _ensure_finite_float(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Configuration value must be finite.")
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
            stripped_webhook = self.payment_webhook_secret.strip()
            allowed_eval_secret = (
                self.enable_eval_endpoints and stripped_webhook == EVAL_PAYMENT_WEBHOOK_SECRET
            )
            if (
                not allowed_eval_secret
                and stripped_webhook.lower() in _DISALLOWED_PROD_WEBHOOK_SECRETS
            ):
                raise ValueError(
                    "PAYMENT_WEBHOOK_SECRET must be set to a non-default secret in production "
                    "(the public evaluation secret is permitted only when "
                    "ENABLE_EVAL_ENDPOINTS=true)."
                )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
