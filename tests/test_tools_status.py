import httpx
import pytest

from mcp_openai_ads.config import AccountConfig
from mcp_openai_ads.errors import AdsAPIError, GuardError


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5", "currency_code": "USD"})


def obj(oid, status):
    return httpx.Response(200, json={"id": oid, "status": status})


async def test_pause_campaigns_dry_run_dedups_ids(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "active"))
    mock_api.get("/campaigns/cmpn_2").mock(return_value=obj("cmpn_2", "active"))
    out = await h.call(
        "set_status", entity="campaign", status="paused", ids=["cmpn_1", "cmpn_2", "cmpn_1"]
    )
    assert out["dry_run"] is True and out["plan_id"] is None
    assert [c["request"]["path"] for c in out["changes"]] == [
        "/campaigns/cmpn_1/pause",
        "/campaigns/cmpn_2/pause",
    ]


async def test_activate_ad_group_flow(h, mock_api):
    mock_api.get("/ad_groups/adgrp_1").mock(
        side_effect=[obj("adgrp_1", "paused"), obj("adgrp_1", "paused"), obj("adgrp_1", "active")]
    )
    write = mock_api.post("/ad_groups/adgrp_1/activate").respond(json={})
    plan = await h.call("set_status", entity="ad_group", status="active", ids=["adgrp_1"])
    assert "spend" in plan["kinds"] and plan["warnings"]
    out = await h.call(
        "set_status",
        entity="ad_group",
        status="active",
        ids=["adgrp_1"],
        dry_run=False,
        plan_id=plan["plan_id"],
    )
    assert write.called
    assert out["results"][0]["verified"] is True


async def test_archive_needs_destructive_flag(make_server, mock_api):
    h = make_server(enable_destructive=False)
    with pytest.raises(GuardError, match="OPENAI_ADS_ENABLE_DESTRUCTIVE=true"):
        await h.call("set_status", entity="ad", status="archived", ids=["ad_1"])
    assert not mock_api.calls


async def test_pause_account(h, mock_api):
    mock_api.get("/ad_account").mock(return_value=obj("adacct_5", "active"))
    out = await h.call("set_status", entity="account", status="paused")
    assert out["changes"][0]["request"]["path"] == "/ad_account/pause"


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(entity="account", status="archived"), "cannot be archived"),
        (dict(entity="account", status="paused", ids=["x_1"]), "takes no ids"),
        (dict(entity="campaign", status="paused"), "ids are required"),
        (dict(entity="campaign", status="paused", ids=["../x"]), "invalid campaign id"),
    ],
)
async def test_invalid_arguments(h, kwargs, message):
    with pytest.raises(GuardError, match=message):
        await h.call("set_status", **kwargs)


async def test_multi_account_requires_explicit_account(make_server, acc_a):
    other = AccountConfig("client2", "OPENAI_ADS_API_KEY__CLIENT2", "test-key-bbbbbbbbbbbb")
    h = make_server(accounts=(acc_a, other), default_account="main")
    with pytest.raises(GuardError, match="explicitly"):
        await h.call("set_status", entity="campaign", status="paused", ids=["cmpn_1"])


def test_set_status_spec(h):
    spec = h.server.registrar.registered["set_status"]
    assert ("POST", "/campaigns/{id}/archive") in spec.endpoints
    assert ("POST", "/ad_account/activate") in spec.endpoints


async def test_activate_blocked_without_spend_flag(make_server, mock_api):
    h = make_server(enable_spend=False)
    with pytest.raises(GuardError, match="OPENAI_ADS_ENABLE_SPEND"):
        await h.call("set_status", entity="campaign", status="active", ids=["cmpn_1"])
    assert not mock_api.calls


async def test_archive_blocked_without_destructive_flag(make_server, mock_api):
    h = make_server(enable_destructive=False)
    with pytest.raises(GuardError, match="DESTRUCTIVE"):
        await h.call(
            "set_status", entity="campaign", status="archived", ids=["cmpn_1"], dry_run=False
        )
    assert not mock_api.calls


