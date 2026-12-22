import json

import pytest

from mcp_openai_ads.errors import GuardError


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(
        json={"id": "adacct_5", "currency_code": "USD", "timezone": "Asia/Tashkent"}
    )


EMPTY = {"data": [], "has_more": False, "last_id": None}


async def test_account_insights_request(h, mock_api):
    route = mock_api.get("/ad_account/insights").respond(
        json={
            "data": [{"campaign_id": "cmpn_1", "spend_micros": 2_500_000}],
            "has_more": True,
            "last_id": "row1",
        }
    )
    out = await h.call(
        "get_insights",
        since="2026-12-01",
        until="2026-12-07",
        aggregation_level="campaign",
        time_granularity="daily",
        fields=["campaign.id", "campaign.spend_micros"],
        filters=[{"field": "campaign.clicks", "operator": "GREATER_THAN", "value": 0}],
        sort=[{"field": "campaign.clicks", "direction": "desc"}],
        segment="country",
    )
    q = route.calls.last.request.url.params
    assert json.loads(q["time_ranges[]"]) == {
        "type": "date_range", "since": "2026-12-01", "until": "2026-12-07",
    }
    assert q.get_list("fields[]") == ["campaign.id", "campaign.spend_micros"]
    assert json.loads(q["filters[]"])["operator"] == "GREATER_THAN"
    assert json.loads(q["sort[]"])["direction"] == "desc"
    assert q["segments[]"] == "country" and q["time_granularity"] == "daily"
    assert out["rows"][0]["spend"] == "2.50 USD"
    assert out["has_more"] is True and out["next_after"] == "row1"


@pytest.mark.parametrize(
    "level, oid, path",
    [
        ("campaign", "cmpn_1", "/campaigns/cmpn_1/insights"),
        ("ad_group", "adgrp_1", "/ad_groups/adgrp_1/insights"),
        ("ad", "ad_1", "/ads/ad_1/insights"),
    ],
)
async def test_object_insights_path(h, mock_api, level, oid, path):
    route = mock_api.get(path).respond(json=EMPTY)
    out = await h.call("get_insights", since="2026-12-01", level=level, id=oid)
    q = route.calls.last.request.url.params
    assert "until" not in json.loads(q["time_ranges[]"]) and q["time_granularity"] == "none"
    assert out["rows"] == [] and "no delivery" in out["note"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(since="01.12.2026"), "YYYY-MM-DD"),
        (dict(since="2026-12-07", until="2026-12-01"), "after"),
        (dict(since="2026-12-01", level="ad"), "id is required"),
        (dict(since="2026-12-01", id="ad_1"), "takes no id"),
        (dict(since="2026-12-01", level="ad", id="ad_1", aggregation_level="campaign"), "below"),
        (dict(since="2026-12-01", segment="country", time_granularity="hourly"), "hourly"),
        (dict(since="2026-12-01", limit=2001), "limit"),
    ],
)
async def test_invalid_arguments(h, mock_api, kwargs, message):
    with pytest.raises(GuardError, match=message):
        await h.call("get_insights", **kwargs)
    assert not mock_api.calls


async def test_insights_group_can_be_disabled(make_server):
    assert "get_insights" not in make_server(tool_groups=frozenset({"core"})).names
