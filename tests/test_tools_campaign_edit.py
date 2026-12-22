import json
from decimal import Decimal

import httpx
import pytest

from mcp_openai_ads.config import Caps
from mcp_openai_ads.errors import GuardError

OVER = "CONFIRM_OVER_CAP"
SAVED = {
    "id": "cmpn_1",
    "name": "Brand",
    "status": "active",
    "bidding_type": "clicks",
    "budget": {"daily_spend_limit_micros": 100_000_000},
    "end_time": 1_800_000_000,
    "targeting": {
        "locations": {"include": [{"id": "1000234", "name": "Canada", "type": "country"}]},
        "excluded_custom_audiences": {"ids": ["aud_1"]},
        "platforms": {"included": ["web"]},
    },
}


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(
        json={"id": "adacct_5", "currency_code": "USD", "timezone": "Asia/Tashkent"}
    )


def sent(route):
    return json.loads(route.calls.last.request.content)


async def test_create_campaign_is_paused_and_verified(h, mock_api):
    write = mock_api.post("/campaigns").respond(json={"id": "cmpn_9"})
    mock_api.get("/campaigns/cmpn_9").respond(
        json={
            "id": "cmpn_9", "name": "Promo", "status": "paused", "bidding_type": "clicks",
            "budget": {"daily_spend_limit_micros": 50_000_000},
            "start_time": 1_799_521_200, "end_time": 1_802_264_400,
            "targeting": {"locations": {"include": [{"id": "1000234", "name": "Canada"}]}},
        }
    )
    args = dict(name="Promo", daily_budget=50, locations=["1000234"], start="2027-01-10",
                end="2027-02-10T18:00")
    plan = await h.call("create_campaign", **args)
    assert plan["dry_run"] is True and plan["kinds"] == ["write"] and not write.called
    assert plan["changes"][0]["diff"]["budget"]["to"]["daily_spend_limit"] == "50.00 USD"
    out = await h.call("create_campaign", **args, dry_run=False)
    assert out["results"][0]["verified"] is True
    body = sent(write)
    assert body == {
        "name": "Promo",
        "status": "paused",
        "budget": {"daily_spend_limit_micros": 50_000_000},
        "bidding_type": "clicks",
        "start_time": 1_799_521_200,  # 2027-01-10 00:00 in Tashkent (+05:00)
        "end_time": 1_802_264_400,  # 2027-02-10 18:00 in Tashkent
        "targeting": {"locations": {"include": [{"id": "1000234"}]}},
    }
    assert write.calls.last.request.headers["idempotency-key"].startswith("mcp-")


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(name="ok name"), "exactly one"),
        (dict(name="ok name", daily_budget=5, lifetime_budget=5), "exactly one"),
        (dict(name="ab", daily_budget=5), "3"),
        (dict(name="ok name", daily_budget=0.5), "at least 1"),
        (dict(name="ok name", daily_budget=5, bidding_type="conversions"), "conversion_event"),
        (dict(name="ok name", daily_budget=5, bidding_type="conversions",
              conversion_event_setting_ids=["c1", "c2"]), "exactly one"),
        (dict(name="ok name", daily_budget=5, conversion_event_setting_ids=["c1", "c1"]),
         "distinct"),
        (dict(name="ok name", daily_budget=5, conversion_event_setting_ids=[]), "empty"),
        (dict(name="ok name", daily_budget=5, start="2027-02-01", end="2027-01-01"), "after"),
        (dict(name="ok name", daily_budget=5, start="tomorrow"), "start"),
        (dict(name="ok name", daily_budget=5, countries=["Canada"]), "two-letter"),
    ],
)
async def test_create_campaign_invalid(h, mock_api, kwargs, message):
    with pytest.raises(GuardError, match=message):
        await h.call("create_campaign", **kwargs)


async def test_create_over_cap_needs_override_and_plan(make_server, mock_api):
    h = make_server(caps=Caps(max_daily_budget=Decimal(100)))
    write = mock_api.post("/campaigns").respond(json={"id": "cmpn_9"})
    mock_api.get("/campaigns/cmpn_9").respond(json={"id": "cmpn_9"})
    args = dict(name="Big one", daily_budget=101)
    with pytest.raises(GuardError, match="MAX_DAILY_BUDGET"):
        await h.call("create_campaign", **args)
    # The override alone must not let the model skip the preview.
    with pytest.raises(GuardError, match="needs confirmation"):
        await h.call("create_campaign", **args, override=OVER, dry_run=False)
    plan = await h.call("create_campaign", **args, override=OVER)
    await h.call("create_campaign", **args, override=OVER, dry_run=False, plan_id=plan["plan_id"])
    assert write.call_count == 1


