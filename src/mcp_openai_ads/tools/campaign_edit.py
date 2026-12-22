"""create_campaign and update_campaign."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Literal

from ..config import Caps
from ..editing import (
    SPEND,
    WRITE,
    as_units,
    budget_micros,
    check_text,
    needs_plan,
    present,
    read_current,
    require_currency,
    unix_time,
)
from ..errors import GuardError
from ..executor import Mutation, project
from ..guards import Kind, OverCap, check_cap, check_increase, check_kinds, validate_id
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

Bidding = Literal["clicks", "impressions", "conversions"]
Platform = Literal["ios_app", "android_app", "web", "desktop_web", "ios_web", "android_web"]
DAILY, LIFETIME = "daily_spend_limit_micros", "lifetime_spend_limit_micros"
EVENTS = "conversion_event_setting_ids"
FIELDS = {DAILY: "daily_budget", LIFETIME: "lifetime_budget"}


def _budget(daily: float | None, lifetime: float | None) -> tuple[str, int] | None:
    if daily is not None and lifetime is not None:
        raise GuardError("pass exactly one of daily_budget and lifetime_budget")
    if daily is not None:
        return DAILY, budget_micros(daily, "daily_budget")
    if lifetime is not None:
        return LIFETIME, budget_micros(lifetime, "lifetime_budget")
    return None


def _check_budget_cap(caps: Caps, field: str, micros: int, override: str | None) -> None:
    cap, env = (
        (caps.max_daily_budget, "OPENAI_ADS_MAX_DAILY_BUDGET")
        if field == DAILY
        else (caps.max_lifetime_budget, "OPENAI_ADS_MAX_LIFETIME_BUDGET")
    )
    check_cap(FIELDS[field], as_units(micros), cap, override, env)


def _geo(locations: list[str] | None, countries: list[str] | None) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    if locations:
        out["include"] = [{"id": validate_id(x, "location id")} for x in locations]
    if countries:
        codes = [c.strip().upper() for c in countries]
        if bad := [c for c in codes if not re.fullmatch(r"[A-Z]{2}", c)]:
            raise GuardError(f"countries must be two-letter codes like UZ, got {bad[0]!r}")
        out["countries"] = codes
    return out or None


def _url_params(value: str) -> dict[str, str]:
    text = value.strip()
    pair = r"[A-Za-z0-9_.~-]+=[A-Za-z0-9_.~%{}+-]*"
    if len(text) > 2048 or not re.fullmatch(rf"{pair}(&{pair})*", text):
        raise GuardError("url_params must look like utm_source=chatgpt&utm_content={ad_id}")
    return {"query_string_template": text}


def _events(ids: list[str]) -> list[str]:
    out = [validate_id(x, "conversion event setting id") for x in ids]
    if len(set(out)) != len(out):
        raise GuardError(f"{EVENTS} must be distinct")
    return out


def _same_ids(actual: Any, wanted: list[str]) -> bool:
    return isinstance(actual, list) and sorted(map(str, actual)) == sorted(wanted)


def _check_lists(**lists: list[Any] | None) -> None:
    for name, value in lists.items():
        if value is not None and not value:
            raise GuardError(f"{name} is empty: omit it to keep what is saved")


def _same_places(actual: Any, wanted: dict[str, Any]) -> bool:
    """The API may answer a country code with that country's id entry.

    An id answered by a bare country code cannot be compared and counts as different.
    """
    actual = actual if isinstance(actual, dict) else {}
    ids = {x["id"] for x in wanted.get("include", [])}
    codes = set(wanted.get("countries", []))
    seen_ids: set[str] = set()
    seen_codes = set(actual.get("countries") or [])
    for place in actual.get("include") or []:
        if place.get("id") in ids:
            seen_ids.add(place["id"])
            if place.get("type") == "country" and place.get("country_code") in codes:
                seen_codes.add(place["country_code"])
        elif place.get("type") == "country":
            seen_codes.add(place.get("country_code"))
        else:
            return False
    return seen_ids == ids and seen_codes == codes


def same_targeting(actual: Any, wanted: dict[str, Any]) -> bool:
    actual = actual if isinstance(actual, dict) else {}
    for key, want in wanted.items():
        saved = actual.get(key)
        if key in ("locations", "excluded_locations"):
            if not _same_places(saved, want):
                return False
            continue
        saved = saved if isinstance(saved, dict) else {}
        if any(set(saved.get(k) or []) != set(v) for k, v in want.items()):
            return False
    return True


def _params_only(saved: Any) -> dict[str, Any]:
    """Saved targeting reduced to what the API accepts back, so an update keeps the rest."""
    if not isinstance(saved, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("locations", "excluded_locations"):
        geo = saved.get(key)
        if not isinstance(geo, dict):
            continue
        kept: dict[str, Any] = {}
        if geo.get("include"):
            kept["include"] = [{"id": x["id"]} for x in geo["include"]]
        if geo.get("countries"):
            kept["countries"] = geo["countries"]
        if kept:
            out[key] = kept
    for key, field in (
        ("custom_audiences", "ids"),
        ("excluded_custom_audiences", "ids"),
        ("platforms", "included"),
    ):
        part = saved.get(key)
        if isinstance(part, dict) and part.get(field):
            out[key] = {field: part[field]}
    return out


def _targeting(
    locations: list[str] | None,
    countries: list[str] | None,
    excluded_locations: list[str] | None,
    platforms: list[Platform] | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if geo := _geo(locations, countries):
        out["locations"] = geo
    if excluded := _geo(excluded_locations, None):
        out["excluded_locations"] = excluded
    if platforms:
        out["platforms"] = {"included": list(platforms)}
    return out


def register(reg: Registrar, rt: Runtime) -> None:
    create_spec = ToolSpec("create_campaign", "core", (Kind.WRITE,), (("POST", "/campaigns"),))
    update_spec = ToolSpec(
        "update_campaign",
        "core",
        (Kind.WRITE, Kind.SPEND),
        (("POST", "/campaigns/{campaign_id}"),),
    )

    @reg.tool(create_spec)
    async def create_campaign(
        name: str,
        daily_budget: float | None = None,
        lifetime_budget: float | None = None,
        bidding_type: Bidding = "clicks",
        locations: list[str] | None = None,
        countries: list[str] | None = None,
        excluded_locations: list[str] | None = None,
        platforms: list[Platform] | None = None,
        start: str | None = None,
        end: str | None = None,
        description: str | None = None,
        url_params: str | None = None,
        conversion_event_setting_ids: list[str] | None = None,
        account: str | None = None,
        override: OverCap | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a paused campaign. Pass exactly one budget, in the account currency
        (50 = 50.00). bidding_type cannot be changed later. locations: ids from geo_lookup;
        countries: codes like UZ. start/end: 2027-01-31 or 2027-01-31T18:00, account
        timezone; a bare end date includes that day. dry_run=true (default) previews;
        repeat with dry_run=false to apply. Repeating an identical create returns the
        same campaign, so change the name to get a second one. url_params: tags added to
        every ad link, e.g. utm_source=chatgpt&utm_content={ad_id}. conversion_event_setting_ids:
        events to report on; with bidding_type=conversions exactly one, the goal. Next steps:
        create_ad_group, create_ad, then set_status."""
        check_kinds(rt.config, WRITE)
        _check_lists(
            locations=locations,
            countries=countries,
            excluded_locations=excluded_locations,
            platforms=platforms,
            conversion_event_setting_ids=conversion_event_setting_ids,
        )
        budget = _budget(daily_budget, lifetime_budget)
        if budget is None:
            raise GuardError("pass exactly one of daily_budget and lifetime_budget")
        events = _events(conversion_event_setting_ids or [])
        if bidding_type == "conversions" and len(events) != 1:
            raise GuardError(f"bidding_type=conversions needs exactly one of {EVENTS}")
        body: dict[str, Any] = {
            "name": check_text(name, "name", 3, 1000),
            "status": "paused",
            "budget": {budget[0]: budget[1]},
            "bidding_type": bidding_type,
        }
        if description:
            body["description"] = description
        if url_params is not None:
            body["landing_page_configuration"] = _url_params(url_params)
        if events:
            body[EVENTS] = events
        targeting = _targeting(locations, countries, excluded_locations, platforms)
        if targeting:
            body["targeting"] = targeting
        acc = await rt.accounts.pick(account, mutation=True)
        info = await rt.accounts.info(acc)
        require_currency(info)
        caps = rt.config.caps_for(acc.alias)
        _check_budget_cap(caps, *budget, override)
        if start is not None:
            body["start_time"] = unix_time(start, "start", info.timezone)
        if end is not None:
            body["end_time"] = unix_time(end, "end", info.timezone, through=True)
        if start and end and body["end_time"] <= body["start_time"]:
            raise GuardError("end must be after start")
        warnings = []
        if not events:
            warnings.append(
                f"no conversion event is attached, so reports show no conversions: pass {EVENTS} "
                "(works for clicks campaigns too)"
            )
        if budget[0] == DAILY and info.currency == "USD" and budget[1] < 25_000_000:
            warnings.append("the API has refused daily budgets below 25 USD")
        if "locations" not in targeting:
            warnings.append(
                "no location given: the API applies the account's default country; check the "
                "saved targeting before activating"
            )
        if (caps.max_daily_budget if budget[0] == DAILY else caps.max_lifetime_budget) is None:
            env = "MAX_DAILY_BUDGET" if budget[0] == DAILY else "MAX_LIFETIME_BUDGET"
            warnings.append(f"no OPENAI_ADS_{env} is set: check the amount yourself")
        out = await rt.executor.run(
            acc,
            [
                Mutation(
                    "POST",
                    "/campaigns",
                    body=body,
                    create=True,
                    read_after="/campaigns/{id}",
                    expect=body,
                    compare={"targeting": same_targeting, EVENTS: _same_ids},
                    show=("budget",),
                    require_plan=needs_plan(override),
                    label=f"create campaign {body['name']!r}",
                )
            ],
            dry_run=dry_run,
            plan_id=plan_id,
            tool="create_campaign",
            warnings=warnings,
            declared=create_spec.kinds,
        )
        return present(out, info)

    @reg.tool(update_spec)
    async def update_campaign(
        campaign_id: str,
        name: str | None = None,
        daily_budget: float | None = None,
        lifetime_budget: float | None = None,
        locations: list[str] | None = None,
        countries: list[str] | None = None,
        excluded_locations: list[str] | None = None,
        platforms: list[Platform] | None = None,
        start: str | None = None,
        end: str | None = None,
        clear_end: bool = False,
        description: str | None = None,
        url_params: str | None = None,
        conversion_event_setting_ids: list[str] | None = None,
        account: str | None = None,
        override: OverCap | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Change a campaign; omitted fields stay as they are. Status is changed with
        set_status. A higher budget or a longer schedule counts as spend: it needs the
        plan_id from the preview. locations/countries replace the whole location list, other
        targeting is kept; on a running campaign that needs a plan_id too. A bare end date
        includes that day; description="" clears it. dry_run=true (default) previews."""
        check_kinds(rt.config, WRITE)
        oid = validate_id(campaign_id, "campaign id")
        _check_lists(
            locations=locations,
            countries=countries,
            excluded_locations=excluded_locations,
            platforms=platforms,
            conversion_event_setting_ids=conversion_event_setting_ids,
        )
        budget = _budget(daily_budget, lifetime_budget)
        if end is not None and clear_end:
            raise GuardError("pass either end or clear_end")
        targeting = _targeting(locations, countries, excluded_locations, platforms)
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = check_text(name, "name", 3, 1000)
        if description is not None:
            body["description"] = description or None
        if url_params is not None:
            body["landing_page_configuration"] = _url_params(url_params)
        if conversion_event_setting_ids is not None:
            body[EVENTS] = _events(conversion_event_setting_ids)
        dates = start is not None or end is not None
        if not (body or budget or targeting or dates or clear_end):
            raise GuardError("nothing to change")
        acc = await rt.accounts.pick(account, mutation=True)
        info = await rt.accounts.info(acc)
        saved = await read_current(rt, acc, "campaign", "/campaigns", oid)
        if EVENTS in body and saved.get("bidding_type") == "conversions":
            raise GuardError("the conversion event is this campaign's goal and cannot be changed")
        spend = False
        if budget:
            require_currency(info)
            field, micros = budget
            caps = rt.config.caps_for(acc.alias)
            saved_budget = saved.get("budget")
            old = as_units((saved_budget or {}).get(field)) if saved_budget else None
            # A different budget type has no comparable old value: treat it as a full raise.
            old = Decimal(0) if old is None else old
            new = as_units(micros)
            spend = new is not None and new > old
            if spend:
                _check_budget_cap(caps, field, micros, override)
            check_increase(FIELDS[field], old, new, caps.max_increase_pct, override)
            body["budget"] = {field: micros}
        if start is not None:
            body["start_time"] = unix_time(start, "start", info.timezone)
            old_start = saved.get("start_time")
            spend = spend or old_start is None or body["start_time"] < old_start
        if end is not None or clear_end:
            old_end = saved.get("end_time")
            new_end = (
                None if end is None else unix_time(end, "end", info.timezone, through=True)
            )
            body["end_time"] = new_end
            longer = new_end is None or (old_end is not None and new_end > old_end)
            spend = spend or (old_end is not None and longer)
        first, last = (body.get(k, saved.get(k)) for k in ("start_time", "end_time"))
        if dates and first and last and last <= first:
            raise GuardError("end must be after start")
        if targeting:
            body["targeting"] = {**_params_only(saved.get("targeting")), **targeting}
        # Wider targeting can raise the real spend of a running campaign up to its budget.
        live_targeting = bool(targeting) and saved.get("status") != "paused"
        watch = ("status", *body)
        out = await rt.executor.run(
            acc,
            [
                Mutation(
                    "POST",
                    f"/campaigns/{oid}",
                    body=body,
                    kinds=SPEND if spend else WRITE,
                    read_path=f"/campaigns/{oid}",
                    watch=watch,
                    assumed=project(saved, watch),
                    expect=body,
                    compare={"targeting": same_targeting, EVENTS: _same_ids},
                    require_plan=True if live_targeting else needs_plan(override),
                    label=f"update campaign {oid}",
                )
            ],
            dry_run=dry_run,
            plan_id=plan_id,
            tool="update_campaign",
            declared=update_spec.kinds,
        )
        return present(out, info)
