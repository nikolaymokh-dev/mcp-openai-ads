import httpx
import pytest

from mcp_openai_ads.errors import AdsAPIError, GuardError


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(
        json={"id": "adacct_5", "currency_code": "USD", "timezone": "Asia/Tashkent"}
    )


CAMPAIGN = {
    "id": "cmpn_1",
    "name": "Brand",
    "status": "paused",
    "is_draft": True,
    "objective": "clicks",
    "bidding_type": "clicks",
    "budget": {"daily_spend_limit_micros": 50_000_000},
    "serving_issues": [{"code": "campaign_not_active"}],
    "targeting": {"locations": {"include": [{"id": "1000234"}]}},
}


def page(*items, **extra):
    return {"data": list(items), "has_more": False, **extra}


async def test_list_campaigns_is_compact(h, mock_api):
    route = mock_api.get("/campaigns").respond(json=page(CAMPAIGN))
    out = await h.call("list_campaigns", name="Bra", limit=10)
    row = out["campaigns"][0]
    assert row["is_draft"] is True and row["serving_issues"] == ["campaign_not_active"]
    assert row["budget"]["daily_spend_limit"] == "50.00 USD"
    assert "targeting" not in row
    assert out["account"] == "main" and out["has_more"] is False
    params = route.calls.last.request.url.params
    assert params.get_list("include[]") == ["serving_issues"]  # the API rejects bare arrays
    assert params["name"] == "Bra" and params["limit"] == "10"


async def test_list_campaigns_full_and_cursor(h, mock_api):
    route = mock_api.get("/campaigns").respond(
        json={"data": [CAMPAIGN], "has_more": True, "last_id": "cmpn_1"}
    )
    out = await h.call("list_campaigns", full=True, limit=1, after="cmpn_0")
    assert "targeting" in out["campaigns"][0]
    assert out["has_more"] is True and out["next_after"] == "cmpn_1"
    assert route.calls.last.request.url.params["after"] == "cmpn_0"


async def test_list_children_filter_by_parent(h, mock_api):
    groups = mock_api.get("/ad_groups").respond(
        json=page({"id": "adgrp_1", "bidding_config": {"max_bid_micros": 1_500_000}})
    )
    ads = mock_api.get("/ads").respond(
        json=page({"id": "ad_1", "creative": {"title": "T", "body": "B", "file_id": "f"}})
    )
    out = await h.call("list_ad_groups", campaign_id="cmpn_1")
    assert out["ad_groups"][0]["bidding_config"]["max_bid"] == "1.50 USD"
    assert groups.calls.last.request.url.params["campaign_id"] == "cmpn_1"
    out = await h.call("list_ads", ad_group_id="adgrp_1")
    assert out["ads"][0]["creative"] == {"title": "T", "body": "B"}
    assert ads.calls.last.request.url.params["ad_group_id"] == "adgrp_1"


@pytest.mark.parametrize("limit", [0, 501])
async def test_list_limit_checked_locally(h, mock_api, limit):
    with pytest.raises(GuardError, match="limit"):
        await h.call("list_ads", limit=limit)
    assert not mock_api.calls


async def test_bad_parent_id_rejected(h, mock_api):
    with pytest.raises(GuardError, match="invalid campaign id"):
        await h.call("list_ad_groups", campaign_id="../x")
    assert not mock_api.calls


async def test_get_returns_full_object(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(json={**CAMPAIGN, "is_draft": False})
    out = await h.call("get_campaign", campaign_id="cmpn_1")
    assert out["campaign"]["targeting"]
    assert out["campaign"]["budget"]["daily_spend_limit"] == "50.00 USD"
    assert "note" not in out


async def test_get_draft_campaign_falls_back_to_listing(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").respond(404, json={"error": {"message": "Not found"}})
    mock_api.get("/campaigns").respond(json=page({"id": "cmpn_0", "is_draft": True}, CAMPAIGN))
    out = await h.call("get_campaign", campaign_id="cmpn_1")
    assert out["campaign"]["name"] == "Brand" and "draft" in out["note"]


async def test_get_missing_campaign_keeps_404(h, mock_api):
    mock_api.get("/campaigns/cmpn_9").respond(404, json={"error": {"message": "Not found"}})
    mock_api.get("/campaigns").respond(json=page(CAMPAIGN))
    with pytest.raises(AdsAPIError) as exc:
        await h.call("get_campaign", campaign_id="cmpn_9")
    assert exc.value.status == 404


async def test_get_ad_group_and_ad(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").respond(json={"id": "adgrp_1"})
    mock_api.get("/ads/ad_1").respond(json={"id": "ad_1"})
    assert (await h.call("get_ad_group", ad_group_id="adgrp_1"))["ad_group"]["id"] == "adgrp_1"
    assert (await h.call("get_ad", ad_id="ad_1"))["ad"]["id"] == "ad_1"


@pytest.mark.parametrize("status", [404, 409])
async def test_ad_review_survives_missing_crawl(h, mock_api, status):
    mock_api.get("/ads/ad_1").respond(
        json={"id": "ad_1", "review_status": "rejected", "review": {"status": "rejected"},
              "creative": {"title": "T"}}
    )
    mock_api.get("/ads/ad_1/landing_page_crawl").mock(
        return_value=httpx.Response(status, json={"error": {"message": "none"}})
    )
    out = await h.call("get_ad_review", ad_id="ad_1")
    assert out["review"]["status"] == "rejected" and "creative" not in out
    assert out["landing_page_crawl"]["unavailable"]["status"] == status
