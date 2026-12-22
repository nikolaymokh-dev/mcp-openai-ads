from decimal import Decimal

import pytest

from mcp_openai_ads.config import DEFAULT_GROUPS, GROUPS, load_config
from mcp_openai_ads.errors import ConfigError


def test_empty_env_is_valid_and_read_only_by_default():
    cfg = load_config({})
    assert cfg.accounts == ()
    assert cfg.tool_groups == DEFAULT_GROUPS
    assert not (cfg.enable_writes or cfg.enable_spend or cfg.enable_destructive)
    assert cfg.read_only is False
    assert cfg.max_rpm == 960
    assert cfg.caps.max_increase_pct == Decimal(50)


def test_single_key_becomes_default_alias():
    cfg = load_config({"OPENAI_ADS_API_KEY": "k" * 20})
    assert [a.alias for a in cfg.accounts] == ["default"]
    assert cfg.default_alias == "default"


def test_alias_keys_and_partner_accounts():
    cfg = load_config(
        {
            "OPENAI_ADS_API_KEY__CLIENT1": "a" * 20,
            "OPENAI_ADS_API_KEY__CLIENT2": "b" * 20,
            "OPENAI_ADS_PARTNER_KEY": "p" * 20,
            "OPENAI_ADS_PARTNER_ACCOUNTS": "acme:adacct_1, beta:adacct_2",
            "OPENAI_ADS_DEFAULT_ACCOUNT": "Client1",
        }
    )
    by_alias = {a.alias: a for a in cfg.accounts}
    assert set(by_alias) == {"client1", "client2", "acme", "beta"}
    assert by_alias["acme"].partner and by_alias["acme"].account_id == "adacct_1"
    assert by_alias["client1"].key_env == "OPENAI_ADS_API_KEY__CLIENT1"
    assert cfg.partner_root is not None and cfg.partner_root.account_id is None
    assert cfg.default_alias == "client1"
    assert set(cfg.secrets) == {"a" * 20, "b" * 20, "p" * 20}


def test_keys_are_not_in_repr():
    cfg = load_config({"OPENAI_ADS_API_KEY": "k" * 20})
    assert "k" * 20 not in repr(cfg)


@pytest.mark.parametrize(
    "env, message",
    [
        ({"OPENAI_ADS_PARTNER_ACCOUNTS": "acme:adacct_1"}, "PARTNER_KEY is empty"),
        (
            {"OPENAI_ADS_PARTNER_KEY": "p" * 20, "OPENAI_ADS_PARTNER_ACCOUNTS": "acme"},
            "alias:adacct_",
        ),
        (
            {"OPENAI_ADS_API_KEY": "k" * 20, "OPENAI_ADS_DEFAULT_ACCOUNT": "nope"},
            "not a configured alias",
        ),
        ({"OPENAI_ADS_ENABLE_WRITES": "maybe"}, "true or false"),
        ({"OPENAI_ADS_TOOL_GROUPS": "core,bulk"}, "unknown tool groups"),
        ({"OPENAI_ADS_MAX_DAILY_BUDGET": "lots"}, "must be a number"),
        (
            {"OPENAI_ADS_API_KEY": "k" * 20, "OPENAI_ADS_API_KEY__DEFAULT": "j" * 20},
            "defined twice",
        ),
        ({"OPENAI_ADS_API_KEY__BAD-NAME": "k" * 20}, "invalid account alias"),
        ({"OPENAI_ADS_LOG_LEVEL": "LOUD"}, "LOG_LEVEL"),
    ],
)
def test_invalid_env(env, message):
    with pytest.raises(ConfigError, match=message):
        load_config(env)


def test_groups_all_and_core_always_on():
    assert load_config({"OPENAI_ADS_TOOL_GROUPS": "all"}).tool_groups == frozenset(GROUPS)
    feeds_only = load_config({"OPENAI_ADS_TOOL_GROUPS": "feeds"})
    assert feeds_only.tool_groups == frozenset({"core", "feeds"})


def test_caps_with_alias_override():
    cfg = load_config(
        {
            "OPENAI_ADS_API_KEY__MAIN": "m" * 20,
            "OPENAI_ADS_API_KEY__BIG": "b" * 20,
            "OPENAI_ADS_MAX_DAILY_BUDGET": "100",
            "OPENAI_ADS_MAX_DAILY_BUDGET__BIG": "5000",
            "OPENAI_ADS_MAX_INCREASE_PCT": "20",
        }
    )
    assert cfg.caps_for("main").max_daily_budget == Decimal(100)
    assert cfg.caps_for("big").max_daily_budget == Decimal(5000)
    assert cfg.caps_for("big").max_increase_pct == Decimal(20)


def test_allow_local_dir_must_exist(tmp_path):
    cfg = load_config({"OPENAI_ADS_ALLOW_LOCAL_DIR": str(tmp_path)})
    assert cfg.allow_local_dir == tmp_path.resolve()
    with pytest.raises(ConfigError, match="not a directory"):
        load_config({"OPENAI_ADS_ALLOW_LOCAL_DIR": str(tmp_path / "missing")})


def test_state_dir_and_numbers(tmp_path):
    cfg = load_config(
        {
            "OPENAI_ADS_STATE_DIR": str(tmp_path),
            "OPENAI_ADS_MAX_RPM": "120",
            "OPENAI_ADS_TIMEOUT": "15",
        }
    )
    assert (cfg.state_dir, cfg.max_rpm, cfg.timeout) == (tmp_path, 120, 15.0)


KEY = "k" * 20


