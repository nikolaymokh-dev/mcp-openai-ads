"""Shared helpers for create and update tools: money, dates, current state, output."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .accounts import AccountInfo
from .config import AccountConfig
from .drafts import draft_error, find_drafts
from .errors import AdsAPIError, AdsResponseError, GuardError
from .guards import OVER_CAP, Kind
from .money import annotate, from_micros, plain, to_micros
from .runtime import Runtime

WRITE = frozenset({Kind.WRITE})
SPEND = frozenset({Kind.WRITE, Kind.SPEND})
MIN_BUDGET_MICROS = 1_000_000


def require_currency(info: AccountInfo) -> str:
    if not info.currency:
        raise GuardError(
            "the API did not return the account currency; refusing to change money settings"
        )
    return info.currency


def budget_micros(amount: Any, name: str) -> int:
    micros = to_micros(amount, name)
    if micros < MIN_BUDGET_MICROS:
        raise GuardError(f"{name} must be at least 1 in the account currency")
    return micros


def check_text(value: str, name: str, low: int, high: int) -> str:
    text = value.strip()
    if not low <= len(text) <= high:
        raise GuardError(f"{name} must be {low}-{high} characters, got {len(text)}")
    return text


def unix_time(value: str, name: str, timezone: str | None, *, through: bool = False) -> int:
    """ISO date or date-time; without an offset it is in the ad account timezone.

    `through`: a bare date means the end of that day, as people expect from an end date.
    """
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text)
        if through and not re.search(r"[T :]", text):  # a bare date in any ISO form
            moment += timedelta(days=1)
    except (ValueError, OverflowError):
        raise GuardError(f"{name} must look like 2027-01-31 or 2027-01-31T18:00") from None
    if moment.tzinfo is None:
        try:
            moment = moment.replace(tzinfo=ZoneInfo(timezone or ""))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise GuardError(
                f"{name}: the account timezone is unknown, add an offset like +05:00"
            ) from None
    return int(moment.timestamp())


async def read_current(
    rt: Runtime, acc: AccountConfig, entity: str, collection: str, oid: str
) -> dict[str, Any]:
    """The saved object an update is compared with."""
    try:
        raw = await rt.client.get(acc, f"{collection}/{oid}")
    except AdsAPIError as exc:
        if exc.status == 404 and await find_drafts(rt, acc, collection, [oid]):
            raise draft_error(entity, [oid]) from None
        raise
    if not isinstance(raw, dict):
        raise AdsResponseError(f"unexpected answer for {entity} {oid}")
    return raw


def needs_plan(override: str | None) -> bool | None:
    """Going over a cap is only allowed after a preview the user has seen."""
    return True if override == OVER_CAP else None


def as_units(micros: Any) -> Decimal | None:
    if isinstance(micros, bool) or not isinstance(micros, int):
        return None
    return Decimal(plain(from_micros(micros)))


def _iso(value: Any, zone: ZoneInfo | None) -> Any:
    if isinstance(value, bool) or not isinstance(value, int) or zone is None:
        return value
    return datetime.fromtimestamp(value, zone).isoformat()


def present(out: dict[str, Any], info: AccountInfo) -> dict[str, Any]:
    """Readable amounts and dates in previews and results; `request` stays as sent."""
    try:
        zone = ZoneInfo(info.timezone or "")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        zone = None
    for key in ("changes", "results"):
        for item in out.get(key, []):
            for part in ("diff", "after", "current"):
                if part not in item:
                    continue
                shown = item[part] = annotate(item[part], info.currency)
                for field in ("start_time", "end_time"):
                    value = shown.get(field)
                    if part == "diff" and isinstance(value, dict):
                        shown[field] = {k: _iso(v, zone) for k, v in value.items()}
                    elif field in shown:
                        shown[field] = _iso(value, zone)
    return out


def compact(body: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if v is not None}