async def test_missing_currency_blocks_money(h, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5"})
    with pytest.raises(GuardError, match="currency"):
        await h.call("create_campaign", name="Promo", daily_budget=5)


async def test_no_location_warns(h):
    out = await h.call("create_campaign", name="Promo", daily_budget=5)
    assert any("location" in w for w in out["warnings"])


async def test_budget_decrease_is_plain_write(h, mock_api):
    after = {**SAVED, "budget": {"daily_spend_limit_micros": 80_000_000}}
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[httpx.Response(200, json=x) for x in (SAVED, SAVED, after)]
    )
    write = mock_api.post("/campaigns/cmpn_1").respond(json={})
    out = await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=80, dry_run=False)
    assert out["kinds"] == ["write"] and out["results"][0]["verified"] is True
    assert sent(write) == {"budget": {"daily_spend_limit_micros": 80_000_000}}


async def test_budget_increase_is_spend(h, mock_api, make_server):
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    write = mock_api.post("/campaigns/cmpn_1").respond(json={})
    plan = await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=150)
    assert "spend" in plan["kinds"] and plan["plan_id"]
    with pytest.raises(GuardError, match="needs confirmation"):
        await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=150, dry_run=False)
    with pytest.raises(GuardError, match="MAX_INCREASE_PCT"):
        await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=151)
    with pytest.raises(GuardError, match="ENABLE_SPEND"):
        await make_server(enable_spend=False).call(
            "update_campaign", campaign_id="cmpn_1", daily_budget=101
        )
    assert not write.called


async def test_switching_budget_type_cannot_dodge_the_increase_limit(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    with pytest.raises(GuardError, match="MAX_INCREASE_PCT"):
        await h.call("update_campaign", campaign_id="cmpn_1", lifetime_budget=100_000)


@pytest.mark.parametrize("kwargs", [dict(end="2030-01-01"), dict(clear_end=True)])
async def test_longer_schedule_is_spend(h, mock_api, kwargs):
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    plan = await h.call("update_campaign", campaign_id="cmpn_1", **kwargs)
    assert "spend" in plan["kinds"]


async def test_targeting_update_keeps_the_rest(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(json={**SAVED, "status": "paused"})
    write = mock_api.post("/campaigns/cmpn_1").respond(json={})
    await h.call("update_campaign", campaign_id="cmpn_1", locations=["2001949"], dry_run=False)
    assert sent(write)["targeting"] == {
        "locations": {"include": [{"id": "2001949"}]},
        "excluded_custom_audiences": {"ids": ["aud_1"]},
        "platforms": {"included": ["web"]},
    }


async def test_update_needs_a_change(h, mock_api):
    with pytest.raises(GuardError, match="nothing to change"):
        await h.call("update_campaign", campaign_id="cmpn_1")


async def test_update_draft_is_explained(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(404, json={"error": {"message": "Not found"}})
    mock_api.get("/campaigns").respond(json={"data": [{"id": "cmpn_1", "is_draft": True}]})
    with pytest.raises(GuardError, match="draft"):
        await h.call("update_campaign", campaign_id="cmpn_1", name="New name")


async def test_concurrent_change_cannot_hide_a_raise(make_server, mock_api):
    h = make_server(enable_spend=False)
    lowered = {**SAVED, "budget": {"daily_spend_limit_micros": 10_000_000}}
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[httpx.Response(200, json=SAVED), httpx.Response(200, json=lowered)]
    )
    write = mock_api.post("/campaigns/cmpn_1").respond(json={})
    with pytest.raises(GuardError, match="changed while"):
        await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=90, dry_run=False)
    assert not write.called


@pytest.mark.parametrize(
    "returned, verified",
    [
        ({"include": [{"id": "1", "type": "country", "country_code": "KZ"}]}, True),
        ({"countries": ["KZ"]}, True),
        ({"include": [{"id": "1000234", "type": "country", "country_code": "UZ"}]}, False),
    ],
)
async def test_targeting_is_really_verified(h, mock_api, returned, verified):
    paused = {**SAVED, "status": "paused"}
    after = {**paused, "targeting": {**SAVED["targeting"], "locations": returned}}
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[httpx.Response(200, json=x) for x in (paused, paused, after)]
    )
    mock_api.post("/campaigns/cmpn_1").respond(json={})
    out = await h.call("update_campaign", campaign_id="cmpn_1", countries=["kz"], dry_run=False)
    assert out["results"][0]["verified"] is verified


async def test_schedule_is_shown_and_verified_on_create(h, mock_api):
    mock_api.post("/campaigns").respond(json={"id": "cmpn_9"})
    mock_api.get("/campaigns/cmpn_9").respond(
        json={"id": "cmpn_9", "name": "Promo", "status": "paused", "bidding_type": "clicks",
              "budget": {"daily_spend_limit_micros": 5_000_000}, "end_time": None}
    )
    args = dict(name="Promo", daily_budget=5, end="2027-01-31")
    plan = await h.call("create_campaign", **args)
    # A bare end date includes that day.
    assert plan["changes"][0]["diff"]["end_time"]["to"] == "2027-02-01T00:00:00+05:00"
    out = await h.call("create_campaign", **args, dry_run=False)
    assert out["results"][0]["verified"] is False  # the API dropped the end date


