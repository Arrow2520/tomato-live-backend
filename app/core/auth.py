"""Reusable FastAPI authentication, RBAC, and ownership dependencies."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.core.security import BEARER_WWW_AUTHENTICATE, decode_access_token
from app.database import get_db_session
from app.models.user import User, UserRole
from app.repositories.user_repository import get_user_by_id

# auto_error=False ensures missing/malformed bearer headers return our standard 401 envelope.
bearer_scheme = HTTPBearer(
    scheme_name="BearerAuth",
    description="JWT access token returned by POST /api/auth/login or POST /api/eval/actors.",
    auto_error=False,
)


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    """Authenticate the bearer JWT and verify the authoritative database user record."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise AppError(
            status_code=401,
            code="NOT_AUTHENTICATED",
            message="Authentication credentials were not provided.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    settings: Settings = request.app.state.settings
    token_payload = decode_access_token(credentials.credentials, settings)

    user = await get_user_by_id(session, token_payload.subject)
    if user is None:
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Authenticated user no longer exists.",
            headers=BEARER_WWW_AUTHENTICATE,
        )
    if not user.is_active:
        raise AppError(
            status_code=401,
            code="USER_INACTIVE",
            message="User account is inactive.",
            headers=BEARER_WWW_AUTHENTICATE,
        )
    if user.role != token_payload.role:
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Authentication token role does not match current user role.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    return user


def require_roles(
    *allowed_roles: UserRole,
) -> Callable[[User], Awaitable[User]]:
    """Build a FastAPI dependency restricting access to the specified user roles."""
    allowed = frozenset(allowed_roles)

    async def _dependency(
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> User:
        if current_user.role not in allowed:
            raise AppError(
                status_code=403,
                code="FORBIDDEN",
                message="You do not have permission to perform this action.",
            )
        return current_user

    return _dependency


def ensure_resource_owner(
    current_user: User,
    resource_owner_id: UUID,
    *,
    allow_admin: bool = True,
) -> None:
    """Verify the authenticated user owns the target resource (or is ADMIN when permitted)."""
    if current_user.id == resource_owner_id:
        return
    if allow_admin and current_user.role == UserRole.ADMIN:
        return
    raise AppError(
        status_code=403,
        code="FORBIDDEN",
        message="You do not have permission to access this resource.",
    )