async def test_apply_active_without_plan_id_rejected(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "paused"))
    write = mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    with pytest.raises(GuardError, match="needs confirmation"):
        await h.call(
            "set_status", entity="campaign", status="active", ids=["cmpn_1"], dry_run=False
        )
    assert not write.called


async def test_plan_from_other_status_rejected(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "paused"))
    write = mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    paused = await h.call("set_status", entity="campaign", status="paused", ids=["cmpn_1"])
    assert paused["plan_id"] is None
    archived = await h.call("set_status", entity="campaign", status="archived", ids=["cmpn_1"])
    with pytest.raises(GuardError, match="arguments differ"):
        await h.call(
            "set_status",
            entity="campaign",
            status="active",
            ids=["cmpn_1"],
            dry_run=False,
            plan_id=archived["plan_id"],
        )
    assert not write.called


async def test_plan_for_other_ids_rejected(h, mock_api):
    mock_api.get("/ads/ad_a").mock(return_value=obj("ad_a", "paused"))
    mock_api.get("/ads/ad_b").mock(return_value=obj("ad_b", "paused"))
    write = mock_api.post("/ads/ad_b/activate").respond(json={})
    plan = await h.call("set_status", entity="ad", status="active", ids=["ad_a"])
    with pytest.raises(GuardError, match="arguments differ"):
        await h.call(
            "set_status",
            entity="ad",
            status="active",
            ids=["ad_b"],
            dry_run=False,
            plan_id=plan["plan_id"],
        )
    assert not write.called


async def test_too_many_ids_rejected(h, mock_api):
    ids = [f"cmpn_{i}" for i in range(51)]
    with pytest.raises(GuardError, match="at most 50"):
        await h.call("set_status", entity="campaign", status="paused", ids=ids)
    assert not mock_api.calls


async def test_activate_account_path(h, mock_api):
    mock_api.get("/ad_account").mock(
        side_effect=[
            obj("adacct_5", "paused"),
            obj("adacct_5", "paused"),
            obj("adacct_5", "active"),
        ]
    )
    write = mock_api.post("/ad_account/activate").respond(json={})
    plan = await h.call("set_status", entity="account", status="active")
    out = await h.call(
        "set_status", entity="account", status="active", dry_run=False, plan_id=plan["plan_id"]
    )
    assert write.called and out["results"][0]["verified"] is True


