"""create_ad_group and update_ad_group."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from ..editing import (
    SPEND,
    WRITE,
    as_units,
    check_text,
    needs_plan,
    present,
    read_current,
    require_currency,
)
from ..errors import GuardError
from ..executor import Mutation, project
from ..guards import (
    Kind,
    OverCap,
    check_cap,
    check_increase,
    check_kinds,
    check_limit_removal,
    validate_id,
)
from ..money import from_micros, plain, to_micros
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

Billing = Literal["click", "impression"]
MULTIPLIERS = "custom_audience_bid_multipliers"
BID_ENV = "OPENAI_ADS_MAX_BID"
AVERAGE = (
    "the API may save max_bid for clicks as target_cpc, an average: single clicks can cost more"
)
PER_MILLE = (
    "max_bid is per 1000 impressions here; the API stores the price of one impression, so "
    "the request shows {micros} micros"
)


def _bid(
    max_bid: float | None, target_cpc: float | None, target_cpa: float | None, billing: str
) -> tuple[str, Decimal, dict[str, Any]] | None:
    """(strategy, amount as the user means it, API fields) or None for automatic bidding."""
    given = {
        "fixed_bid": max_bid,
        "target_cpc": target_cpc,
        "target_cpa": target_cpa,
    }
    chosen = [(k, v) for k, v in given.items() if v is not None]
    if not chosen:
        return None
    if len(chosen) > 1:
        raise GuardError("pass only one of max_bid, target_cpc and target_cpa")
    strategy, amount = chosen[0]
    name = "max_bid" if strategy == "fixed_bid" else strategy
    micros = to_micros(amount, name)
    if micros <= 0:
        raise GuardError(f"{name} must be positive")
    units = Decimal(plain(from_micros(micros)))
    if strategy == "target_cpc" and billing != "click":
        raise GuardError("target_cpc needs billing_event=click")
    if strategy != "fixed_bid":
        return strategy, units, {"strategy": strategy, "target_micros": micros}
    if billing == "impression":
        if micros % 1000:
            raise GuardError("max_bid is too precise: use at most 3 decimals per 1000 impressions")
        micros //= 1000
    return strategy, units, {"strategy": strategy, "max_bid_micros": micros}


def _saved_bid(config: dict[str, Any]) -> tuple[str | None, Decimal | None]:
    strategy = config.get("target_strategy") or config.get("strategy")
    if strategy in ("target_cpc", "target_cpa"):
        return strategy, as_units(config.get("target_micros"))
    amount = as_units(config.get("max_bid_micros"))
    if amount is not None:
        strategy = strategy or "fixed_bid"
        if config.get("billing_event_type") == "impression":
            amount *= 1000
    return strategy, amount


def _expected(body: dict[str, Any]) -> dict[str, Any]:
    """What the API answers: a target comes back as target_strategy + target_micros."""
    config = body.get("bidding_config") or {}
    if "target_micros" not in config:
        return body
    wanted = {k: v for k, v in config.items() if k != "strategy"}
    return {**body, "bidding_config": {**wanted, "target_strategy": config["strategy"]}}


def _hints(values: list[str]) -> list[str]:
    hints = [h.strip() for h in values]
    if not all(hints) or len(hints) > 2000:
        raise GuardError("context_hints must be at most 2000 non-empty phrases")
    return hints


def register(reg: Registrar, rt: Runtime) -> None:
    create_spec = ToolSpec("create_ad_group", "core", (Kind.WRITE,), (("POST", "/ad_groups"),))
    update_spec = ToolSpec(
        "update_ad_group",
        "core",
        (Kind.WRITE, Kind.SPEND),
        (("POST", "/ad_groups/{ad_group_id}"),),
    )

    @reg.tool(create_spec)
    async def create_ad_group(
        campaign_id: str,
        name: str,
        billing_event: Billing,
        max_bid: float | None = None,
        target_cpc: float | None = None,
        target_cpa: float | None = None,
        context_hints: list[str] | None = None,
        description: str | None = None,
        account: str | None = None,
        override: OverCap | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a paused ad group. billing_event must match the campaign: click for clicks
        and conversions, impression for impressions. Bids are in the account currency:
        max_bid is per click, or per 1000 impressions (CPM) with billing_event=impression;
        target_cpc/target_cpa are average costs. No bid at all = automatic bidding.
        context_hints: situations or keywords where the product is useful. dry_run=true
        (default) previews. Repeating an identical create returns the same ad group."""
        check_kinds(rt.config, WRITE)
        parent = validate_id(campaign_id, "campaign id")
        bid = _bid(max_bid, target_cpc, target_cpa, billing_event)
        config: dict[str, Any] = {"billing_event_type": billing_event}
        body: dict[str, Any] = {
            "campaign_id": parent,
            "name": check_text(name, "name", 3, 1000),
            "status": "paused",
            "bidding_config": config,
        }
        if context_hints:
            body["context_hints"] = _hints(context_hints)
        if description:
            body["description"] = description
        acc = await rt.accounts.pick(account, mutation=True)
        info = await rt.accounts.info(acc)
        cap = rt.config.caps_for(acc.alias).max_bid
        warnings = []
        if bid:
            require_currency(info)
            strategy, amount, fields = bid
            check_cap("bid", amount, cap, override, BID_ENV)
            config.update(fields)
            if strategy == "fixed_bid" and billing_event == "impression":
                warnings.append(PER_MILLE.format(micros=fields["max_bid_micros"]))
            elif strategy == "fixed_bid":
                warnings.append(AVERAGE)
        elif cap is not None:
            check_limit_removal("the bid (automatic bidding ignores the bid cap)", override)
            warnings.append(f"automatic bidding is not limited by {BID_ENV}")
        out = await rt.executor.run(
            acc,
            [
                Mutation(
                    "POST",
                    "/ad_groups",
                    body=body,
                    create=True,
                    read_after="/ad_groups/{id}",
                    expect=_expected({k: v for k, v in body.items() if k != "campaign_id"}),
                    show=("bidding_config",),
                    require_plan=needs_plan(override),
                    label=f"create ad group {body['name']!r} in {parent}",
                )
            ],
            dry_run=dry_run,
            plan_id=plan_id,
            tool="create_ad_group",
            warnings=warnings,
            declared=create_spec.kinds,
        )
        return present(out, info)

    @reg.tool(update_spec)
    async def update_ad_group(
        ad_group_id: str,
        name: str | None = None,
        max_bid: float | None = None,
        target_cpc: float | None = None,
        target_cpa: float | None = None,
        auto_bid: Literal["clicks", "conversions"] | None = None,
        context_hints: list[str] | None = None,
        description: str | None = None,
        account: str | None = None,
        override: OverCap | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Change an ad group; omitted fields stay as they are. Status is changed with
        set_status. Bids as in create_ad_group (max_bid is a CPM for impression billing). A
        higher bid counts as spend and needs the plan_id from the preview; switching the
        bidding strategy also needs override. auto_bid: what to maximize; it must match the
        campaign goal. context_hints replaces the whole list.
        dry_run=true (default) previews."""
        check_kinds(rt.config, WRITE)
        oid = validate_id(ad_group_id, "ad group id")
        wants_bid = any(v is not None for v in (max_bid, target_cpc, target_cpa))
        if auto_bid and wants_bid:
            raise GuardError("pass either auto_bid or a bid")
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = check_text(name, "name", 3, 1000)
        if description is not None:
            body["description"] = description or None
        if context_hints is not None:
            body["context_hints"] = _hints(context_hints)
        if not (body or wants_bid or auto_bid):
            raise GuardError("nothing to change")
        acc = await rt.accounts.pick(account, mutation=True)
        info = await rt.accounts.info(acc)
        saved = await read_current(rt, acc, "ad group", "/ad_groups", oid)
        spend = False
        warnings = []
        if wants_bid or auto_bid:
            require_currency(info)
            current = saved.get("bidding_config") or {}
            billing = current.get("billing_event_type")
            if billing not in ("click", "impression"):
                raise GuardError("the API did not return the billing event; bids not changed")
            old_strategy, old = _saved_bid(current)
            config: dict[str, Any] = {"billing_event_type": billing}
            bid = _bid(max_bid, target_cpc, target_cpa, billing)
            if bid is None:
                wanted_strategy = f"maximize_{auto_bid}"
                if old_strategy == wanted_strategy:
                    raise GuardError("the ad group already uses this automatic bidding")
                if auto_bid == "clicks" and billing == "impression":
                    raise GuardError("auto_bid=clicks does not fit impression billing")
                check_limit_removal("the bid", override)
                spend = True
                config["strategy"] = wanted_strategy
            else:
                strategy, amount, fields = bid
                caps = rt.config.caps_for(acc.alias)
                if strategy != old_strategy or old is None:
                    old = Decimal(0)  # not comparable: treat as a full raise
                spend = amount > old
                if spend:
                    check_cap("bid", amount, caps.max_bid, override, BID_ENV)
                check_increase("bid", old, amount, caps.max_increase_pct, override)
                config.update(fields)
                if strategy == "fixed_bid":
                    if old_strategy == "fixed_bid":
                        del config["strategy"]  # the API wants it omitted for a new amount
                    if billing == "impression":
                        warnings.append(PER_MILLE.format(micros=fields["max_bid_micros"]))
                    else:
                        warnings.append(AVERAGE)
            if current.get(MULTIPLIERS):
                config[MULTIPLIERS] = current[MULTIPLIERS]
            body["bidding_config"] = config
        watch = ("status", *body)
        out = await rt.executor.run(
            acc,
            [
                Mutation(
                    "POST",
                    f"/ad_groups/{oid}",
                    body=body,
                    kinds=SPEND if spend else WRITE,
                    read_path=f"/ad_groups/{oid}",
                    watch=watch,
                    assumed=project(saved, watch),
                    expect=_expected(body),
                    require_plan=needs_plan(override),
                    label=f"update ad group {oid}",
                )
            ],
            dry_run=dry_run,
            plan_id=plan_id,
            tool="update_ad_group",
            warnings=warnings,
            declared=update_spec.kinds,
        )
        return present(out, info)
