"""get_insights: delivery reports for the account, a campaign, an ad group or an ad."""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal

from ..errors import AdsResponseError, GuardError
from ..guards import Kind, validate_id
from ..money import annotate
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

Level = Literal["account", "campaign", "ad_group", "ad"]
Granularity = Literal["none", "hourly", "daily", "monthly"]
Segment = Literal["product", "country", "device", "platform"]

ORDER = ("account", "campaign", "ad_group", "ad")
COLLECTIONS = {"campaign": "/campaigns", "ad_group": "/ad_groups", "ad": "/ads"}
MAX_ROWS = 2000


def _day(value: str, name: str) -> date:
    try:
        if len(value) != 10:
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise GuardError(f"{name} must be a date like YYYY-MM-DD") from None


def register(reg: Registrar, rt: Runtime) -> None:
    @reg.tool(
        ToolSpec(
            "get_insights",
            "insights",
            (Kind.READ,),
            (
                ("GET", "/ad_account/insights"),
                ("GET", "/campaigns/{campaign_id}/insights"),
                ("GET", "/ad_groups/{ad_group_id}/insights"),
                ("GET", "/ads/{ad_id}/insights"),
            ),
        )
    )
    async def get_insights(
        since: str,
        until: str | None = None,
        level: Level = "account",
        id: str | None = None,
        aggregation_level: Level | None = None,
        time_granularity: Granularity = "none",
        fields: list[str] | None = None,
        segment: Segment | None = None,
        filters: list[dict[str, Any]] | None = None,
        sort: list[dict[str, Any]] | None = None,
        attribution_window_days: Literal[7, 14, 30] | None = None,
        limit: int = 100,
        after: str | None = None,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Impressions, clicks, spend, CTR, CPC, CPM for a period. since/until: YYYY-MM-DD in
        the account timezone, until inclusive (default: now). level + id set the scope;
        aggregation_level sets the rows (e.g. level=account, aggregation_level=campaign: one
        row per campaign). time_granularity=none gives period totals. fields look like
        campaign.clicks, campaign.spend_micros (prefix = row level; omit for defaults).
        filters: {"field","operator": IN|GREATER_THAN|LESS_THAN,"value"};
        sort: {"field","direction": asc|desc}. Today's numbers are preliminary."""
        start = _day(since, "since")
        if until is not None and _day(until, "until") < start:
            raise GuardError("since must not be after until")
        if level == "account":
            if id:
                raise GuardError("level=account takes no id")
            path = "/ad_account/insights"
        else:
            if not id:
                raise GuardError(f"id is required for level={level}")
            path = f"{COLLECTIONS[level]}/{validate_id(id, f'{level} id')}/insights"
        rows_level = aggregation_level or level
        if ORDER.index(rows_level) < ORDER.index(level):
            raise GuardError(f"aggregation_level must be {level} or below")
        if segment and time_granularity == "hourly":
            raise GuardError("hourly granularity is not available with a segment")
        if not 1 <= limit <= MAX_ROWS:
            raise GuardError(f"limit must be between 1 and {MAX_ROWS}")
        period = {"type": "date_range", "since": since}
        if until:
            period["until"] = until
        params = {
            "time_ranges[]": json.dumps(period),
            "time_granularity": time_granularity,
            "aggregation_level": "ad_account" if rows_level == "account" else rows_level,
            "fields[]": fields or None,
            "segments[]": segment,
            "filters[]": [json.dumps(f) for f in filters] if filters else None,
            "sort[]": [json.dumps(s) for s in sort] if sort else None,
            "attribution_window_days": attribution_window_days,
            "limit": limit,
            "after": after,
        }
        acc = await rt.accounts.pick(account)
        info = await rt.accounts.info(acc)
        page = await rt.client.get(acc, path, params)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise AdsResponseError(f"unexpected insights response from {path}")
        has_more = bool(page.get("has_more"))
        out = {
            "account": acc.alias,
            "period": {"since": since, "until": until, "timezone": info.timezone},
            "rows": annotate(page["data"], info.currency),
            "has_more": has_more,
            "next_after": page.get("last_id") if has_more else None,
        }
        if not page["data"] and not after:
            out["note"] = "The API returned no rows: no delivery matches this period and filters."
        return out
