import pytest

from mcp_openai_ads.accounts import AccountRegistry
from mcp_openai_ads.client import AdsClient
from mcp_openai_ads.config import AccountConfig
from mcp_openai_ads.errors import AdsResponseError, GuardError
from mcp_openai_ads.redact import Redactor

B = AccountConfig("client2", "OPENAI_ADS_API_KEY__CLIENT2", "test-key-bbbbbbbbbbbb")
P = AccountConfig(
    "acme", "OPENAI_ADS_PARTNER_KEY", "p" * 20, account_id="adacct_9", partner=True
)


@pytest.fixture
def registry(make_config, clock):
    def _make(**overrides) -> AccountRegistry:
        cfg = make_config(**overrides)
        client = AdsClient(cfg, Redactor(cfg.secrets), sleep=clock.sleep, clock=clock)
        return AccountRegistry(cfg, client)

    return _make


async def test_single_account_is_default_for_reads_and_writes(registry, acc_a):
    reg = registry()
    assert await reg.pick(None) == acc_a
    assert await reg.pick(None, mutation=True) == acc_a


async def test_several_accounts_need_explicit_account_for_mutations(registry, acc_a):
    reg = registry(accounts=(acc_a, B), default_account="main")
    assert await reg.pick(None) == acc_a
    with pytest.raises(GuardError, match="explicitly"):
        await reg.pick(None, mutation=True)
    assert await reg.pick("CLIENT2", mutation=True) == B


async def test_several_accounts_without_default(registry, acc_a):
    with pytest.raises(GuardError, match="OPENAI_ADS_DEFAULT_ACCOUNT"):
        await registry(accounts=(acc_a, B)).pick(None)


async def test_no_accounts(registry):
    with pytest.raises(GuardError, match="no ad accounts configured"):
        await registry(accounts=()).pick(None)


async def test_pick_by_partner_account_id(registry, acc_a, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_9"})
    assert await registry(accounts=(acc_a, P)).pick("adacct_9") == P


async def test_pick_by_resolved_account_id(registry, acc_a, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5", "currency_code": "EUR"})
    assert await registry().pick("adacct_5") == acc_a


async def test_unknown_account(registry, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5"})
    with pytest.raises(GuardError, match="configured aliases: main"):
        await registry().pick("adacct_404")


async def test_info_is_cached(registry, acc_a, mock_api):
    route = mock_api.get("/ad_account").respond(
        json={
            "id": "adacct_5",
            "name": "Main",
            "currency_code": "EUR",
            "timezone": "UTC",
            "status": "active",
            "review": {"status": "approved"},
        }
    )
    reg = registry()
    info = await reg.info(acc_a)
    await reg.info(acc_a)
    assert route.call_count == 1
    assert (info.account_id, info.currency, info.review_status) == ("adacct_5", "EUR", "approved")


async def test_partner_header_ignored_is_detected(registry, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_other"})
    with pytest.raises(GuardError, match="OpenAI-Ad-Account"):
        await registry(accounts=(P,)).info(P)


async def test_remember_partner_missing_id_fails_closed(registry):
    reg = registry(accounts=(P,))
    for raw in ({}, {"id": ""}, {"id": None}):
        with pytest.raises(AdsResponseError, match="OpenAI-Ad-Account"):
            reg.remember(P, raw)
    assert reg._info == {}


async def test_partner_mismatch_leaves_no_cache(registry, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_other"})
    reg = registry(accounts=(P,))
    with pytest.raises(GuardError):
        await reg.info(P)
    assert reg._info == {}


async def test_partner_mutation_verifies_once(registry, mock_api):
    route = mock_api.get("/ad_account").respond(json={"id": "adacct_9"})
    reg = registry(accounts=(P,))
    assert await reg.pick("adacct_9", mutation=True) == P
    assert await reg.pick("acme", mutation=True) == P
    assert route.call_count == 1


async def test_partner_read_verifies_account_once(registry, mock_api):
    # An ignored OpenAI-Ad-Account header would show another client's data.
    route = mock_api.get("/ad_account").respond(json={"id": "adacct_9"})
    reg = registry(accounts=(P,))
    assert await reg.pick("acme") == P and await reg.pick("acme") == P
    assert route.call_count == 1


async def test_partner_mutation_mismatch_raises(registry, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_other"})
    with pytest.raises(GuardError, match="OpenAI-Ad-Account"):
        await registry(accounts=(P,)).pick("acme", mutation=True)


async def test_id_lookup_failure_is_reported(registry, mock_api):
    mock_api.get("/ad_account").respond(401, json={"error": {"message": "no"}})
    with pytest.raises(GuardError, match=r"unknown account.*lookup failed: HTTP 401"):
        await registry().pick("adacct_404")


async def test_alias_case_and_whitespace(registry, acc_a):
    assert await registry().pick("  MAIN ") == acc_a


async def test_mutation_with_unknown_explicit_account(registry, acc_a):
    reg = registry(accounts=(acc_a, B), default_account="main")
    with pytest.raises(GuardError, match="unknown account"):
        await reg.pick("nope", mutation=True)


async def test_info_refresh_refetches(registry, acc_a, mock_api):
    route = mock_api.get("/ad_account").respond(json={"id": "adacct_5"})
    reg = registry()
    await reg.info(acc_a)
    await reg.info(acc_a, refresh=True)
    assert route.call_count == 2


def test_no_accounts_hint_is_shared():
    from mcp_openai_ads.accounts import NO_ACCOUNTS_HINT
    from mcp_openai_ads.tools import account

    assert account.NO_ACCOUNTS_HINT is NO_ACCOUNTS_HINT
