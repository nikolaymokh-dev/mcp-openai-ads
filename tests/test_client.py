import httpx
import pytest

from mcp_openai_ads.client import AdsClient, TokenBucket, endpoint_template
from mcp_openai_ads.config import AccountConfig
from mcp_openai_ads.errors import AdsAPIError, AdsResponseError, GuardError
from mcp_openai_ads.redact import Redactor


@pytest.fixture
async def client(make_config, clock):
    cfg = make_config()
    c = AdsClient(cfg, Redactor(cfg.secrets), sleep=clock.sleep, clock=clock, jitter=lambda: 0.0)
    yield c
    await c.aclose()


async def test_auth_and_user_agent_headers(client, acc_a, mock_api):
    route = mock_api.get("/ad_account").respond(json={"id": "adacct_1"})
    assert await client.get(acc_a, "/ad_account") == {"id": "adacct_1"}
    req = route.calls.last.request
    assert req.headers["Authorization"] == f"Bearer {acc_a.key}"
    assert req.headers["User-Agent"].startswith("mcp-openai-ads/")
    assert "OpenAI-Ad-Account" not in req.headers


async def test_partner_header(client, mock_api):
    acc = AccountConfig(
        "acme", "OPENAI_ADS_PARTNER_KEY", "p" * 20, account_id="adacct_9",
        partner=True,
    )
    route = mock_api.get("/ad_account").respond(json={})
    await client.get(acc, "/ad_account")
    assert route.calls.last.request.headers["OpenAI-Ad-Account"] == "adacct_9"


async def test_get_retries_on_503_then_succeeds(client, acc_a, mock_api, clock):
    route = mock_api.get("/campaigns").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"data": []})]
    )
    assert await client.get(acc_a, "/campaigns") == {"data": []}
    assert route.call_count == 2
    assert clock.sleeps == [0.5]


async def test_retry_after_header_is_honoured(client, acc_a, mock_api, clock):
    mock_api.get("/campaigns").mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    )
    assert await client.get(acc_a, "/campaigns") == {}
    assert clock.sleeps == [7.0]


async def test_gives_up_after_three_attempts(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").respond(503)
    with pytest.raises(AdsAPIError) as exc:
        await client.get(acc_a, "/campaigns")
    assert route.call_count == 3
    assert exc.value.status == 503 and not exc.value.uncertain


async def test_post_without_idempotency_key_is_not_retried(client, acc_a, mock_api):
    route = mock_api.post("/campaigns/cmpn_1").respond(503)
    with pytest.raises(AdsAPIError) as exc:
        await client.post(acc_a, "/campaigns/cmpn_1", {"name": "x"})
    assert route.call_count == 1
    assert exc.value.uncertain


async def test_post_with_idempotency_key_is_retried(client, acc_a, mock_api):
    route = mock_api.post("/campaigns").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json={"id": "cmpn_1"})]
    )
    out = await client.post(acc_a, "/campaigns", {"name": "x"}, idempotency_key="mcp-k")
    assert out == {"id": "cmpn_1"}
    assert route.call_count == 2
    assert all(c.request.headers["Idempotency-Key"] == "mcp-k" for c in route.calls)


async def test_network_error_on_post_is_uncertain(client, acc_a, mock_api):
    mock_api.post("/ads/ad_1/pause").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(AdsAPIError) as exc:
        await client.post(acc_a, "/ads/ad_1/pause")
    assert exc.value.status == 0 and exc.value.uncertain


async def test_redirect_is_not_followed(client, acc_a, mock_api):
    mock_api.get("/ad_account").respond(302, headers={"Location": "https://evil.example/"})
    with pytest.raises(AdsAPIError, match="redirect"):
        await client.get(acc_a, "/ad_account")


@pytest.mark.parametrize("path", ["ad_account", "/a/../b", "/a?x=1", "//evil.example/x", "/a b"])
async def test_invalid_paths(client, acc_a, path):
    with pytest.raises(GuardError):
        await client.get(acc_a, path)