@pytest.mark.parametrize(
    "env",
    [
        {"OPENAI_ADS_MAX_DAILY_BUDGT": "10"},
        {"OPENAI_ADS_ENABLE_WRITE": "true"},
        {"OPENAI_ADS_API_KEY__MAIN": KEY, "OPENAI_ADS_MAX_BID__main": "1"},
        {"OPENAI_ADS_API_KEY__MAIN": KEY, "OPENAI_ADS_MAX_BID__OTHER": "1"},
        {"OPENAI_ADS_API_KEY__MAIN": KEY, "OPENAI_ADS_TIMEOUT__MAIN": "1"},
    ],
)
def test_unknown_env_names_fail_closed(env):
    with pytest.raises(ConfigError, match="unknown or misspelled") as exc:
        load_config(env)
    assert "OPENAI_ADS_" in str(exc.value)


def test_unknown_env_error_does_not_echo_value():
    with pytest.raises(ConfigError) as exc:
        load_config({"OPENAI_ADS_MAX_DAILY_BUDGT": "secret-value-123"})
    assert "secret-value-123" not in str(exc.value)


def test_non_prefixed_env_is_ignored():
    assert load_config({"PATH": "/bin", "OPENAI_API_KEY": KEY}).accounts == ()


def test_underscore_alias_and_override():
    cfg = load_config(
        {
            "OPENAI_ADS_API_KEY__MY_ACCT": KEY,
            "OPENAI_ADS_MAX_BID__MY_ACCT": "7",
        }
    )
    assert cfg.accounts[0].alias == "my_acct"
    assert cfg.caps_for("my_acct").max_bid == Decimal(7)


def test_duplicate_account_id_rejected():
    with pytest.raises(ConfigError, match="same account id"):
        load_config(
            {
                "OPENAI_ADS_PARTNER_KEY": "p" * 20,
                "OPENAI_ADS_PARTNER_ACCOUNTS": "a:adacct_1,b:adacct_1",
            }
        )


def test_same_key_under_two_aliases_rejected():
    with pytest.raises(ConfigError, match="same key") as exc:
        load_config({"OPENAI_ADS_API_KEY__A": KEY, "OPENAI_ADS_API_KEY__B": KEY})
    assert KEY not in str(exc.value)
    assert "a" in str(exc.value) and "b" in str(exc.value)


def test_partner_items_do_not_share_key_error():
    cfg = load_config(
        {
            "OPENAI_ADS_PARTNER_KEY": "p" * 20,
            "OPENAI_ADS_PARTNER_ACCOUNTS": "a:adacct_1,b:adacct_2",
        }
    )
    assert len(cfg.accounts) == 2


def test_partner_item_error_does_not_echo_item():
    pasted = "sk-pasted-secret-key-123456"
    with pytest.raises(ConfigError) as exc:
        load_config(
            {"OPENAI_ADS_PARTNER_KEY": "p" * 20, "OPENAI_ADS_PARTNER_ACCOUNTS": pasted}
        )
    assert pasted not in str(exc.value)


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
@pytest.mark.parametrize("name", ["TIMEOUT", "MAX_RPM"])
def test_non_finite_numbers_rejected(name, value):
    with pytest.raises(ConfigError):
        load_config({f"OPENAI_ADS_{name}": value})


def test_paths_are_resolved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config({"OPENAI_ADS_STATE_DIR": "rel/state"})
    assert cfg.state_dir == (tmp_path / "rel" / "state").resolve()
    assert cfg.state_dir.is_absolute()


def test_all_with_unknown_group_rejected():
    with pytest.raises(ConfigError, match="unknown tool groups"):
        load_config({"OPENAI_ADS_TOOL_GROUPS": "all,bogus"})


@pytest.mark.parametrize("raw", ["1", "true", "YES", "on", " True "])
def test_bool_true_spellings(raw):
    assert load_config({"OPENAI_ADS_ENABLE_WRITES": raw}).enable_writes is True


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "OFF"])
def test_bool_false_spellings(raw):
    assert load_config({"OPENAI_ADS_ENABLE_WRITES": raw}).enable_writes is False


@pytest.mark.parametrize("raw", ["-5", "NaN", "Infinity"])
def test_bad_caps_rejected(raw):
    with pytest.raises(ConfigError):
        load_config({"OPENAI_ADS_MAX_BID": raw})


def test_zero_cap_accepted():
    assert load_config({"OPENAI_ADS_MAX_BID": "0"}).caps.max_bid == Decimal(0)


def test_internal_partner_alias_not_a_valid_default():
    env = {"OPENAI_ADS_PARTNER_KEY": "p" * 20, "OPENAI_ADS_DEFAULT_ACCOUNT": "__partner__"}
    with pytest.raises(ConfigError, match="not a configured alias"):
        load_config(env)


def test_repr_contains_no_keys():
    cfg = load_config(
        {"OPENAI_ADS_API_KEY": KEY, "OPENAI_ADS_PARTNER_KEY": "p" * 20}
    )
    assert KEY not in repr(cfg) and "p" * 20 not in repr(cfg)


def test_alias_cannot_look_like_account_id():
    with pytest.raises(ConfigError, match="adacct_"):
        load_config({"OPENAI_ADS_API_KEY__ADACCT_X": "k" * 20})


@pytest.mark.parametrize(
    "var, value",
    [
        ("OPENAI_ADS_API_KEY", "short"),
        ("OPENAI_ADS_API_KEY__MAIN", "has space inside-key-xxxx"),
        ("OPENAI_ADS_API_KEY", "ключ-не-ascii-ключ-ключ"),
        ("OPENAI_ADS_PARTNER_KEY", "x" * 10),
    ],
)
def test_bad_api_keys_rejected_without_leaking_value(var, value):
    with pytest.raises(ConfigError) as exc:
        load_config({var: value})
    assert var in str(exc.value)
    assert value not in str(exc.value)
