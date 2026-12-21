"""Unit tests for configuration validation, Argon2 hashing, JWT handling, and schemas."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.core.auth import ensure_resource_owner
from app.core.exceptions import AppError
from app.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.models.user import User, UserRole
from app.schemas.auth import RegisterRequest
from app.schemas.eval import EvalActorsRequest

_STRONG_SECRET = "x9K2mP7qR4tW8yB1nC5vZ3fH6jL0sD2a"


def test_production_rejects_insecure_jwt_secrets() -> None:
    for bad_secret in (
        "",
        "dev-insecure-jwt-secret-change-me",
        "change-me-in-production-use-a-long-random-secret",
        "super_secret",
        "too-short-secret",
    ):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,  # type: ignore[call-arg]
                app_env="production",
                jwt_secret=bad_secret,
                payment_webhook_secret="strong-webhook-secret-for-prod-123",
            )


def test_production_accepts_strong_secrets() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="production",
        jwt_secret=_STRONG_SECRET,
        payment_webhook_secret="strong-webhook-secret-for-prod-123",
    )
    assert settings.jwt_algorithm == "HS256"


def test_unsupported_jwt_algorithm_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            jwt_algorithm="none",
        )


def test_argon2_password_hashing_and_verification() -> None:
    hashed = hash_password("StrongPassword123!")
    assert hashed != "StrongPassword123!"
    assert hashed.startswith("$argon2id$")
    assert verify_password("StrongPassword123!", hashed) is True
    assert verify_password("WrongPassword123!", hashed) is False
    assert verify_password("StrongPassword123!", "not-a-valid-hash") is False


def test_jwt_create_and_decode_roundtrip() -> None:
    settings = Settings(_env_file=None, jwt_secret=_STRONG_SECRET)  # type: ignore[call-arg]
    user_id = uuid4()
    token = create_access_token(user_id=user_id, role=UserRole.RIDER, settings=settings)

    payload = decode_access_token(token, settings)
    assert payload.subject == user_id
    assert payload.role == UserRole.RIDER
    assert payload.expires_at > payload.issued_at


def test_jwt_rejects_expired_token() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jwt_secret=_STRONG_SECRET,
        jwt_access_token_expire_minutes=5,
    )
    past = datetime.now(tz=UTC) - timedelta(hours=1)
    token = create_access_token(
        user_id=uuid4(),
        role=UserRole.CUSTOMER,
        settings=settings,
        now=past,
    )

    with pytest.raises(AppError) as exc_info:
        decode_access_token(token, settings)
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "TOKEN_EXPIRED"
    assert exc_info.value.headers == {"WWW-Authenticate": "Bearer"}


def test_jwt_rejects_wrong_secret_and_malformed_and_missing_claims() -> None:
    settings = Settings(_env_file=None, jwt_secret=_STRONG_SECRET)  # type: ignore[call-arg]
    other_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jwt_secret="different-secret-key-with-length-32plus",
    )
    wrong_sig_token = create_access_token(
        user_id=uuid4(),
        role=UserRole.CUSTOMER,
        settings=other_settings,
    )
    for bad_token in (
        wrong_sig_token,
        "not.a.jwt",
        jwt.encode({"sub": str(uuid4())}, _STRONG_SECRET, algorithm="HS256"),
        jwt.encode(
            {"sub": "not-a-uuid", "role": "CUSTOMER", "iat": 100, "exp": 9999999999},
            _STRONG_SECRET,
            algorithm="HS256",
        ),
        jwt.encode(
            {"sub": str(uuid4()), "role": "SUPERUSER", "iat": 100, "exp": 9999999999},
            _STRONG_SECRET,
            algorithm="HS256",
        ),
    ):
        with pytest.raises(AppError) as exc_info:
            decode_access_token(bad_token, settings)
        assert exc_info.value.status_code == 401
        assert exc_info.value.headers == {"WWW-Authenticate": "Bearer"}


def test_register_request_normalizes_email_and_forbids_role_field() -> None:
    req = RegisterRequest(email="  Customer@Example.COM ", password="StrongPassword123!")
    assert req.email == "customer@example.com"

    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(
            {
                "email": "attacker@example.com",
                "password": "StrongPassword123!",
                "role": "ADMIN",
            }
        )


def test_eval_actors_request_validation() -> None:
    valid = EvalActorsRequest.model_validate(
        {
            "riders": 10,
            "restaurants": 5,
            "customers": 20,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 2,
        }
    )
    assert valid.rider_capacity == 2

    invalid_payloads = [
        {
            "riders": -1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 22.5, "lng": 88.3},
            "rider_capacity": 1,
        },
        {
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 22.5, "lng": 88.3},
            "rider_capacity": 0,
        },
        {
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 86.0, "lng": 88.3},
            "rider_capacity": 1,
        },
        {
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 22.5, "lng": 181.0},
            "rider_capacity": 1,
        },
    ]
    for bad in invalid_payloads:
        with pytest.raises(ValidationError):
            EvalActorsRequest.model_validate(bad)


def test_ensure_resource_owner() -> None:
    owner_id = uuid4()
    other_id = uuid4()
    customer = User(id=owner_id, email="c@example.com", role=UserRole.CUSTOMER, is_active=True)
    admin = User(id=other_id, email="a@example.com", role=UserRole.ADMIN, is_active=True)
    other_customer = User(
        id=other_id, email="o@example.com", role=UserRole.CUSTOMER, is_active=True
    )

    ensure_resource_owner(customer, owner_id)
    ensure_resource_owner(admin, owner_id, allow_admin=True)

    with pytest.raises(AppError) as exc_info:
        ensure_resource_owner(admin, owner_id, allow_admin=False)
    assert exc_info.value.status_code == 403

    with pytest.raises(AppError) as exc_info:
        ensure_resource_owner(other_customer, owner_id)
    assert exc_info.value.status_code == 403
