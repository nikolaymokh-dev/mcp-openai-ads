import json
from decimal import Decimal

import httpx
import pytest

from mcp_openai_ads.config import Caps
from mcp_openai_ads.errors import GuardError

OVER = "CONFIRM_OVER_CAP"
CLICK = {
    "id": "adgrp_1", "name": "Promo", "status": "active",
    "bidding_config": {
        "billing_event_type": "click", "strategy": "fixed_bid", "max_bid_micros": 1_000_000,
        "custom_audience_bid_multipliers": [
            {"custom_audience_id": "aud_1", "bid_multiplier_micros": 2_000_000}
        ],
    },
}


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5", "currency_code": "USD"})


def sent(route):
    return json.loads(route.calls.last.request.content)


async def test_create_with_click_bid(h, mock_api):
    write = mock_api.post("/ad_groups").respond(json={"id": "adgrp_9"})
    mock_api.get("/ad_groups/adgrp_9").respond(json={"id": "adgrp_9"})
    await h.call(
        "create_ad_group", campaign_id="cmpn_1", name="Promo", billing_event="click",
        max_bid=1.5, context_hints=["car insurance"], dry_run=False,
    )
    assert sent(write) == {
        "campaign_id": "cmpn_1",
        "name": "Promo",
        "status": "paused",
        "bidding_config": {
            "billing_event_type": "click", "strategy": "fixed_bid", "max_bid_micros": 1_500_000,
        },
        "context_hints": ["car insurance"],
    }


async def test_impression_bid_is_cpm(make_server, mock_api):
    h = make_server(caps=Caps(max_bid=Decimal(60)))
    write = mock_api.post("/ad_groups").respond(json={"id": "adgrp_9"})
    mock_api.get("/ad_groups/adgrp_9").respond(json={"id": "adgrp_9"})
    args = dict(campaign_id="cmpn_1", name="Reach", billing_event="impression")
    out = await h.call("create_ad_group", **args, max_bid=60, dry_run=False)
    assert sent(write)["bidding_config"]["max_bid_micros"] == 60_000  # per one impression
    assert any("1000 impressions" in w for w in out["warnings"])
    with pytest.raises(GuardError, match="MAX_BID"):
        await h.call("create_ad_group", **args, max_bid=61)


async def test_auto_bid_with_a_cap_needs_override(make_server, mock_api):
    h = make_server(caps=Caps(max_bid=Decimal(2)))
    args = dict(campaign_id="cmpn_1", name="Auto", billing_event="click")
    with pytest.raises(GuardError, match=OVER):
        await h.call("create_ad_group", **args)
    out = await h.call("create_ad_group", **args, override=OVER)
    assert out["plan_id"]
    assert "strategy" not in out["changes"][0]["request"]["body"]["bidding_config"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(max_bid=1, target_cpc=1), "one of"),
        (dict(max_bid=0), "positive"),
        (dict(billing_event="impression", target_cpc=1), "click"),
        (dict(billing_event="impression", max_bid="0.0001"), "precis"),
        (dict(context_hints=[" "]), "context_hints"),
    ],
)
async def test_create_invalid(h, mock_api, kwargs, message):
    args = {"campaign_id": "cmpn_1", "name": "Promo", "billing_event": "click", **kwargs}
    with pytest.raises(GuardError, match=message):
        await h.call("create_ad_group", **args)


