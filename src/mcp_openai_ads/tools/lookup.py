"""geo_lookup, get_audit_logs and the api_get escape hatch."""

from __future__ import annotations

import json
from typing import Any

from ..errors import GuardError
from ..guards import Kind, validate_id
from ..money import annotate
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

MAX_CHARS = 40_000
# api_get must not open data whose tool group the server owner left disabled.
GROUP_OF = {
    "conversions": "conversions",
    "custom_audiences": "audiences",
    "feeds": "feeds",
    "lead_sync_subscriptions": "leads",
    "api_keys": "admin",
    "partner_data": "admin",
    "sandbox": "admin",
}


def _present(obj: Any) -> Any:
    return {k: v for k, v in obj.items() if v is not None} if isinstance(obj, dict) else obj


def register(reg: Registrar, rt: Runtime) -> None:
    @reg.tool(
        ToolSpec("geo_lookup", "core", (Kind.READ,), (("GET", "/geo_lookup/search"),))
    )
    async def geo_lookup(
        query: str, limit: int = 20, account: str | None = None
    ) -> dict[str, Any]:
        """Find location ids for campaign geo targeting by country, region or city name."""
        text = query.strip()
        if not text:
            raise GuardError("query must not be empty")
        if not 1 <= limit <= 100:
            raise GuardError("limit must be between 1 and 100")
        acc = await rt.accounts.pick(account)
        raw = await rt.client.get(acc, "/geo_lookup/search", {"q": text, "limit": limit})
        found = raw.get("results") if isinstance(raw, dict) else None
        out: dict[str, Any] = {"results": [_present(r) for r in found or []]}
        if not out["results"]:
            out["hint"] = "Nothing found: try the country name to see which regions it has."
        return out

    @reg.tool(ToolSpec("get_audit_logs", "core", (Kind.READ,), (("GET", "/audit_logs"),)))
    async def get_audit_logs(
        campaign_id: str | None = None,
        ad_group_id: str | None = None,
        ad_id: str | None = None,
        limit: int = 20,
        after: str | None = None,
        account: str | None = None,
    ) -> dict[str, Any]:
        """Who changed what in the ad account, newest first. A campaign or ad group filter
        includes its children. Next page: after=next_after."""
        if not 1 <= limit <= 100:
            raise GuardError("limit must be between 1 and 100")
        params = {
            "campaign_id": validate_id(campaign_id, "campaign id") if campaign_id else None,
            "ad_group_id": validate_id(ad_group_id, "ad group id") if ad_group_id else None,
            "ad_id": validate_id(ad_id, "ad id") if ad_id else None,
            "order": "desc",
        }
        acc = await rt.accounts.pick(account)
        page = await rt.client.paginate(acc, "/audit_logs", params, max_items=limit, after=after)
        entries = []
        for raw in page["data"]:
            entry = _present(raw)
            if isinstance(entry, dict) and "changes" in entry:
                entry["changes"] = _present(entry["changes"])
            entries.append(entry)
        return {
            "account": acc.alias,
            "entries": entries,
            "has_more": page["has_more"],
            "next_after": page["next_after"],
        }

    @reg.tool(ToolSpec("api_get", "core", (Kind.READ,)))
    async def api_get(
        path: str, params: dict[str, Any] | None = None, account: str | None = None
    ) -> dict[str, Any]:
        """Raw GET for Advertiser API endpoints without their own tool. path is relative to
        /v1, e.g. /campaigns; array params need the [] suffix, e.g. {"include[]": [...]}.
        Prefer the dedicated tools."""
        clean = path.strip().removeprefix("/v1")
        parts = clean.strip("/").split("/")
        group = GROUP_OF.get(parts[0])
        if group is None and any(p == "insights" or p.endswith("_insights") for p in parts):
            group = "insights"
        if group and group not in rt.config.tool_groups:
            raise GuardError(
                f"{clean} belongs to the disabled tool group {group!r}; the server owner can "
                "enable it with OPENAI_ADS_TOOL_GROUPS"
            )
        acc = await rt.accounts.pick(account)
        raw = await rt.client.get(acc, clean, params)
        info = await rt.accounts.info(acc)
        response = annotate(raw, info.currency)
        text = json.dumps(rt.redactor.obj(response), ensure_ascii=False)
        if len(text) > MAX_CHARS:
            return {
                "account": acc.alias,
                "truncated": True,
                "hint": "Too large: use limit, fields or a narrower path.",
                "response_text": text[:MAX_CHARS],
            }
        return {"account": acc.alias, "response": response}
