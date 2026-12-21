"""Tests for centralized exception handling and standard error envelope."""

import httpx
from fastapi import FastAPI
from pydantic import BaseModel

from app.core.exceptions import AppError


def _assert_error_envelope(response: httpx.Response, *, status_code: int, code: str) -> str:
    assert response.status_code == status_code
    body = response.json()
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str)
    assert len(body["error"]["message"]) > 0
    return body["error"]["message"]


async def test_not_found_uses_error_envelope(client: httpx.AsyncClient) -> None:
    response = await client.get("/does-not-exist")
    _assert_error_envelope(response, status_code=404, code="NOT_FOUND")


async def test_method_not_allowed_uses_error_envelope(client: httpx.AsyncClient) -> None:
    response = await client.post("/health")
    _assert_error_envelope(response, status_code=405, code="METHOD_NOT_ALLOWED")


async def test_validation_error_uses_error_envelope(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    class SamplePayload(BaseModel):
        quantity: int

    @app.post("/_test/validate")
    async def validate_route(payload: SamplePayload) -> dict[str, int]:
        return {"quantity": payload.quantity}

    response = await client.post("/_test/validate", json={"quantity": "not-a-number"})
    message = _assert_error_envelope(response, status_code=422, code="VALIDATION_ERROR")
    assert "quantity" in message


async def test_app_error_uses_error_envelope(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    @app.get("/_test/app-error")
    async def app_error_route() -> None:
        raise AppError(
            status_code=409,
            code="ORDER_CONFLICT",
            message="Order cannot be modified in its current state.",
        )

    response = await client.get("/_test/app-error")
    message = _assert_error_envelope(response, status_code=409, code="ORDER_CONFLICT")
    assert message == "Order cannot be modified in its current state."


async def test_unhandled_exception_returns_safe_500(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    @app.get("/_test/boom")
    async def boom_route() -> None:
        raise RuntimeError("sensitive internal detail")

    response = await client.get("/_test/boom")
    message = _assert_error_envelope(response, status_code=500, code="INTERNAL_SERVER_ERROR")
    assert "sensitive internal detail" not in message
