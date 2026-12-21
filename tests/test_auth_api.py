"""Mock-backed API tests for auth, RBAC, OpenAPI docs, and eval endpoint gating."""

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI

from app.config import Settings
from app.core.auth import require_roles
from app.core.security import create_access_token
from app.database import get_db_session
from app.models.user import User, UserRole


def _override_empty_db(app: FastAPI) -> None:
    async def _fake_session() -> AsyncIterator[AsyncMock]:
        yield AsyncMock()

    app.dependency_overrides[get_db_session] = _fake_session


async def test_docs_expose_auth_and_eval_endpoints(client: httpx.AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    for path in (
        "/api/auth/register",
        "/api/auth/login",
        "/api/auth/me",
        "/api/eval/actors",
    ):
        assert path in schema["paths"]
    assert "BearerAuth" in schema["components"]["securitySchemes"]


async def test_eval_actors_disabled_by_default_returns_404(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    _override_empty_db(app)
    response = await client.post(
        "/api/eval/actors",
        json={
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 2,
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


async def test_me_requires_bearer_token(app: FastAPI, client: httpx.AsyncClient) -> None:
    _override_empty_db(app)
    response = await client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json()["error"]["code"] == "NOT_AUTHENTICATED"


async def test_me_rejects_inactive_user_and_role_mismatch(
    app: FastAPI,
    client: httpx.AsyncClient,
    test_settings: Settings,
) -> None:
    _override_empty_db(app)
    user_id = uuid4()
    token = create_access_token(user_id=user_id, role=UserRole.CUSTOMER, settings=test_settings)

    inactive_user = User(
        id=user_id,
        email="inactive@example.com",
        role=UserRole.CUSTOMER,
        is_active=False,
    )
    with patch("app.core.auth.get_user_by_id", AsyncMock(return_value=inactive_user)):
        response = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json()["error"]["code"] == "USER_INACTIVE"

    role_changed_user = User(
        id=user_id,
        email="changed@example.com",
        role=UserRole.ADMIN,
        is_active=True,
    )
    with patch("app.core.auth.get_user_by_id", AsyncMock(return_value=role_changed_user)):
        response = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


async def test_require_roles_enforces_rbac(
    app: FastAPI,
    client: httpx.AsyncClient,
    test_settings: Settings,
) -> None:
    _override_empty_db(app)

    @app.get("/_test/admin-only")
    async def admin_only(
        user: User = Depends(require_roles(UserRole.ADMIN)),  # noqa: B008
    ) -> dict[str, str]:
        return {"role": user.role.value}

    user_id = uuid4()
    customer = User(id=user_id, email="c@example.com", role=UserRole.CUSTOMER, is_active=True)
    customer_token = create_access_token(
        user_id=user_id,
        role=UserRole.CUSTOMER,
        settings=test_settings,
    )
    with patch("app.core.auth.get_user_by_id", AsyncMock(return_value=customer)):
        forbidden = await client.get(
            "/_test/admin-only",
            headers={"Authorization": f"Bearer {customer_token}"},
        )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "FORBIDDEN"

    admin = User(id=user_id, email="a@example.com", role=UserRole.ADMIN, is_active=True)
    admin_token = create_access_token(user_id=user_id, role=UserRole.ADMIN, settings=test_settings)
    with patch("app.core.auth.get_user_by_id", AsyncMock(return_value=admin)):
        allowed = await client.get(
            "/_test/admin-only",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert allowed.status_code == 200
    assert allowed.json() == {"role": "ADMIN"}


async def test_register_rejects_privileged_role_injection(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    _override_empty_db(app)
    response = await client.post(
        "/api/auth/register",
        json={
            "email": "attacker@example.com",
            "password": "StrongPassword123!",
            "role": "ADMIN",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
