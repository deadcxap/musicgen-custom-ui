"""Per-song usage and provider charges in dollars."""

from decimal import Decimal, DecimalException
from math import isfinite
from typing import TypedDict


class Usage(TypedDict):
    total_tokens: int | None
    cost_usd: str | None


class PreparationCosts(TypedDict):
    text: str | None
    reviews: str | None


def empty_usage() -> Usage:
    return {"total_tokens": 0, "cost_usd": "0"}


def completion_usage(body) -> Usage:
    raw = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(raw, dict):
        return {"total_tokens": None, "cost_usd": None}
    tokens = raw.get("total_tokens")
    cost = raw.get("cost")
    # The response decoder preserves fractional JSON numbers as Decimal.
    charge = None
    if isinstance(cost, Decimal) or type(cost) is int:
        value = Decimal(cost)
        if value.is_finite() and value >= 0 and isfinite(float(value)):
            charge = str(value)
    return {"total_tokens": tokens if type(tokens) is int and tokens >= 0 else None,
            "cost_usd": charge}


def add_cost(left: str | float | int | None, right: str | float | int | None) -> str | None:
    if left is None or right is None:
        return None
    try:
        total = Decimal(str(left)) + Decimal(str(right))
    except DecimalException:
        return None
    return str(total) if total.is_finite() else None


def multiply_cost(amount: str | float | int | None, multiplier: Decimal) -> str | None:
    if amount is None:
        return None
    try:
        total = Decimal(str(amount)) * multiplier
    except DecimalException:
        return None
    if not total.is_finite():
        return None
    return str(total) if total else "0"


def add_usage(total: Usage | None, sample: Usage) -> Usage:
    """A total is known only when every contributing response reported it."""
    tokens = cost = None
    if total is not None:
        if total["total_tokens"] is not None and sample["total_tokens"] is not None:
            tokens = total["total_tokens"] + sample["total_tokens"]
        cost = add_cost(total["cost_usd"], sample["cost_usd"])
    return {"total_tokens": tokens, "cost_usd": cost}
