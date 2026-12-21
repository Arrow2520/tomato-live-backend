"""Argon2 password hashing and HS256 JWT encoding/decoding utilities."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from jwt import ExpiredSignatureError, InvalidTokenError

from app.config import Settings
from app.core.exceptions import AppError
from app.models.user import UserRole

BEARER_WWW_AUTHENTICATE = {"WWW-Authenticate": "Bearer"}

_password_hasher = PasswordHasher()


@dataclass(frozen=True, slots=True)
class TokenPayload:
    """Validated JWT claims extracted from a bearer access token."""

    subject: UUID
    role: UserRole
    issued_at: datetime
    expires_at: datetime


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2 hash."""
    try:
        return _password_hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False


def create_access_token(
    *,
    user_id: UUID,
    role: UserRole,
    settings: Settings,
    now: datetime | None = None,
) -> str:
    """Create a signed JWT containing sub, role, iat, and exp claims."""
    issued_at = now or datetime.now(tz=UTC)
    expires_at = issued_at + timedelta(minutes=settings.jwt_access_token_expire_minutes)
    payload = {
        "sub": str(user_id),
        "role": role.value,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str, settings: Settings) -> TokenPayload:
    """Verify signature, algorithm, expiry, and required claims of an access token."""
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "role", "iat", "exp"]},
        )
    except ExpiredSignatureError as exc:
        raise AppError(
            status_code=401,
            code="TOKEN_EXPIRED",
            message="Authentication token has expired.",
            headers=BEARER_WWW_AUTHENTICATE,
        ) from exc
    except InvalidTokenError as exc:
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Invalid authentication token.",
            headers=BEARER_WWW_AUTHENTICATE,
        ) from exc

    raw_sub = claims.get("sub")
    raw_role = claims.get("role")
    raw_iat = claims.get("iat")
    raw_exp = claims.get("exp")

    if not isinstance(raw_sub, str) or not isinstance(raw_role, str):
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Invalid authentication token claims.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    try:
        subject = UUID(raw_sub)
        role = UserRole(raw_role)
    except ValueError as exc:
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Invalid authentication token claims.",
            headers=BEARER_WWW_AUTHENTICATE,
        ) from exc

    if not isinstance(raw_iat, int | float) or not isinstance(raw_exp, int | float):
        raise AppError(
            status_code=401,
            code="INVALID_TOKEN",
            message="Invalid authentication token timestamps.",
            headers=BEARER_WWW_AUTHENTICATE,
        )

    return TokenPayload(
        subject=subject,
        role=role,
        issued_at=datetime.fromtimestamp(raw_iat, tz=UTC),
        expires_at=datetime.fromtimestamp(raw_exp, tz=UTC),
    )