async def test_none_params_are_dropped(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").respond(json={})
    await client.get(acc_a, "/campaigns", {"name": None, "limit": 5})
    assert route.calls.last.request.url.params == httpx.QueryParams({"limit": "5"})


async def test_paginate_follows_last_id_and_stops_at_max(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").mock(
        side_effect=[
            httpx.Response(
                200, json={"data": [{"id": "c1"}, {"id": "c2"}], "has_more": True, "last_id": "c2"}
            ),
            httpx.Response(200, json={"data": [{"id": "c3"}], "has_more": True, "last_id": "c3"}),
        ]
    )
    page = await client.paginate(acc_a, "/campaigns", max_items=3)
    assert [x["id"] for x in page["data"]] == ["c1", "c2", "c3"]
    assert page["has_more"] is True and page["next_after"] == "c3"
    assert route.calls[1].request.url.params["after"] == "c2"
    assert route.calls[1].request.url.params["limit"] == "1"


def test_endpoint_template():
    assert endpoint_template("POST", "/campaigns/cmpn_123/pause") == "POST /campaigns/{id}/pause"
    assert endpoint_template("GET", "/ad_account/spend_limit_windows") == (
        "GET /ad_account/spend_limit_windows"
    )


async def test_token_bucket_waits_when_empty(clock):
    bucket = TokenBucket(60, clock, clock.sleep)  # 1 token per second, burst 60
    for _ in range(60):
        await bucket.acquire()
    assert clock.sleeps == []
    await bucket.acquire()
    assert clock.sleeps == [pytest.approx(1.0)]


@pytest.mark.parametrize("exc", [httpx.ConnectError("x"), httpx.ConnectTimeout("x")])
async def test_connect_errors_on_keyless_post_retried_and_not_uncertain(
    client, acc_a, mock_api, exc
):
    route = mock_api.post("/ads/ad_1/pause").mock(side_effect=exc)
    with pytest.raises(AdsAPIError) as e:
        await client.post(acc_a, "/ads/ad_1/pause")
    assert route.call_count == 3 and not e.value.uncertain


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x")])
async def test_keyed_post_exhausted_transport_error_is_uncertain(client, acc_a, mock_api, exc):
    route = mock_api.post("/campaigns").mock(side_effect=exc)
    with pytest.raises(AdsAPIError) as e:
        await client.post(acc_a, "/campaigns", {}, idempotency_key="mcp-k")
    assert route.call_count == 3 and e.value.uncertain
    assert "same Idempotency-Key" in e.value.hint


async def test_keyed_post_503_exhausted_is_uncertain(client, acc_a, mock_api):
    route = mock_api.post("/campaigns").respond(503)
    with pytest.raises(AdsAPIError) as e:
        await client.post(acc_a, "/campaigns", {}, idempotency_key="mcp-k")
    assert route.call_count == 3 and e.value.uncertain
    assert "same Idempotency-Key" in e.value.hint


async def test_get_retries_on_transport_error(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").mock(
        side_effect=[httpx.ReadTimeout("x"), httpx.Response(200, json={"ok": 1})]
    )
    assert await client.get(acc_a, "/campaigns") == {"ok": 1}
    assert route.call_count == 2


async def test_get_exhausted_transport_error_not_uncertain(client, acc_a, mock_api):
    mock_api.get("/campaigns").mock(side_effect=httpx.ReadTimeout("x"))
    with pytest.raises(AdsAPIError) as e:
        await client.get(acc_a, "/campaigns")
    assert not e.value.uncertain


async def test_retry_after_above_budget_gives_up_without_sleeping(
    client, acc_a, mock_api, clock
):
    route = mock_api.get("/campaigns").respond(429, headers={"Retry-After": "120"})
    with pytest.raises(AdsAPIError) as e:
        await client.get(acc_a, "/campaigns")
    assert route.call_count == 1 and clock.sleeps == [] and e.value.status == 429


async def test_retry_after_http_date(client, acc_a, mock_api, clock):
    import datetime
    from email.utils import format_datetime

    when = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=10)
    mock_api.get("/campaigns").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": format_datetime(when, usegmt=True)}),
            httpx.Response(200),
        ]
    )
    await client.get(acc_a, "/campaigns")
    assert 5 <= clock.sleeps[0] <= 11


async def test_429_on_keyless_post_is_retried(client, acc_a, mock_api):
    route = mock_api.post("/ads/ad_1/pause").mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"ok": 1})]
    )
    assert await client.post(acc_a, "/ads/ad_1/pause") == {"ok": 1}
    assert route.call_count == 2


async def test_429_exhausted_on_keyless_post_not_uncertain(client, acc_a, mock_api):
    mock_api.post("/ads/ad_1/pause").respond(429)
    with pytest.raises(AdsAPIError) as e:
        await client.post(acc_a, "/ads/ad_1/pause")
    assert not e.value.uncertain


async def test_4xx_not_retried(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").respond(400, json={"error": {"message": "bad"}})
    with pytest.raises(AdsAPIError) as e:
        await client.get(acc_a, "/campaigns")
    assert route.call_count == 1 and e.value.status == 400 and not e.value.uncertain


async def test_idempotency_key_identical_across_retries(client, acc_a, mock_api):
    route = mock_api.post("/campaigns").mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200)]
    )
    await client.post(acc_a, "/campaigns", {}, idempotency_key="mcp-same")
    assert {c.request.headers["Idempotency-Key"] for c in route.calls} == {"mcp-same"}


