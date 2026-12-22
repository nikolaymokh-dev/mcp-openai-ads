import pytest

from mcp_openai_ads.config import AccountConfig, load_config
from mcp_openai_ads.errors import GuardError


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(
        json={"id": "adacct_5", "currency_code": "USD", "timezone": "Asia/Tashkent"}
    )



async def test_geo_lookup_hint_when_empty(h, mock_api):
    mock_api.get("/geo_lookup/search").respond(json={"count": 0, "results": []})
    out = await h.call("geo_lookup", query="Tashkent")
    assert out["results"] == [] and "country" in out["hint"]


async def test_geo_lookup_drops_nulls(h, mock_api):
    mock_api.get("/geo_lookup/search").respond(
        json={"results": [{"id": "1", "name": "Canada", "region_code": None}]}
    )
    out = await h.call("geo_lookup", query=" Canada ", limit=5)
    assert out["results"] == [{"id": "1", "name": "Canada"}]


async def test_audit_logs_keep_only_real_changes(h, mock_api):
    route = mock_api.get("/audit_logs").respond(
        json={
            "data": [
                {
                    "id": "a1",
                    "ad_id": None,
                    "audit_log_type": "create_ad",
                    "changes": {
                        "name": {"before": None, "after": "Ad 1"},
                        "status": None,
                        "daily_budget_micros": {"before": 1_000_000, "after": 2_000_000},
                    },
                }
            ],
            "has_more": False,
        }
    )
    out = await h.call("get_audit_logs", campaign_id="cmpn_1", limit=5)
    assert out["entries"][0] == {
        "id": "a1",
        "audit_log_type": "create_ad",
        "changes": {
            "name": {"before": None, "after": "Ad 1"},
            "daily_budget_micros": {"before": 1_000_000, "after": 2_000_000},
        },
    }
    q = route.calls.last.request.url.params
    assert q["campaign_id"] == "cmpn_1" and q["order"] == "desc"


async def test_api_get(h, mock_api):
    route = mock_api.get("/campaigns").respond(json={"data": [{"bid_micros": 1_000_000}]})
    out = await h.call("api_get", path="/v1/campaigns", params={"include[]": ["serving_issues"]})
    assert out["response"]["data"][0]["bid"] == "1.00 USD"
    assert route.calls.last.request.url.params["include[]"] == "serving_issues"


async def test_api_get_truncates_huge_answers(h, mock_api):
    mock_api.get("/campaigns").respond(json={"data": ["x" * 60_000]})
    out = await h.call("api_get", path="/campaigns")
    assert out["truncated"] is True and len(out["response_text"]) < 41_000


@pytest.mark.parametrize(
    "path, message",
    [
        ("/lead_sync_subscriptions", "group 'leads'"),
        ("/v1/custom_audiences/x_1", "group 'audiences'"),
        ("/partner_data/uploads/u_1", "group 'admin'"),
        ("/campaigns/../lead_sync_subscriptions", "invalid API path"),
        ("https://evil.example/x", "invalid API path"),
    ],
)
async def test_api_get_respects_groups_and_paths(make_server, mock_api, path, message):
    h = make_server(tool_groups=frozenset({"core", "insights"}))
    with pytest.raises(GuardError, match=message):
        await h.call("api_get", path=path)
    assert not mock_api.calls


async def test_partner_reads_verify_the_account_once(make_server, mock_api):
    acc = AccountConfig("acme", "OPENAI_ADS_PARTNER_KEY", "p" * 20, "adacct_1", True)
    h = make_server(accounts=(acc,))
    check = mock_api.get("/ad_account").respond(json={"id": "adacct_OTHER"})
    listing = mock_api.get("/campaigns").respond(json={"data": []})
    with pytest.raises(GuardError, match="OpenAI-Ad-Account"):
        await h.call("list_campaigns")
    assert check.called and not listing.called
    mock_api.get("/ad_account").respond(json={"id": "adacct_1"})
    await h.call("list_campaigns")
    before = check.call_count
    await h.call("list_campaigns")
    assert check.call_count == before


def test_new_tools_are_read_only():
    from mcp_openai_ads.server import build_server

    srv = build_server(load_config({"OPENAI_ADS_API_KEY": "k" * 20}))
    assert {s.min_kind.value for s in srv.registrar.registered.values()} == {"read"}


@pytest.mark.parametrize("path", ["/ad_account/insights", "/v1/campaigns/cmpn_1/insights"])
async def test_api_get_respects_disabled_insights(make_server, mock_api, path):
    h = make_server(tool_groups=frozenset({"core"}))
    with pytest.raises(GuardError, match="group 'insights'"):
        await h.call("api_get", path=path)
    assert not mock_api.calls