@pytest.mark.parametrize(
    "kwargs", [dict(end=""), dict(start=" "), dict(excluded_locations=[]), dict(locations=[])]
)
async def test_blank_values_are_refused(h, mock_api, kwargs):
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    with pytest.raises(GuardError):
        await h.call("update_campaign", campaign_id="cmpn_1", name="New name", **kwargs)
    with pytest.raises(GuardError):
        await h.call("create_campaign", name="Promo", daily_budget=5, **kwargs)


async def test_targeting_of_a_running_campaign_needs_a_plan(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    with pytest.raises(GuardError, match="needs confirmation"):
        await h.call("update_campaign", campaign_id="cmpn_1", countries=["US"], dry_run=False)


async def test_decrease_above_the_cap_is_allowed(make_server, mock_api):
    h = make_server(caps=Caps(max_daily_budget=Decimal(50)))
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    out = await h.call("update_campaign", campaign_id="cmpn_1", daily_budget=60)
    assert out["kinds"] == ["write"]


async def test_no_cap_configured_warns(h):
    out = await h.call("create_campaign", name="Promo", daily_budget=1_000_000)
    assert any("OPENAI_ADS_MAX_DAILY_BUDGET" in w for w in out["warnings"])


async def test_repeated_create_returning_live_object_warns(h, mock_api):
    mock_api.post("/campaigns").respond(json={"id": "cmpn_9"})
    mock_api.get("/campaigns/cmpn_9").respond(json={"id": "cmpn_9", "status": "active"})
    out = await h.call("create_campaign", name="Promo", daily_budget=5, dry_run=False)
    assert "already existed" in out["results"][0]["warning"]


async def test_compact_end_date_includes_the_day_too(h):
    out = await h.call("create_campaign", name="Promo", daily_budget=5, end="20270131")
    assert out["changes"][0]["diff"]["end_time"]["to"] == "2027-02-01T00:00:00+05:00"


@pytest.mark.parametrize(
    "saved, wanted",
    [
        ({"countries": ["UZ"]}, {"include": [{"id": "235"}]}),
        (
            {"include": [{"id": "235", "type": "country", "country_code": "UZ"}]},
            {"countries": ["UZ"], "include": [{"id": "235"}]},
        ),
    ],
)
def test_same_place_in_another_form(saved, wanted):
    from mcp_openai_ads.tools.campaign_edit import same_targeting

    # An id cannot be proven equal to a bare country code; the same place given twice can.
    expected = "include" in saved
    assert same_targeting({"locations": saved}, {"locations": wanted}) is expected


UTM = "utm_source=chatgpt&utm_campaign=promo&utm_content={ad_id}"


async def test_url_params_on_create_and_update(h, mock_api):
    out = await h.call("create_campaign", name="Promo", daily_budget=5, url_params=UTM)
    change = out["changes"][0]
    config = {"query_string_template": UTM}
    assert change["request"]["body"]["landing_page_configuration"] == config
    assert change["diff"]["landing_page_configuration"]["to"] == config
    mock_api.get("/campaigns/cmpn_1").respond(json=SAVED)
    out = await h.call("update_campaign", campaign_id="cmpn_1", url_params=UTM)
    assert out["changes"][0]["request"]["body"] == {"landing_page_configuration": config}


@pytest.mark.parametrize("bad", ["", "?utm_source=x", "utm_source=a b", "https://x.uz/?a=1", "abc"])
async def test_url_params_invalid(h, bad):
    with pytest.raises(GuardError, match="url_params"):
        await h.call("create_campaign", name="Promo", daily_budget=5, url_params=bad)


async def test_clicks_campaign_tracks_conversion_events(h, mock_api):
    out = await h.call("create_campaign", name="Promo", daily_budget=30,
                       conversion_event_setting_ids=["ces_1", "ces_2"])
    body = out["changes"][0]["request"]["body"]
    assert body["bidding_type"] == "clicks"
    assert body["conversion_event_setting_ids"] == ["ces_1", "ces_2"]
    assert not any("conversion event" in w for w in out["warnings"])
    out = await h.call("create_campaign", name="Promo", daily_budget=30)
    assert any("conversion event" in w for w in out["warnings"])


async def test_update_conversion_events_in_any_order(h, mock_api):
    ids = ["ces_1", "ces_2"]
    mock_api.get("/campaigns/cmpn_1").respond(
        json={**SAVED, "conversion_event_setting_ids": ids[::-1]}
    )
    write = mock_api.post("/campaigns/cmpn_1").respond(json={})
    out = await h.call("update_campaign", campaign_id="cmpn_1",
                       conversion_event_setting_ids=ids, dry_run=False)
    assert sent(write) == {"conversion_event_setting_ids": ids}
    assert out["results"][0]["verified"] is True


async def test_update_events_refused_when_they_are_the_goal(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(json={**SAVED, "bidding_type": "conversions"})
    with pytest.raises(GuardError, match="goal"):
        await h.call("update_campaign", campaign_id="cmpn_1",
                     conversion_event_setting_ids=["ces_1"])


@pytest.mark.parametrize("budget, warned", [(24, True), (25, False)])
async def test_small_daily_budget_warning(h, budget, warned):
    out = await h.call("create_campaign", name="Promo", daily_budget=budget)
    assert any("25 USD" in w for w in out["warnings"]) is warned