async def test_partial_failure_reports_stopped(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "active"))
    mock_api.get("/campaigns/cmpn_2").mock(return_value=obj("cmpn_2", "active"))
    mock_api.get("/campaigns/cmpn_3").mock(return_value=obj("cmpn_3", "active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    mock_api.post("/campaigns/cmpn_2/pause").respond(400, json={"error": {"message": "bad"}})
    third = mock_api.post("/campaigns/cmpn_3/pause").respond(json={})
    out = await h.call(
        "set_status",
        entity="campaign",
        status="paused",
        ids=["cmpn_1", "cmpn_2", "cmpn_3"],
        dry_run=False,
    )
    assert out["stopped"] is True
    assert out["results"][1]["applied"] is False
    assert [r["path"] for r in out["not_attempted"]] == ["/campaigns/cmpn_3/pause"]
    assert not third.called


async def test_flags_and_ids_checked_before_account_lookup(make_server, mock_api, monkeypatch):
    h = make_server(enable_destructive=False)

    async def boom(*a, **k):
        raise AssertionError("pick() must not run first")

    monkeypatch.setattr(h.rt.accounts, "pick", boom)
    with pytest.raises(GuardError, match="ENABLE_DESTRUCTIVE"):
        await h.call("set_status", entity="ad", status="archived", ids=["ad_1"])
    with pytest.raises(GuardError, match="invalid"):
        await h.call("set_status", entity="ad", status="paused", ids=["bad/id"])
    assert not mock_api.calls


async def test_ids_stripped_before_dedup(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "active"))
    out = await h.call(
        "set_status", entity="campaign", status="paused", ids=[" cmpn_1", "cmpn_1"]
    )
    assert len(out["changes"]) == 1


async def test_set_status_end_to_end_via_fastmcp(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[obj("cmpn_1", "paused"), obj("cmpn_1", "paused"), obj("cmpn_1", "active")]
    )
    mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    mcp = h.server.mcp

    def data(res):
        return res[1] if isinstance(res, tuple) else res

    plan = data(
        await mcp.call_tool(
            "set_status", {"entity": "campaign", "status": "active", "ids": ["cmpn_1"]}
        )
    )
    assert plan["plan_id"]
    done = data(
        await mcp.call_tool(
            "set_status",
            {
                "entity": "campaign",
                "status": "active",
                "ids": ["cmpn_1"],
                "dry_run": False,
                "plan_id": plan["plan_id"],
            },
        )
    )
    assert done["results"][0]["verified"] is True
    from mcp.server.fastmcp.exceptions import ToolError

    bad = {"entity": "campaign", "status": "bogus", "ids": ["x"]}
    with pytest.raises(ToolError):
        await mcp.call_tool("set_status", bad)


NOT_FOUND = {"error": {"message": "Not found: cmpn_1", "type": "invalid_request_error"}}


async def test_draft_campaign_is_explained(h, mock_api):
    # The live API lists draft campaigns but answers 404 to GET /campaigns/{id}.
    mock_api.get("/campaigns/cmpn_1").respond(404, json=NOT_FOUND)
    mock_api.get("/campaigns").respond(
        json={"data": [{"id": "cmpn_1", "status": "paused", "is_draft": True}], "has_more": False}
    )
    write = mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    for dry_run in (True, False):
        with pytest.raises(GuardError, match="cmpn_1.*draft"):
            await h.call(
                "set_status", entity="campaign", status="paused", ids=["cmpn_1"], dry_run=dry_run
            )
    assert not write.called


@pytest.mark.parametrize(
    "listing",
    [
        httpx.Response(200, json={"data": [], "has_more": False}),
        httpx.Response(200, json={"data": [{"id": "cmpn_1", "is_draft": False}]}),
        httpx.Response(403, json={"error": {"message": "no"}}),
    ],
)
async def test_missing_campaign_keeps_not_found_error(h, mock_api, listing):
    mock_api.get("/campaigns/cmpn_1").respond(404, json=NOT_FOUND)
    mock_api.get("/campaigns").mock(return_value=listing)
    with pytest.raises(AdsAPIError) as exc:
        await h.call("set_status", entity="campaign", status="paused", ids=["cmpn_1"])
    assert exc.value.status == 404


async def test_not_found_on_write_is_not_called_a_draft(h, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(404, json=NOT_FOUND)
    listing = mock_api.get("/campaigns").respond(json={"data": []})
    with pytest.raises(AdsAPIError):
        await h.call(
            "set_status", entity="campaign", status="paused", ids=["cmpn_1"], dry_run=False
        )
    assert not listing.called


async def test_activation_plan_shows_and_binds_the_budget(h, mock_api):
    def campaign(micros):
        return httpx.Response(200, json={
            "id": "cmpn_1", "status": "paused",
            "budget": {"daily_spend_limit_micros": micros},
        })

    mock_api.get("/ad_account").respond(json={"id": "adacct_5", "currency_code": "USD"})
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[campaign(5_000_000), campaign(900_000_000)]
    )
    write = mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    args = dict(entity="campaign", status="active", ids=["cmpn_1"])
    plan = await h.call("set_status", **args)
    assert plan["changes"][0]["current"]["budget"]["daily_spend_limit"] == "5.00 USD"
    with pytest.raises(GuardError, match="changed since"):
        await h.call("set_status", **args, dry_run=False, plan_id=plan["plan_id"])
    assert not write.called


async def test_account_lookup_failure_happens_before_activation(h, mock_api):
    mock_api.get("/ad_account").respond(401, json={"error": {"message": "x"}})
    mock_api.get("/campaigns/cmpn_1").mock(return_value=obj("cmpn_1", "paused"))
    write = mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    with pytest.raises(AdsAPIError):
        await h.call("set_status", entity="campaign", status="active", ids=["cmpn_1"])
    assert not write.called and [c.request.url.path for c in mock_api.calls] == ["/v1/ad_account"]
