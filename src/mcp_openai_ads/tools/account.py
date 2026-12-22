"""Account tools: list_accounts, get_account."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from .. import SPEC_VERSION, __version__
from ..accounts import NO_ACCOUNTS_HINT
from ..config import AccountConfig
from ..errors import AdsAPIError, AdsResponseError, GuardError
from ..guards import Kind
from ..money import annotate
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

ACCOUNT_FIELDS = (
    "id",
    "name",
    "account_name",
    "brand_name",
    "legal_name",
    "url",
    "status",
    "currency_code",
    "timezone",
    "review",
    "account_integrity_review",
    "preview_url",
)


async def _optional(rt: Runtime, acc: AccountConfig, path: str, currency: str) -> Any:
    """Secondary data: an error here must not fail the whole call."""
    try:
        return annotate(await rt.client.get(acc, path), currency)
    except AdsAPIError as exc:
        return {"unavailable": exc.to_dict()}


def register(reg: Registrar, rt: Runtime) -> None:
    @reg.tool(
        ToolSpec(
            "list_accounts",
            "core",
            (Kind.READ,),
            (("GET", "/ad_accounts"), ("GET", "/ad_account")),
        )
    )
    async def list_accounts() -> dict[str, Any]:
        """List configured ad accounts: alias, adacct id, name, currency, timezone, status
        and review. Pass the alias as `account` to other tools."""
        async def one(acc: AccountConfig) -> dict[str, Any]:
            mode = "partner" if acc.partner else "key"
            try:
                info = await rt.accounts.info(acc, refresh=True)
            except AdsAPIError as exc:
                return {"alias": acc.alias, "mode": mode, "error": exc.to_dict()}
            except (GuardError, AdsResponseError) as exc:
                return {"alias": acc.alias, "mode": mode, "error": str(exc)}
            return {
                "alias": acc.alias,
                "mode": mode,
                "account_id": info.account_id,
                "name": info.name,
                "currency": info.currency,
                "timezone": info.timezone,
                "status": info.status,
                "review_status": info.review_status,
            }

        rows = list(await asyncio.gather(*(one(acc) for acc in rt.config.accounts)))
        result: dict[str, Any] = {"accounts": rows, "default": rt.config.default_alias}
        root = rt.config.partner_root
        if root is not None:
            try:
                # The listing is key-level: send no OpenAI-Ad-Account header (the client
                # refuses partner accounts without an id).
                key_level = replace(root, partner=False)
                page = await rt.client.paginate(key_level, "/ad_accounts", max_items=200)
            except AdsAPIError as exc:
                result["partner_accessible_error"] = exc.to_dict()
            except (GuardError, AdsResponseError) as exc:
                result["partner_accessible_error"] = str(exc)
            else:
                result["partner_has_more"] = page["has_more"]
                result["partner_next_after"] = page["next_after"]
                known = {r.get("account_id") for r in rows}
                result["partner_accessible"] = [
                    {"account_id": a.get("id"), "name": a.get("name"),
                     "configured": a.get("id") in known}
                    for a in page["data"]
                ]
        if not rows:
            result["hint"] = NO_ACCOUNTS_HINT
        return result

    @reg.tool(
        ToolSpec(
            "get_account",
            "core",
            (Kind.READ,),
            (
                ("GET", "/ad_account"),
                ("GET", "/ad_account/spend_limit_windows"),
            ),
        )
    )
    async def get_account(account: str | None = None) -> dict[str, Any]:
        """Ad account details: names, URL, status, review, currency, timezone and
        spend-limit windows. Use it to check review status after changes."""
        acc = await rt.accounts.pick(account)
        raw = await rt.client.get(acc, "/ad_account")
        info = rt.accounts.remember(acc, raw)
        return {
            "alias": acc.alias,
            "account": {k: raw[k] for k in ACCOUNT_FIELDS if k in raw},
            "spend_limit_windows": await _optional(
                rt, acc, "/ad_account/spend_limit_windows", info.currency
            ),
            "server": {"version": __version__, "spec_version": SPEC_VERSION},
        }
