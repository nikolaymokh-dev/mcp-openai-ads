from decimal import Decimal

import pytest

from mcp_openai_ads.errors import GuardError
from mcp_openai_ads.guards import (
    OVER_CAP,
    Kind,
    PlanStore,
    check_cap,
    check_increase,
    check_kinds,
    check_limit_removal,
    kinds_allowed,
    missing_flags,
    resolve_local_file,
    validate_id,
    validate_public_url,
)


def test_read_always_allowed(make_config):
    assert kinds_allowed(make_config(read_only=True, enable_writes=False), {Kind.READ})


@pytest.mark.parametrize(
    "flags, kinds, allowed",
    [
        (dict(enable_writes=False), {Kind.WRITE}, False),
        (dict(enable_spend=False, enable_destructive=False), {Kind.WRITE}, True),
        (dict(enable_spend=False), {Kind.SPEND}, False),
        (dict(enable_writes=False), {Kind.SPEND}, False),
        (dict(), {Kind.SPEND}, True),
        (dict(enable_destructive=False), {Kind.SPEND, Kind.DESTRUCTIVE}, False),
        (dict(read_only=True), {Kind.WRITE}, False),
    ],
)
def test_kind_matrix(make_config, flags, kinds, allowed):
    assert kinds_allowed(make_config(**flags), kinds) is allowed


def test_check_kinds_names_missing_flags(make_config):
    cfg = make_config(enable_spend=False, enable_destructive=False)
    with pytest.raises(GuardError, match="OPENAI_ADS_ENABLE_SPEND=true") as exc:
        check_kinds(cfg, {Kind.SPEND, Kind.DESTRUCTIVE})
    assert "OPENAI_ADS_ENABLE_DESTRUCTIVE=true" in str(exc.value)


def test_read_only_message(make_config):
    assert missing_flags(make_config(read_only=True), {Kind.WRITE}) == [
        "OPENAI_ADS_READ_ONLY=false"
    ]


def test_plan_round_trip(clock):
    store = PlanStore(clock=clock)
    pid = store.issue("args", "state")
    assert pid.startswith("plan_")
    store.consume(pid, "args", "state")
    with pytest.raises(GuardError, match="already used"):
        store.consume(pid, "args", "state")


def test_plan_required(clock):
    with pytest.raises(GuardError, match="dry_run=true"):
        PlanStore(clock=clock).consume(None, "a", "s")


def test_plan_expires(clock):
    store = PlanStore(clock=clock)
    pid = store.issue("a", "s")
    clock.now += 601
    with pytest.raises(GuardError, match="expired"):
        store.consume(pid, "a", "s")


def test_plan_args_mismatch_burns_plan(clock):
    store = PlanStore(clock=clock)
    pid = store.issue("a", "s")
    with pytest.raises(GuardError, match="arguments differ"):
        store.consume(pid, "other", "s")
    with pytest.raises(GuardError, match="already used"):
        store.consume(pid, "a", "s")


def test_plan_state_drift(clock):
    store = PlanStore(clock=clock)
    pid = store.issue("a", "s")
    with pytest.raises(GuardError, match="changed since the dry-run"):
        store.consume(pid, "a", "s2")


def test_check_cap():
    env = "OPENAI_ADS_MAX_DAILY_BUDGET"
    check_cap("daily_budget", Decimal(50), Decimal(100), None, env)
    check_cap("daily_budget", Decimal(500), None, None, env)
    with pytest.raises(GuardError, match="exceeds OPENAI_ADS_MAX_DAILY_BUDGET=100"):
        check_cap("daily_budget", Decimal(150), Decimal(100), None, env)
    check_cap("daily_budget", Decimal(150), Decimal(100), OVER_CAP, env)


@pytest.mark.parametrize(
    "old, new, ok",
    [(100, 150, True), (100, 151, False), (100, 50, True), (0, 10, False), (None, 999, True)],
)
def test_check_increase(old, new, ok):
    args = ("budget", None if old is None else Decimal(old), Decimal(new), Decimal(50), None)
    if ok:
        check_increase(*args)
    else:
        with pytest.raises(GuardError, match="MAX_INCREASE_PCT"):
            check_increase(*args)


def test_check_increase_override():
    check_increase("budget", Decimal(1), Decimal(1000), Decimal(50), OVER_CAP)


def test_limit_removal_needs_override():
    with pytest.raises(GuardError, match="lifts the spend ceiling"):
        check_limit_removal("daily_spend_limit", None)
    check_limit_removal("daily_spend_limit", OVER_CAP)


@pytest.mark.parametrize("value", ["cmpn_123", "adgrp_A1-b", "ad_1"])
def test_valid_ids(value):
    assert validate_id(value) == value


@pytest.mark.parametrize("value", ["", "../x", "a/b", "id?x=1", "_lead", "x" * 200])
def test_invalid_ids(value):
    with pytest.raises(GuardError):
        validate_id(value)


@pytest.mark.parametrize("url", ["https://example.com/a.png", "http://8.8.8.8/x"])
def test_public_urls(url):
    assert validate_public_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/x",
        "https://localhost/x",
        "http://127.0.0.1/x",
        "http://10.0.0.5/x",
        "http://[::1]/x",
        "https://printer.local/x",
        "https://" + "a" * 2050 + ".com",
        "example.com/x",
    ],
)
def test_rejected_urls(url):
    with pytest.raises(GuardError):
        validate_public_url(url)