async def test_bid_decrease_is_write_and_keeps_multipliers(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    write = mock_api.post("/ad_groups/adgrp_1").respond(json={})
    out = await h.call("update_ad_group", ad_group_id="adgrp_1", max_bid=0.8, dry_run=False)
    assert out["kinds"] == ["write"]
    assert sent(write)["bidding_config"] == {
        "billing_event_type": "click", "max_bid_micros": 800_000,
        "custom_audience_bid_multipliers":
            CLICK["bidding_config"]["custom_audience_bid_multipliers"],
    }


async def test_bid_increase_is_spend(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    plan = await h.call("update_ad_group", ad_group_id="adgrp_1", max_bid=1.5)
    assert "spend" in plan["kinds"] and plan["plan_id"]
    with pytest.raises(GuardError, match="MAX_INCREASE_PCT"):
        await h.call("update_ad_group", ad_group_id="adgrp_1", max_bid=1.51)


@pytest.mark.parametrize("kwargs", [dict(auto_bid="clicks"), dict(target_cpc=0.5)])
async def test_strategy_change_needs_override(h, mock_api, kwargs):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    with pytest.raises(GuardError, match=OVER):
        await h.call("update_ad_group", ad_group_id="adgrp_1", **kwargs)
    plan = await h.call("update_ad_group", ad_group_id="adgrp_1", **kwargs, override=OVER)
    assert "spend" in plan["kinds"]


async def test_auto_bid_picks_strategy_for_clicks(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    plan = await h.call(
        "update_ad_group", ad_group_id="adgrp_1", auto_bid="clicks", override=OVER
    )
    config = plan["changes"][0]["request"]["body"]["bidding_config"]
    assert config["strategy"] == "maximize_clicks" and "max_bid_micros" not in config


async def test_target_update_uses_saved_strategy(h, mock_api):
    saved = {
        "id": "adgrp_1",
        "bidding_config": {
            "billing_event_type": "click", "target_strategy": "target_cpa",
            "target_micros": 10_000_000,
        },
    }
    lower = {**saved, "bidding_config": {**saved["bidding_config"], "target_micros": 9_000_000}}
    mock_api.get("/ad_groups/adgrp_1").mock(
        side_effect=[httpx.Response(200, json=x) for x in (saved, saved, lower)]
    )
    write = mock_api.post("/ad_groups/adgrp_1").respond(json={})
    out = await h.call("update_ad_group", ad_group_id="adgrp_1", target_cpa=9, dry_run=False)
    assert out["kinds"] == ["write"] and out["results"][0]["verified"] is True
    assert sent(write)["bidding_config"] == {
        "billing_event_type": "click", "strategy": "target_cpa", "target_micros": 9_000_000,
    }


async def test_rename_does_not_touch_bids(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    write = mock_api.post("/ad_groups/adgrp_1").respond(json={})
    await h.call("update_ad_group", ad_group_id="adgrp_1", name="Promo 2", dry_run=False)
    assert sent(write) == {"name": "Promo 2"}


async def test_target_bid_create_is_verified(h, mock_api):
    mock_api.post("/ad_groups").respond(json={"id": "adgrp_9"})
    mock_api.get("/ad_groups/adgrp_9").respond(
        json={"id": "adgrp_9", "name": "Promo", "status": "paused",
              "bidding_config": {"billing_event_type": "click", "strategy": None,
                                 "target_strategy": "target_cpc", "target_micros": 1_000_000}}
    )
    out = await h.call("create_ad_group", campaign_id="cmpn_1", name="Promo",
                       billing_event="click", target_cpc=1, dry_run=False)
    assert out["results"][0]["verified"] is True


async def test_auto_bid_goal_is_explicit(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json=CLICK)
    plan = await h.call(
        "update_ad_group", ad_group_id="adgrp_1", auto_bid="conversions", override=OVER
    )
    config = plan["changes"][0]["request"]["body"]["bidding_config"]
    assert config["strategy"] == "maximize_conversions"
    impression = {"billing_event_type": "impression", "max_bid_micros": 60_000}
    mock_api.get("/ad_groups/adgrp_1").respond(json={**CLICK, "bidding_config": impression})
    with pytest.raises(GuardError, match="impression"):
        await h.call("update_ad_group", ad_group_id="adgrp_1", auto_bid="clicks", override=OVER)
    # Shown as the CPM the max_bid parameter takes, not as the price of one impression.
    plan = await h.call("update_ad_group", ad_group_id="adgrp_1", max_bid=50)
    shown = plan["changes"][0]["diff"]["bidding_config"]
    assert shown["from"]["max_bid"] == "60.00 USD per 1000 impressions"
    assert shown["to"]["max_bid"] == "50.00 USD per 1000 impressions"


async def test_fixed_click_bid_may_become_an_average(h):
    args = dict(campaign_id="cmpn_1", name="Promo", billing_event="click")
    out = await h.call("create_ad_group", **args, max_bid=0.1)
    assert any("average" in w for w in out["warnings"])
    out = await h.call("create_ad_group", **args, target_cpc=0.1)
    assert not out["warnings"]
