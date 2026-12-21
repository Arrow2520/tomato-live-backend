"""Authentication domain service (customer registration and password login)."""

import anyio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.exceptions import AppError
from app.core.security import (
    BEARER_WWW_AUTHENTICATE,
    create_access_token,
    hash_password,
    verify_password,
)
from app.models.user import User
from app.repositories.user_repository import create_customer_with_profile, get_user_by_email
from app.schemas.auth import TokenResponse


async def register_customer(
    session: AsyncSession,
    *,
    email: str,
    password: str,
) -> User:
    """Register a new CUSTOMER account and profile transactionally."""
    normalized_email = email.strip().lower()
    existing = await get_user_by_email(session, normalized_email)
    if existing is not None:
        raise AppError(
            status_code=409,
            code="EMAIL_ALREADY_EXISTS",
            message="An account with this email already exists.",
        )

    password_hash = await anyio.to_thread.run_sync(hash_password, password)
    try:
        user = await create_customer_with_profile(
            session,
            email=normalized_email,
            password_hash=password_hash,
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(
            status_code=409,
            code="EMAIL_ALREADY_EXISTS",
            message="An account with this email already exists.",
        ) from exc

    await session.refresh(user)
    return user


async def authenticate_user(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    settings: Settings,
) -> TokenResponse:
    """Validate credentials and issue a signed HS256 JWT access token."""
    normalized_email = email.strip().lower()
    user = await get_user_by_email(session, normalized_email)

    if user is None or user.password_hash is None:
        raise AppError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid email or password.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    password_valid = await anyio.to_thread.run_sync(verify_password, password, user.password_hash)
    if not password_valid:
        raise AppError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid email or password.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    if not user.is_active:
        raise AppError(
            status_code=401,
            code="USER_INACTIVE",
            message="User account is inactive.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    access_token = create_access_token(
        user_id=user.id,
        role=user.role,
        settings=settings,
    )
    return TokenResponse(access_token=access_token, token_type="bearer")
