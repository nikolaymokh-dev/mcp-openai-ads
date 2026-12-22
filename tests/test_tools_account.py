import pytest

from mcp_openai_ads.config import AccountConfig
from mcp_openai_ads.errors import AdsAPIError

ACCOUNT = {
    "id": "adacct_5",
    "name": "Main",
    "currency_code": "USD",
    "timezone": "UTC",
    "status": "active",
    "review": {"status": "approved"},
    "url": "https://example.com",
    "preview_url": None,
}


async def test_list_accounts(h, mock_api):
    mock_api.get("/ad_account").respond(json=ACCOUNT)
    out = await h.call("list_accounts")
    assert out["accounts"] == [
        {
            "alias": "main",
            "mode": "key",
            "account_id": "adacct_5",
            "name": "Main",
            "currency": "USD",
            "timezone": "UTC",
            "status": "active",
            "review_status": "approved",
        }
    ]
    assert out["default"] == "main"


async def test_list_accounts_reports_per_account_errors(h, mock_api):
    mock_api.get("/ad_account").respond(401, json={"error": {"message": "bad key"}})
    out = await h.call("list_accounts")
    assert out["accounts"][0]["error"]["status"] == 401


async def test_list_accounts_with_partner_key(make_server, mock_api):
    key = "p" * 20
    root = AccountConfig("__partner__", "OPENAI_ADS_PARTNER_KEY", key, partner=True)
    acme = AccountConfig(
        "acme", "OPENAI_ADS_PARTNER_KEY", key, account_id="adacct_1", partner=True
    )
    h = make_server(accounts=(acme,), partner_root=root)
    mock_api.get("/ad_account").respond(json={**ACCOUNT, "id": "adacct_1"})
    mock_api.get("/ad_accounts").respond(
        json={
            "data": [{"id": "adacct_1", "name": "Acme"}, {"id": "adacct_2", "name": "Beta"}],
            "has_more": False,
        }
    )
    out = await h.call("list_accounts")
    assert out["partner_accessible"] == [
        {"account_id": "adacct_1", "name": "Acme", "configured": True},
        {"account_id": "adacct_2", "name": "Beta", "configured": False},
    ]


async def test_list_accounts_without_config(make_server):
    out = await make_server(accounts=()).call("list_accounts")
    assert out["accounts"] == []
    assert "OPENAI_ADS_API_KEY" in out["hint"]


async def test_get_account(h, mock_api):
    mock_api.get("/ad_account").respond(json=ACCOUNT)
    mock_api.get("/ad_account/spend_limit_windows").respond(
        json={"data": [{"id": "w1", "spend_limit_micros": 100_000_000}]}
    )
    me = mock_api.get("/me").respond(403, json={"error": {"message": "oauth only"}})
    out = await h.call("get_account")
    assert out["alias"] == "main"
    assert out["account"]["id"] == "adacct_5"
    assert out["spend_limit_windows"]["data"][0]["spend_limit"] == "100.00 USD"
    assert "me" not in out and not me.called  # /me accepts only Ads OAuth users
    assert out["server"]["spec_version"] == "2.3.0"


async def test_get_account_propagates_auth_error(h, mock_api):
    mock_api.get("/ad_account").respond(401, json={"error": {"message": "bad key"}})
    with pytest.raises(AdsAPIError) as exc:
        await h.call("get_account")
    assert "OPENAI_ADS_API_KEY__MAIN" in exc.value.hint


async def test_list_accounts_refreshes_info(h, mock_api):
    route = mock_api.get("/ad_account").respond(json=ACCOUNT)
    await h.call("list_accounts")
    mock_api.get("/ad_account").respond(json={**ACCOUNT, "status": "paused"})
    out = await h.call("list_accounts")
    assert out["accounts"][0]["status"] == "paused"
    assert route.called


async def test_list_accounts_partner_header_and_errors(make_server, mock_api):
    key = "p" * 20
    root = AccountConfig("__partner__", "OPENAI_ADS_PARTNER_KEY", key, partner=True)
    acme = AccountConfig(
        "acme", "OPENAI_ADS_PARTNER_KEY", key, account_id="adacct_1", partner=True
    )
    h = make_server(accounts=(acme,), partner_root=root)
    mock_api.get("/ad_account").respond(json={**ACCOUNT, "id": "adacct_1"})
    listing = mock_api.get("/ad_accounts").respond(
        json={
            "data": [{"id": f"adacct_{i}", "name": "A"} for i in range(200)],
            "has_more": True,
            "last_id": "adacct_199",
        }
    )
    out = await h.call("list_accounts")
    assert out["partner_has_more"] is True and out["partner_next_after"] == "adacct_199"
    assert "openai-ad-account" not in listing.calls.last.request.headers

    mock_api.get("/ad_accounts").respond(500, json={"error": {"message": "boom"}})
    out = await h.call("list_accounts")
    assert "partner_accessible_error" in out


async def test_no_accounts_hint_mentions_partner(make_server):
    out = await make_server(accounts=()).call("list_accounts")
    assert "OPENAI_ADS_PARTNER_KEY" in out["hint"]
    assert "OPENAI_ADS_PARTNER_ACCOUNTS" in out["hint"]
