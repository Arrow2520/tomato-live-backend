"""HMAC-SHA256 webhook signing and strict verification helpers."""

import hashlib
import hmac
import time

from app.core.exceptions import AppError

SIGNATURE_HEADER = "X-Signature"
_EXPECTED_HEX_DIGEST_LENGTH = 64
_HEX_LOWER_CHARS = frozenset("0123456789abcdef")


def compute_payload_hash(raw_body: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of raw webhook payload bytes."""
    return hashlib.sha256(raw_body).hexdigest()


def sign_webhook_payload(
    raw_body: bytes,
    secret: str,
    *,
    timestamp: int | None = None,
) -> tuple[str, int]:
    """Sign raw webhook bytes and return `(X-Signature header value, unix timestamp)`.

    Reusable by automated tests and the future load simulator.
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed_message = f"{ts}.".encode("ascii") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}", ts


def _parse_signature_header(header_value: str | None) -> tuple[int, str]:
    if not header_value or not header_value.strip():
        raise AppError(
            status_code=401,
            code="MISSING_SIGNATURE",
            message="Missing X-Signature header.",
        )

    parsed: dict[str, str] = {}
    for part in header_value.split(","):
        segment = part.strip()
        if not segment or segment.count("=") != 1:
            raise AppError(
                status_code=401,
                code="INVALID_SIGNATURE",
                message="Malformed X-Signature header.",
            )
        key, value = (item.strip() for item in segment.split("=", 1))
        if key not in {"t", "v1"}:
            raise AppError(
                status_code=401,
                code="INVALID_SIGNATURE",
                message="Unsupported field in X-Signature header.",
            )
        if key in parsed:
            raise AppError(
                status_code=401,
                code="INVALID_SIGNATURE",
                message="Duplicate field in X-Signature header.",
            )
        if not value:
            raise AppError(
                status_code=401,
                code="INVALID_SIGNATURE",
                message="Empty field in X-Signature header.",
            )
        parsed[key] = value

    if "t" not in parsed or "v1" not in parsed:
        raise AppError(
            status_code=401,
            code="INVALID_SIGNATURE",
            message="X-Signature header must include both t and v1 fields.",
        )

    raw_ts = parsed["t"]
    if not raw_ts.isascii() or not raw_ts.isdigit():
        raise AppError(
            status_code=401,
            code="INVALID_SIGNATURE",
            message="Invalid timestamp in X-Signature header.",
        )

    sig = parsed["v1"]
    if len(sig) != _EXPECTED_HEX_DIGEST_LENGTH or not all(ch in _HEX_LOWER_CHARS for ch in sig):
        raise AppError(
            status_code=401,
            code="INVALID_SIGNATURE",
            message="Malformed signature digest in X-Signature header.",
        )

    return int(raw_ts), sig


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    *,
    secret: str,
    tolerance_seconds: int,
    now: int | None = None,
) -> int:
    """Strictly verify X-Signature format, timestamp freshness, and HMAC-SHA256 digest.

    Returns the verified integer unix timestamp on success.
    """
    timestamp, provided_sig = _parse_signature_header(signature_header)
    current_ts = int(time.time()) if now is None else int(now)

    if abs(current_ts - timestamp) > tolerance_seconds:
        raise AppError(
            status_code=401,
            code="SIGNATURE_TIMESTAMP_OUT_OF_RANGE",
            message="Webhook signature timestamp is outside the allowed tolerance window.",
        )

    signed_message = f"{timestamp}.".encode("ascii") + raw_body
    expected_sig = hmac.new(secret.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AppError(
            status_code=401,
            code="INVALID_SIGNATURE",
            message="Webhook signature verification failed.",
        )

    return timestamp
