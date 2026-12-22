"""Money: account currency units ↔ API micros. Decimal only, never float math."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from .errors import GuardError

MICROS = Decimal(1_000_000)
_SUFFIX = "_micros"
_MAX_MICROS = 2**63


def to_decimal(amount: Decimal | int | float | str, name: str = "amount") -> Decimal:
    if isinstance(amount, bool):
        raise GuardError(f"{name}: {amount!r} is not a number")
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        raise GuardError(
            f"{name}: {amount!r} is not a number; use plain digits with '.' as the "
            "decimal separator"
        ) from None
    if not value.is_finite() or value < 0:
        raise GuardError(f"{name} must be a non-negative number, got {amount!r}")
    return value


def to_micros(amount: Decimal | int | float | str, name: str = "amount") -> int:
    parsed = to_decimal(amount, name)
    with localcontext() as ctx:  # exact: never round away excess precision
        ctx.prec = max(60, len(parsed.as_tuple().digits) + 10)
        value = parsed.scaleb(6)
    if abs(value) >= _MAX_MICROS:
        raise GuardError(f"{name}: {amount!r} is too large")
    if value != value.to_integral_value():
        raise GuardError(f"{name}: {amount!r} has more precision than micros (6 decimals)")
    return int(value)


def from_micros(micros: int) -> Decimal:
    if isinstance(micros, bool) or not isinstance(micros, int):
        raise GuardError(f"micros must be an integer, got {micros!r}")
    return Decimal(micros) / MICROS


def plain(value: Decimal) -> str:
    """Fixed-point text with at least two decimals: 50 → '50.00', 1.234567 → '1.234567'."""
    text = format(value.normalize(), "f")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


def display(micros: int, currency: str) -> str:
    return f"{plain(from_micros(micros))} {currency}".rstrip()


def annotate(obj: Any, currency: str) -> Any:
    """Add a readable sibling for every *_micros integer: budget_micros → budget."""
    if isinstance(obj, list):
        return [annotate(v, currency) for v in obj]
    if not isinstance(obj, dict):
        return obj
    out: dict[str, Any] = {}
    for key, value in obj.items():
        out[key] = annotate(value, currency)
        is_int = isinstance(value, int) and not isinstance(value, bool)
        if isinstance(key, str) and key.endswith(_SUFFIX) and len(key) > len(_SUFFIX) and is_int:
            out.setdefault(key[: -len(_SUFFIX)], display(value, currency))
    if obj.get("billing_event_type") == "impression" and isinstance(out.get("max_bid"), str):
        # The API stores the price of one impression; people and tools speak in CPM.
        cpm = display(obj["max_bid_micros"] * 1000, currency)
        out["max_bid"] = f"{cpm} per 1000 impressions"
    return out
