"""Shared response schemas for errors and health checks."""

from typing import Literal

from pydantic import BaseModel


class ErrorDetail(BaseModel):
    """Inner payload of the standard API error envelope."""

    code: str
    message: str


class ErrorResponse(BaseModel):
    """Standard error response structure used across all API endpoints."""

    error: ErrorDetail


class HealthResponse(BaseModel):
    """Liveness probe response."""

    status: Literal["ok"] = "ok"


class DependencyStatus(BaseModel):
    """Health status for an individual backing service."""

    status: Literal["ok", "unavailable"]


class ReadinessResponse(BaseModel):
    """Readiness probe response when all required dependencies are healthy."""

    status: Literal["ready"] = "ready"
    checks: dict[str, DependencyStatus]
