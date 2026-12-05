"""
Shared utility functions used across multiple apps.
"""

import hashlib
import secrets
import string
from decimal import ROUND_HALF_UP, Decimal
from typing import Any


def generate_reference(prefix: str = "", length: int = 10) -> str:
    """
    Generate a cryptographically-random alphanumeric reference code.

    Example: generate_reference("INV") → "INV-A3F9K2M7P1"
    """
    alphabet = string.ascii_uppercase + string.digits
    code = "".join(secrets.choice(alphabet) for _ in range(length))
    return f"{prefix}-{code}" if prefix else code


def round_money(amount: Decimal, places: int = 2) -> Decimal:
    """Round a Decimal to the given number of decimal places using ROUND_HALF_UP."""
    quantize_str = Decimal("0." + "0" * places)
    return amount.quantize(quantize_str, rounding=ROUND_HALF_UP)


def calculate_percentage(value: Decimal, percentage: Decimal) -> Decimal:
    """Calculate `percentage`% of `value`. Returns Decimal."""
    return round_money((value * percentage) / Decimal("100"))


def mask_sensitive(value: str, visible_chars: int = 4) -> str:
    """
    Mask sensitive strings (e.g., card numbers, account IDs).
    Example: "1234567890" → "******7890"
    """
    if len(value) <= visible_chars:
        return "*" * len(value)
    return "*" * (len(value) - visible_chars) + value[-visible_chars:]


def safe_divide(numerator: Any, denominator: Any, default: Any = Decimal("0")) -> Decimal:
    """Division that returns `default` instead of raising ZeroDivisionError."""
    try:
        if denominator == 0:
            return default
        return Decimal(str(numerator)) / Decimal(str(denominator))
    except Exception:
        return default


def get_client_ip(request) -> str:
    """The caller's address behind our proxies.

    X-Forwarded-For is a list the CALLER can start with anything; only the entries our own
    proxies add (at the right-hand end) can be trusted. settings.NUM_PROXIES says how many of
    those there are (1 = the load balancer), and we take the address that many places from the
    right. With 0 proxies the header is ignored. Same rule DRF's throttles use."""
    from django.conf import settings
    remote = request.META.get("REMOTE_ADDR", "")
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    num = getattr(settings, "NUM_PROXIES", 1)
    if not xff or not num:
        return remote
    addrs = [a.strip() for a in xff.split(",") if a.strip()]
    if not addrs:
        return remote
    return addrs[-min(num, len(addrs))]


def clean_uuid_param(value, field="id"):
    """A query-string or body id as a canonical UUID string, or a 400 saying which field is wrong.
    A text id reaching the database as a UUID would be a 500."""
    import uuid

    from rest_framework.exceptions import ValidationError
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise ValidationError({field: "That is not a valid id."})
