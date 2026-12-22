"""Configuration from OPENAI_ADS_* environment variables."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .errors import ConfigError

PREFIX = "OPENAI_ADS_"
GROUPS = ("core", "insights", "conversions", "audiences", "feeds", "leads", "admin")
DEFAULT_GROUPS = frozenset({"core", "insights"})
DEFAULT_STATE_DIR = Path("~/.local/state/mcp-openai-ads").expanduser()
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,31}$")
_ACCOUNT_ID_RE = re.compile(r"^adacct_[A-Za-z0-9_-]{1,64}$")
_BASE_NAMES = frozenset(
    {
        "API_KEY",
        "PARTNER_KEY",
        "PARTNER_ACCOUNTS",
        "DEFAULT_ACCOUNT",
        "TOOL_GROUPS",
        "READ_ONLY",
        "ENABLE_WRITES",
        "ENABLE_SPEND",
        "ENABLE_DESTRUCTIVE",
        "ALLOW_LOCAL_DIR",
        "STATE_DIR",
        "MAX_RPM",
        "TIMEOUT",
        "LOG_LEVEL",
    }
)
_CAP_NAMES = ("MAX_DAILY_BUDGET", "MAX_LIFETIME_BUDGET", "MAX_BID", "MAX_INCREASE_PCT")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


@dataclass(frozen=True)
class AccountConfig:
    """One ad account reachable with a key. `key` is excluded from repr."""

    alias: str
    key_env: str
    key: str = field(repr=False)
    account_id: str | None = None  # known up front only for partner accounts
    partner: bool = False


@dataclass(frozen=True)
class Caps:
    """Spend ceilings in account currency units (not micros)."""

    max_daily_budget: Decimal | None = None
    max_lifetime_budget: Decimal | None = None
    max_bid: Decimal | None = None
    max_increase_pct: Decimal = Decimal(50)


@dataclass(frozen=True)
class Config:
    accounts: tuple[AccountConfig, ...] = ()
    partner_root: AccountConfig | None = None
    default_account: str | None = None
    tool_groups: frozenset[str] = DEFAULT_GROUPS
    read_only: bool = False
    enable_writes: bool = False
    enable_spend: bool = False
    enable_destructive: bool = False
    caps: Caps = Caps()
    alias_caps: Mapping[str, Caps] = field(default_factory=dict)
    allow_local_dir: Path | None = None
    state_dir: Path = DEFAULT_STATE_DIR
    max_rpm: int = 960
    timeout: float = 60.0
    log_level: str = "INFO"

    @property
    def secrets(self) -> tuple[str, ...]:
        keys = [a.key for a in self.accounts]
        if self.partner_root is not None:
            keys.append(self.partner_root.key)
        return tuple(dict.fromkeys(keys))

    @property
    def default_alias(self) -> str | None:
        if self.default_account:
            return self.default_account
        return self.accounts[0].alias if len(self.accounts) == 1 else None

    def caps_for(self, alias: str) -> Caps:
        return self.alias_caps.get(alias, self.caps)


def _bool(env: Mapping[str, str], name: str) -> bool:
    raw = env.get(PREFIX + name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{PREFIX}{name} must be true or false (value hidden, {len(raw)} chars)")


def _decimal(env: Mapping[str, str], var: str) -> Decimal | None:
    raw = env.get(var, "").strip()
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ConfigError(f"{var} must be a number (value hidden, {len(raw)} chars)") from None
    if not value.is_finite() or value < 0:
        raise ConfigError(f"{var} must be a non-negative finite number (value hidden)")
    return value


def _number(
    env: Mapping[str, str],
    name: str,
    default: float,
    cast: Callable[[str], float],
    minimum: float,
) -> float:
    raw = env.get(PREFIX + name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        raise ConfigError(
            f"{PREFIX}{name} must be a number (value hidden, {len(raw)} chars)"
        ) from None
    if not math.isfinite(value) or value < minimum:
        raise ConfigError(f"{PREFIX}{name} must be a finite number of at least {minimum}")
    return value


def _caps(env: Mapping[str, str], suffix: str, base: Caps) -> Caps:
    def pick(name: str, current: Decimal | None) -> Decimal | None:
        value = _decimal(env, f"{PREFIX}{name}{suffix}")
        return current if value is None else value

    pct = pick("MAX_INCREASE_PCT", base.max_increase_pct)
    return Caps(
        max_daily_budget=pick("MAX_DAILY_BUDGET", base.max_daily_budget),
        max_lifetime_budget=pick("MAX_LIFETIME_BUDGET", base.max_lifetime_budget),
        max_bid=pick("MAX_BID", base.max_bid),
        max_increase_pct=pct if pct is not None else Decimal(50),
    )


def _alias(raw: str, source: str) -> str:
    alias = raw.strip().lower()
    if not _ALIAS_RE.match(alias):
        raise ConfigError(f"invalid account alias in {source}: use a-z, 0-9 and _")
    if alias.startswith("adacct_"):
        raise ConfigError(f"invalid account alias in {source}: must not start with adacct_")
    return alias


MIN_KEY_LEN = 16


def _check_key(var: str, value: str) -> str:
    """API keys must be printable ASCII without whitespace; never echo the value."""
    if len(value) < MIN_KEY_LEN or not all(33 <= ord(c) <= 126 for c in value):
        raise ConfigError(
            f"{var} must be at least {MIN_KEY_LEN} printable ASCII characters "
            "without whitespace"
        )
    return value


def _accounts(
    env: Mapping[str, str],
) -> tuple[tuple[AccountConfig, ...], AccountConfig | None]:
    found: dict[str, AccountConfig] = {}

    def add(acc: AccountConfig) -> None:
        if acc.alias in found:
            raise ConfigError(f"account alias {acc.alias!r} is defined twice")
        found[acc.alias] = acc

    single = env.get(PREFIX + "API_KEY", "").strip()
    if single:
        add(AccountConfig("default", PREFIX + "API_KEY", _check_key(PREFIX + "API_KEY", single)))
    alias_prefix = PREFIX + "API_KEY__"
    for var in sorted(env):
        if var.startswith(alias_prefix) and env[var].strip():
            alias = _alias(var[len(alias_prefix) :], var)
            add(AccountConfig(alias, var, _check_key(var, env[var].strip())))

    partner_key = env.get(PREFIX + "PARTNER_KEY", "").strip()
    listed = env.get(PREFIX + "PARTNER_ACCOUNTS", "").strip()
    if not partner_key:
        if listed:
            raise ConfigError(
                f"{PREFIX}PARTNER_ACCOUNTS is set but {PREFIX}PARTNER_KEY is empty"
            )
        _check_shared_keys(found)
        return tuple(found.values()), None
    key_env = PREFIX + "PARTNER_KEY"
    _check_key(key_env, partner_key)
    root = AccountConfig("__partner__", key_env, partner_key, partner=True)
    seen_ids: dict[str, str] = {}
    position = 0
    for item in (x.strip() for x in listed.split(",")):
        if not item:
            continue
        position += 1
        alias_raw, sep, account_id = item.partition(":")
        account_id = account_id.strip()
        if not sep or not _ACCOUNT_ID_RE.match(account_id):
            raise ConfigError(
                f"{PREFIX}PARTNER_ACCOUNTS item #{position} must look like alias:adacct_…"
            )
        alias = _alias(alias_raw, f"{PREFIX}PARTNER_ACCOUNTS item #{position}")
        if account_id in seen_ids:
            raise ConfigError(
                f"{PREFIX}PARTNER_ACCOUNTS lists the same account id for aliases "
                f"{seen_ids[account_id]!r} and {alias!r}"
            )
        seen_ids[account_id] = alias
        add(AccountConfig(alias, key_env, partner_key, account_id=account_id, partner=True))
    _check_shared_keys({a: v for a, v in found.items() if not v.partner})
    return tuple(found.values()), root


def _check_shared_keys(accounts: Mapping[str, AccountConfig]) -> None:
    by_key: dict[str, str] = {}
    for alias, acc in accounts.items():
        if acc.key in by_key:
            raise ConfigError(
                f"aliases {by_key[acc.key]!r} and {alias!r} use the same key"
            )
        by_key[acc.key] = alias


def _check_unknown(env: Mapping[str, str], aliases: set[str]) -> None:
    overrides = {f"__{a.upper()}" for a in aliases}
    for var in sorted(env):
        if not var.startswith(PREFIX):
            continue
        name = var[len(PREFIX) :]
        if name in _BASE_NAMES or name in _CAP_NAMES:
            continue
        if name.startswith("API_KEY__"):
            continue
        cap, sep, suffix = name.partition("__")
        if sep and cap in _CAP_NAMES and f"__{suffix}" in overrides:
            continue
        raise ConfigError(
            f"{var} is an unknown or misspelled setting (cap overrides need an "
            f"UPPERCASE alias suffix of a configured account)"
        )


def _groups(env: Mapping[str, str]) -> frozenset[str]:
    raw = env.get(PREFIX + "TOOL_GROUPS", "").strip().lower()
    if not raw:
        return DEFAULT_GROUPS
    items = {x.strip() for x in raw.split(",") if x.strip()}
    unknown = items - set(GROUPS) - {"all"}
    if unknown:
        raise ConfigError(
            f"unknown tool groups: {', '.join(sorted(unknown))}; "
            f"known: {', '.join(GROUPS)}, all"
        )
    if "all" in items:
        return frozenset(GROUPS)
    return frozenset(items | {"core"})


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    accounts, partner_root = _accounts(env)
    aliases = {a.alias for a in accounts}
    _check_unknown(env, aliases)
    default = env.get(PREFIX + "DEFAULT_ACCOUNT", "").strip().lower() or None
    if default is not None and default not in aliases:
        raise ConfigError(f"{PREFIX}DEFAULT_ACCOUNT is not a configured alias")
    caps = _caps(env, "", Caps())
    alias_caps = {alias: _caps(env, f"__{alias.upper()}", caps) for alias in aliases}
    local_raw = env.get(PREFIX + "ALLOW_LOCAL_DIR", "").strip()
    allow_local_dir = None
    if local_raw:
        allow_local_dir = Path(local_raw).expanduser().resolve()
        if not allow_local_dir.is_dir():
            raise ConfigError(f"{PREFIX}ALLOW_LOCAL_DIR is not a directory")
    state_raw = env.get(PREFIX + "STATE_DIR", "").strip()
    log_level = env.get(PREFIX + "LOG_LEVEL", "").strip().upper() or "INFO"
    if log_level not in LOG_LEVELS:
        raise ConfigError(f"{PREFIX}LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")
    return Config(
        accounts=accounts,
        partner_root=partner_root,
        default_account=default,
        tool_groups=_groups(env),
        read_only=_bool(env, "READ_ONLY"),
        enable_writes=_bool(env, "ENABLE_WRITES"),
        enable_spend=_bool(env, "ENABLE_SPEND"),
        enable_destructive=_bool(env, "ENABLE_DESTRUCTIVE"),
        caps=caps,
        alias_caps=alias_caps,
        allow_local_dir=allow_local_dir,
        state_dir=Path(state_raw).expanduser().resolve() if state_raw else DEFAULT_STATE_DIR,
        max_rpm=int(_number(env, "MAX_RPM", 960, int, 1)),
        timeout=float(_number(env, "TIMEOUT", 60.0, float, 1)),
        log_level=log_level,
    )
