"""Shared validation for pure financial models."""

from decimal import Decimal

ZERO = Decimal(0)


def money(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value < ZERO:
        raise ValueError("nonnegative finite Decimal required")
    return value


def currency(code: str) -> str:
    if len(code) != 3 or not code.isascii() or not code.isalpha() or not code.isupper():
        raise ValueError("explicit uppercase currency required")
    return code


def identity(value: str) -> str:
    if not value.strip():
        raise ValueError("nonempty identity required")
    return value
