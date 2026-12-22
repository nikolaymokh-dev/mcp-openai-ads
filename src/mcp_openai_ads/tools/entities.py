"""Read tools for campaigns, ad groups and ads."""

from __future__ import annotations

import asyncio
from typing import Any

from ..drafts import WITH_ISSUES, find_drafts
from ..errors import AdsAPIError, GuardError
from ..guards import Kind, validate_id
from ..money import annotate
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

MAX_LIST = 500
COMMON = ("id", "name", "status", "is_draft", "review_status", "serving_issues")
FIELDS = {
    "campaigns": (*COMMON, "objective", "bidding_type", "budget", "start_time", "end_time"),
    "ad_groups": (*COMMON, "bidding_config"),
    "ads": (*COMMON, "creative"),
}
CREATIVE_FIELDS = ("type", "title", "body", "target_url")
REVIEW_FIELDS = (
    "id",
    "name",
    "status",
    "is_draft",
    "review_status",
    "review",
    "appeal",
    "serving_issues",
    "geographic_targeting_blocked",
    "advertiser_phone_verification_required",
)
DRAFT_NOTE = "This is a draft: read from the listing because the API does not return it by id."


def _compact(kind: str, obj: Any) -> Any:
    if not isinstance(obj, dict):
        return obj
    row = {k: obj[k] for k in FIELDS[kind] if obj.get(k) is not None}
    if isinstance(row.get("serving_issues"), list):
        row["serving_issues"] = [
            i.get("code", i) if isinstance(i, dict) else i for i in row["serving_issues"]
        ]
    if isinstance(row.get("creative"), dict):
        row["creative"] = {k: v for k, v in row["creative"].items() if k in CREATIVE_FIELDS}
    return row


def register(reg: Registrar, rt: Runtime) -> None:
    async def listing(
        kind: str,
        account: str | None,
        params: dict[str, Any],
        limit: int,
        after: str | None,
        full: bool,
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_LIST:
            raise GuardError(f"limit must be between 1 and {MAX_LIST}")
        acc = await rt.accounts.pick(account)
        page, info = await asyncio.gather(
            rt.client.paginate(
                acc, f"/{kind}", {**WITH_ISSUES, **params}, max_items=limit, after=after
            ),
            rt.accounts.info(acc),
        )
        rows = page["data"] if full else [_compact(kind, o) for o in page["data"]]
        return {
            "account": acc.alias,
            kind: annotate(rows, info.currency),
            "has_more": page["has_more"],
            "next_after": page["next_after"],
        }

    async def single(kind: str, name: str, oid: str, account: str | None) -> dict[str, Any]:
        oid = validate_id(oid, f"{name} id")
        acc = await rt.accounts.pick(account)
        info = await rt.accounts.info(acc)
        note = {}
        try:
            obj = await rt.client.get(acc, f"/{kind}/{oid}", WITH_ISSUES)
        except AdsAPIError as exc:
            draft = (await find_drafts(rt, acc, f"/{kind}", [oid])) if exc.status == 404 else {}
            if not draft:
                raise
            obj, note = draft[oid], {"note": DRAFT_NOTE}
        return {"account": acc.alias, name: annotate(obj, info.currency), **note}

    def read(name: str, *paths: str) -> ToolSpec:
        return ToolSpec(name, "core", (Kind.READ,), tuple(("GET", p) for p in paths))

    @reg.tool(read("list_campaigns", "/campaigns"))
    async def list_campaigns(
        name: str | None = None,
        limit: int = 50,
        after: str | None = None,
        full: bool = False,
        account: str | None = None,
    ) -> dict[str, Any]:
        """List campaigns, drafts included (is_draft): status, budget, objective and
        serving_issues (why it does not deliver). full=true returns whole objects;
        next page: after=next_after."""
        return await listing("campaigns", account, {"name": name}, limit, after, full)

    @reg.tool(read("list_ad_groups", "/ad_groups"))
    async def list_ad_groups(
        campaign_id: str | None = None,
        name: str | None = None,
        limit: int = 50,
        after: str | None = None,
        full: bool = False,
        account: str | None = None,
    ) -> dict[str, Any]:
        """List ad groups, optionally of one campaign: status, bidding and serving_issues.
        full=true returns whole objects; next page: after=next_after."""
        parent = validate_id(campaign_id, "campaign id") if campaign_id else None
        params = {"campaign_id": parent, "name": name}
        return await listing("ad_groups", account, params, limit, after, full)

    @reg.tool(read("list_ads", "/ads"))
    async def list_ads(
        ad_group_id: str | None = None,
        name: str | None = None,
        limit: int = 50,
        after: str | None = None,
        full: bool = False,
        account: str | None = None,
    ) -> dict[str, Any]:
        """List ads, optionally of one ad group: status, review, title, body, URL and
        serving_issues. full=true returns whole objects; next page: after=next_after."""
        parent = validate_id(ad_group_id, "ad group id") if ad_group_id else None
        params = {"ad_group_id": parent, "name": name}
        return await listing("ads", account, params, limit, after, full)

    @reg.tool(read("get_campaign", "/campaigns/{campaign_id}", "/campaigns"))
    async def get_campaign(campaign_id: str, account: str | None = None) -> dict[str, Any]:
        """One campaign in full: budget, targeting, schedule, serving issues."""
        return await single("campaigns", "campaign", campaign_id, account)

    @reg.tool(read("get_ad_group", "/ad_groups/{ad_group_id}", "/ad_groups"))
    async def get_ad_group(ad_group_id: str, account: str | None = None) -> dict[str, Any]:
        """One ad group in full: bidding, context hints, product set, serving issues."""
        return await single("ad_groups", "ad_group", ad_group_id, account)

    @reg.tool(read("get_ad", "/ads/{ad_id}", "/ads"))
    async def get_ad(ad_id: str, account: str | None = None) -> dict[str, Any]:
        """One ad in full: creative, review, serving issues."""
        return await single("ads", "ad", ad_id, account)

    @reg.tool(read("get_ad_review", "/ads/{ad_id}", "/ads/{ad_id}/landing_page_crawl"))
    async def get_ad_review(ad_id: str, account: str | None = None) -> dict[str, Any]:
        """Why an ad is not approved: review decision, appeal, serving issues and what the
        landing-page crawler saw (when the API has a capture)."""
        out = await single("ads", "ad", ad_id, account)
        acc = await rt.accounts.pick(account)
        crawl: Any
        try:
            crawl = await rt.client.get(acc, f"/ads/{validate_id(ad_id)}/landing_page_crawl")
        except AdsAPIError as exc:  # 404: no capture, 409: still pending
            crawl = {"unavailable": exc.to_dict()}
        ad = out["ad"]
        return {
            "account": out["account"],
            **{k: ad[k] for k in REVIEW_FIELDS if ad.get(k) is not None},
            "landing_page_crawl": crawl,
        }