@pytest.mark.parametrize(
    "path", ["/a\n", "/campaigns\n", "/a/%2e%2e/b", "http://x", "", "/"]
)
async def test_more_invalid_paths(client, acc_a, path):
    with pytest.raises(GuardError):
        await client.get(acc_a, path)


async def test_any_3xx_is_redirect_error(client, acc_a, mock_api):
    mock_api.get("/ad_account").respond(300)
    with pytest.raises(AdsAPIError, match="redirect"):
        await client.get(acc_a, "/ad_account")


async def test_partner_without_account_id_rejected(client, mock_api):
    acc = AccountConfig("acme", "OPENAI_ADS_PARTNER_KEY", "p" * 20, partner=True)
    with pytest.raises(GuardError):
        await client.get(acc, "/ad_account")


async def test_non_json_body_is_redacted(client, acc_a, mock_api):
    mock_api.get("/ad_account").respond(200, text=f"oops {acc_a.key}")
    out = await client.get(acc_a, "/ad_account")
    assert acc_a.key not in out["raw"]


async def test_paginate_truncates_oversize_page(client, acc_a, mock_api):
    mock_api.get("/campaigns").respond(
        json={"data": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}], "has_more": False}
    )
    page = await client.paginate(acc_a, "/campaigns", max_items=2)
    assert [x["id"] for x in page["data"]] == ["c1", "c2"]
    assert page["has_more"] is True and page["next_after"] == "c2"


async def test_paginate_stops_on_repeated_cursor(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").respond(
        json={"data": [{"id": "c1"}], "has_more": True, "last_id": "c1"}
    )
    page = await client.paginate(acc_a, "/campaigns", max_items=50)
    assert route.call_count == 2 and page["has_more"] is False


async def test_paginate_empty_page_with_has_more_stops(client, acc_a, mock_api):
    route = mock_api.get("/campaigns").respond(
        json={"data": [], "has_more": True, "last_id": "c1"}
    )
    page = await client.paginate(acc_a, "/campaigns", max_items=10)
    assert route.call_count == 1 and page["data"] == []


async def test_paginate_rejects_non_dict_page_and_bad_max(client, acc_a, mock_api):
    mock_api.get("/campaigns").respond(json=[1, 2])
    with pytest.raises(AdsResponseError):
        await client.paginate(acc_a, "/campaigns")
    with pytest.raises(GuardError):
        await client.paginate(acc_a, "/campaigns", max_items=0)


def test_endpoint_template_digit_segments():
    assert endpoint_template("GET", "/ads/ad_9f3k2/x") == "GET /ads/{id}/x"
    assert endpoint_template("GET", "/campaigns/abc123") == "GET /campaigns/{id}"


async def test_decoding_error_on_write_is_uncertain(client, acc_a, mock_api):
    mock_api.post("/campaigns/c1/pause").mock(side_effect=httpx.DecodingError("bad gzip"))
    with pytest.raises(AdsAPIError) as exc:
        await client.post(acc_a, "/campaigns/c1/pause", {})
    assert exc.value.uncertain is True


async def test_decoding_error_on_get_is_plain_error(client, acc_a, mock_api):
    mock_api.get("/ad_account").mock(side_effect=httpx.DecodingError("bad gzip"))
    with pytest.raises(AdsAPIError) as exc:
        await client.get(acc_a, "/ad_account")
    assert exc.value.uncertain is False


async def test_any_5xx_on_write_is_uncertain_but_not_retried(client, acc_a, mock_api):
    route = mock_api.post("/campaigns/c1/pause").respond(500, json={"error": {"message": "x"}})
    with pytest.raises(AdsAPIError) as exc:
        await client.post(acc_a, "/campaigns/c1/pause", {})
    assert exc.value.uncertain is True and route.call_count == 1


async def test_500_on_get_is_not_uncertain(client, acc_a, mock_api):
    mock_api.get("/ad_account").respond(500, json={"error": {"message": "x"}})
    with pytest.raises(AdsAPIError) as exc:
        await client.get(acc_a, "/ad_account")
    assert exc.value.uncertain is False


async def test_safe_post_is_retried_and_never_uncertain(rt, acc_a, mock_api):
    route = mock_api.post("/ads/ad_1/preview").respond(503, json={"error": {"message": "x"}})
    with pytest.raises(AdsAPIError) as exc:
        await rt.client.request(acc_a, "POST", "/ads/ad_1/preview", safe=True)
    assert route.call_count == 3 and exc.value.uncertain is False
    assert "may or may not" not in (exc.value.hint or "")