def test_local_file_inside_allow_dir(tmp_path):
    root = tmp_path.resolve()
    f = root / "img.png"
    f.write_bytes(b"x" * 10)
    assert resolve_local_file("img.png", root, 100) == f
    assert resolve_local_file(str(f), root, 100) == f


def test_local_file_rejections(tmp_path):
    root = (tmp_path / "allowed").resolve()
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    (root / "link").symlink_to(outside)
    (root / "big.bin").write_bytes(b"x" * 101)
    with pytest.raises(GuardError, match="disabled"):
        resolve_local_file("x", None, 100)
    with pytest.raises(GuardError, match="outside"):
        resolve_local_file(str(outside), root, 100)
    with pytest.raises(GuardError, match="outside"):
        resolve_local_file("link", root, 100)
    with pytest.raises(GuardError, match="outside"):
        resolve_local_file("../secret.txt", root, 100)
    with pytest.raises(GuardError, match="larger"):
        resolve_local_file("big.bin", root, 100)
    with pytest.raises(GuardError, match="not a file"):
        resolve_local_file("missing", root, 100)


@pytest.mark.parametrize(
    "url",
    [
        "http://2130706433",
        "http://0x7f.1",
        "http://127.1",
        "http://017700000001",
        "http://0x7f000001/x",
        "http://[::1",
        "http://a:99999999/",
        "http://exa mple.com",
        "http://ex\tample.com/",
        "http://foo\x00.com",
        "http://evil.com\\@good.com",
        "http://localhost./x",
        "http://LOCALHOST/x",
    ],
)
def test_rejected_url_forms(url):
    with pytest.raises(GuardError):
        validate_public_url(url)


def test_hostname_with_digits_ok():
    assert validate_public_url("https://cdn1.example.com/a") == "https://cdn1.example.com/a"


def test_plan_ttl_boundary(clock):
    store = PlanStore(clock=clock)
    pid = store.issue("a", "s")
    clock.now += 600
    store.consume(pid, "a", "s")


def test_plan_id_length_and_bound(clock):
    store = PlanStore(clock=clock)
    first = store.issue("a", "s")
    assert len(first) == len("plan_") + 32
    for _ in range(1000):
        store.issue("a", "s")
    assert len(store._plans) == 1000
    with pytest.raises(GuardError, match="already used"):
        store.consume(first, "a", "s")


def test_plan_gc_on_consume(clock):
    store = PlanStore(clock=clock)
    old = store.issue("a", "s")
    clock.now += 700
    fresh = store.issue("a", "s")
    clock.now += 1
    store._plans[fresh].expires_at = clock.now + 100
    with pytest.raises(GuardError):
        store.consume("plan_none", "a", "s")
    assert old not in store._plans


def test_check_cap_zero_and_negative():
    env = "X"
    with pytest.raises(GuardError):
        check_cap("b", Decimal(1), Decimal(0), None, env)
    check_cap("b", Decimal(0), Decimal(0), None, env)
    check_cap("b", Decimal(-5), Decimal(10), None, env)


def test_local_file_bad_paths(tmp_path):
    root = tmp_path.resolve()
    with pytest.raises(GuardError):
        resolve_local_file("~nosuchuser_zz/x", root, 100)
    with pytest.raises(GuardError):
        resolve_local_file("a\x00b", root, 100)


def test_local_file_unresolved_allow_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "f.txt").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(real)
    assert resolve_local_file("f.txt", link, 100) == (real / "f.txt").resolve()
    assert resolve_local_file(str(link / "f.txt"), link, 100) == (real / "f.txt").resolve()


def test_local_file_sibling_prefix_and_symlink_escape(tmp_path):
    root = (tmp_path / "allowed").resolve()
    root.mkdir()
    evil = tmp_path / "allowed-evil"
    evil.mkdir()
    (evil / "f.txt").write_text("x")
    with pytest.raises(GuardError, match="outside"):
        resolve_local_file(str(evil / "f.txt"), root, 100)
    (root / "d").symlink_to(evil)
    with pytest.raises(GuardError, match="outside"):
        resolve_local_file("d/f.txt", root, 100)


@pytest.mark.parametrize(
    "url",
    [
        "http://\u2460\u2461\u2466.0.0.1/",
        "http://127\u30020\u30020\u30021/",
        "http://[64:ff9b::7f00:1]/",
        "http://metadata/",
        "https://user:pass@example.com/",
    ],
)
def test_public_url_rejects_disguised_hosts(url):
    with pytest.raises(GuardError):
        validate_public_url(url)


def test_public_url_accepts_international_domains():
    assert validate_public_url("https://\u043f\u0440\u0438\u043c\u0435\u0440.uz/x")


@pytest.mark.parametrize("url", ["http://%31%32%37.0.0.1/", "http://127.0.0.1%2f/"])
def test_public_url_rejects_percent_encoded_hosts(url):
    with pytest.raises(GuardError):
        validate_public_url(url)
