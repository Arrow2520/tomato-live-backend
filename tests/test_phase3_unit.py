"""Unit tests for Phase 3 config, money, schemas, request hashing, and webhook signing."""

from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.config import (
    DEFAULT_INSECURE_WEBHOOK_SECRET,
    EVAL_PAYMENT_WEBHOOK_SECRET,
    Settings,
)
from app.core.exceptions import AppError
from app.core.webhook import sign_webhook_payload, verify_webhook_signature
from app.schemas.orders import OrderCreateRequest, parse_money_amount, serialize_money
from app.services.order_service import compute_order_request_hash, validate_idempotency_key

_STRONG_JWT = "x9K2mP7qR4tW8yB1nC5vZ3fH6jL0sD2a"
_STRONG_WEBHOOK = "whsec_prod_unique_secret_value_123456"


def test_production_webhook_secret_eval_compatibility() -> None:
    # Ordinary production deployment must reject the public evaluation secret.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            enable_eval_endpoints=False,
            jwt_secret=_STRONG_JWT,
            payment_webhook_secret=EVAL_PAYMENT_WEBHOOK_SECRET,
        )

    # Evaluation-mode production deployment permits the exact required hackathon test secret.
    eval_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="production",
        enable_eval_endpoints=True,
        jwt_secret=_STRONG_JWT,
        payment_webhook_secret=EVAL_PAYMENT_WEBHOOK_SECRET,
    )
    assert eval_settings.payment_webhook_secret == EVAL_PAYMENT_WEBHOOK_SECRET

    # Default placeholder remains disallowed even when evaluation mode is enabled.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="production",
            enable_eval_endpoints=True,
            jwt_secret=_STRONG_JWT,
            payment_webhook_secret=DEFAULT_INSECURE_WEBHOOK_SECRET,
        )


def test_money_parsing_and_serialization() -> None:
    assert parse_money_amount(500) == Decimal("500.00")
    assert parse_money_amount(500.0) == Decimal("500.00")
    assert parse_money_amount("12.5") == Decimal("12.50")
    assert parse_money_amount(Decimal("99.99")) == Decimal("99.99")

    assert serialize_money(Decimal("500.00")) == 500
    assert isinstance(serialize_money(Decimal("500.00")), int)
    assert serialize_money(Decimal("500.50")) == 500.5
    assert isinstance(serialize_money(Decimal("500.50")), float)

    for bad in (0, -10, "NaN", "Infinity", True, False, "10.123", "abc"):
        with pytest.raises(ValueError):
            parse_money_amount(bad)


def test_order_create_schema_coordinate_rules() -> None:
    restaurant_id = uuid4()

    flat = OrderCreateRequest(
        restaurant_id=restaurant_id,
        total=500,
        delivery_lat=22.5726,
        delivery_lng=88.3639,
    )
    assert flat.resolve_explicit_delivery_coords() == (22.5726, 88.3639)

    nested = OrderCreateRequest.model_validate(
        {
            "restaurant_id": str(restaurant_id),
            "total": "500.00",
            "delivery_location": {"lat": 22.5726, "lng": 88.3639},
        }
    )
    assert nested.resolve_explicit_delivery_coords() == (22.5726, 88.3639)

    # Hash is identical across equivalent money and coordinate representations.
    h1 = compute_order_request_hash(
        restaurant_id=restaurant_id,
        total=flat.total,
        delivery_lat=22.5726,
        delivery_lng=88.3639,
    )
    h2 = compute_order_request_hash(
        restaurant_id=restaurant_id,
        total=nested.total,
        delivery_lat=22.5726,
        delivery_lng=88.3639,
    )
    h3 = compute_order_request_hash(
        restaurant_id=restaurant_id,
        total=Decimal("500.01"),
        delivery_lat=22.5726,
        delivery_lng=88.3639,
    )
    assert h1 == h2
    assert h1 != h3

    # Partial flat coordinates rejected.
    with pytest.raises(ValidationError):
        OrderCreateRequest(restaurant_id=restaurant_id, total=100, delivery_lat=22.5)

    # Conflicting flat + nested coordinates rejected.
    with pytest.raises(ValidationError):
        OrderCreateRequest.model_validate(
            {
                "restaurant_id": str(restaurant_id),
                "total": 100,
                "delivery_lat": 22.5,
                "delivery_lng": 88.3,
                "delivery_location": {"lat": 22.5, "lng": 88.3},
            }
        )


def test_idempotency_key_validation() -> None:
    assert validate_idempotency_key("  key-123  ") == "key-123"
    for bad in (None, "", "   ", "k" * 129):
        with pytest.raises(AppError) as exc_info:
            validate_idempotency_key(bad)
        assert exc_info.value.status_code == 400


def test_webhook_signature_signing_and_strict_verification() -> None:
    body = b'{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"x","amount":500}}'
    now_ts = 1_700_000_000
    header, ts = sign_webhook_payload(body, _STRONG_WEBHOOK, timestamp=now_ts)
    assert ts == now_ts

    verified_ts = verify_webhook_signature(
        body,
        header,
        secret=_STRONG_WEBHOOK,
        tolerance_seconds=300,
        now=now_ts + 120,
    )
    assert verified_ts == now_ts

    # Altered body fails verification.
    with pytest.raises(AppError) as exc_info:
        verify_webhook_signature(
            body + b" ",
            header,
            secret=_STRONG_WEBHOOK,
            tolerance_seconds=300,
            now=now_ts,
        )
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "INVALID_SIGNATURE"

    # Expired (past) and future timestamps outside tolerance fail.
    for test_now in (now_ts + 301, now_ts - 301):
        with pytest.raises(AppError) as exc_info:
            verify_webhook_signature(
                body,
                header,
                secret=_STRONG_WEBHOOK,
                tolerance_seconds=300,
                now=test_now,
            )
        assert exc_info.value.code == "SIGNATURE_TIMESTAMP_OUT_OF_RANGE"

    # Missing, malformed, duplicate, uppercase, and wrong-length signatures fail.
    for bad_header in (
        None,
        "",
        "v1=" + "a" * 64,
        f"t={now_ts}",
        f"t={now_ts},t={now_ts},v1=" + "a" * 64,
        f"t=+{now_ts},v1=" + "a" * 64,
        f"t={now_ts},v1=" + "A" * 64,
        f"t={now_ts},v1=deadbeef",
        f"t={now_ts},v1=" + "a" * 64 + ",foo=bar",
    ):
        with pytest.raises(AppError) as exc_info:
            verify_webhook_signature(
                body,
                bad_header,
                secret=_STRONG_WEBHOOK,
                tolerance_seconds=300,
                now=now_ts,
            )
        assert exc_info.value.status_code == 401


async def test_openapi_exposes_phase3_routes(client: httpx.AsyncClient) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    for path in (
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/payments/webhook",
    ):
        assert path in paths
