"""Guardrails: operation kinds and flags, plan ids, caps, id/url/file validation."""

from __future__ import annotations

import ipaddress
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from .config import Config
from .errors import GuardError

OVER_CAP = "CONFIRM_OVER_CAP"
OverCap = Literal["CONFIRM_OVER_CAP"]
PLAN_TTL_SECONDS = 600.0
MAX_LIVE_PLANS = 1000


class Kind(StrEnum):
    READ = "read"
    WRITE = "write"
    SPEND = "spend"
    DESTRUCTIVE = "destructive"


def missing_flags(config: Config, kinds: Iterable[Kind]) -> list[str]:
    """Env settings the owner must change before a call of these kinds is allowed."""
    needed = set(kinds) - {Kind.READ}
    if not needed:
        return []
    if config.read_only:
        return ["OPENAI_ADS_READ_ONLY=false"]
    missing = []
    if not config.enable_writes:
        missing.append("OPENAI_ADS_ENABLE_WRITES=true")
    if Kind.SPEND in needed and not config.enable_spend:
        missing.append("OPENAI_ADS_ENABLE_SPEND=true")
    if Kind.DESTRUCTIVE in needed and not config.enable_destructive:
        missing.append("OPENAI_ADS_ENABLE_DESTRUCTIVE=true")
    return missing


def kinds_allowed(config: Config, kinds: Iterable[Kind]) -> bool:
    return not missing_flags(config, kinds)


def check_kinds(config: Config, kinds: Iterable[Kind]) -> None:
    kinds = set(kinds)
    missing = missing_flags(config, kinds)
    if missing:
        label = " + ".join(sorted(k.value for k in kinds - {Kind.READ}))
        raise GuardError(
            f"this call is '{label}' and is disabled on this server; "
            f"the owner must set {', '.join(missing)}"
        )


@dataclass
class _Plan:
    args_digest: str
    state_digest: str
    expires_at: float


class PlanStore:
    """Single-use plan ids binding an apply call to the dry-run the user saw."""

    def __init__(
        self, ttl: float = PLAN_TTL_SECONDS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._plans: dict[str, _Plan] = {}

    @property
    def ttl(self) -> float:
        return self._ttl

    def issue(self, args_digest: str, state_digest: str) -> str:
        self._gc()
        while len(self._plans) >= MAX_LIVE_PLANS:
            del self._plans[next(iter(self._plans))]  # evict the oldest
        plan_id = "plan_" + secrets.token_hex(16)
        self._plans[plan_id] = _Plan(args_digest, state_digest, self._clock() + self._ttl)
        return plan_id

    def consume(self, plan_id: str | None, args_digest: str, state_digest: str) -> None:
        if not plan_id:
            raise GuardError(
                "this change needs confirmation: run it with dry_run=true, show the plan "
                "to the user, then repeat the same call with dry_run=false and the "
                "returned plan_id"
            )
        plan = self._plans.pop(plan_id, None)  # single use, even if a check below fails
        self._gc()
        if plan is None:
            raise GuardError(f"unknown or already used plan_id {plan_id!r}; run a new dry-run")
        if self._clock() > plan.expires_at:
            minutes = int(self._ttl // 60)
            raise GuardError(f"plan_id expired after {minutes} minutes; run a new dry-run")
        if plan.args_digest != args_digest:
            raise GuardError(
                "arguments differ from the dry-run this plan_id belongs to; run a new dry-run"
            )
        if plan.state_digest != state_digest:
            raise GuardError(
                "the object changed since the dry-run; run a new dry-run and review the diff"
            )

    def _gc(self) -> None:
        now = self._clock()
        for plan_id in [k for k, p in self._plans.items() if p.expires_at < now]:
            del self._plans[plan_id]


def check_cap(
    name: str, value: Decimal | None, cap: Decimal | None, override: str | None, env_var: str
) -> None:
    if value is None or cap is None or override == OVER_CAP:
        return
    if value > cap:
        raise GuardError(
            f"{name}={value} exceeds {env_var}={cap}; pass override='{OVER_CAP}' "
            "only if the user explicitly confirmed this amount"
        )


def check_increase(
    name: str,
    old: Decimal | None,
    new: Decimal | None,
    max_pct: Decimal,
    override: str | None,
) -> None:
    # old is None means the object is being created: create paths use check_cap instead.
    if override == OVER_CAP or old is None or new is None or new <= old:
        return
    if old == 0 or (new - old) / old * 100 > max_pct:
        raise GuardError(
            f"{name} rises from {old} to {new}, more than OPENAI_ADS_MAX_INCREASE_PCT="
            f"{max_pct}%; pass override='{OVER_CAP}' only if the user explicitly confirmed it"
        )


def check_limit_removal(name: str, override: str | None) -> None:
    if override != OVER_CAP:
        raise GuardError(
            f"removing {name} lifts the spend ceiling entirely; pass override='{OVER_CAP}' "
            "only if the user explicitly confirmed it"
        )


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def validate_id(value: str, name: str = "id") -> str:
    """Object ids go into URL paths: allow only safe characters."""
    text = str(value).strip()
    if not _ID_RE.match(text):
        raise GuardError(f"invalid {name}: {value!r}")
    return text


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa")


def validate_public_url(url: str, name: str = "url") -> str:
    """URLs are passed to the API as-is; refuse local and private targets anyway.

    Syntactic check only: no DNS resolution is done, so a public-looking hostname that
    resolves to a private address is not detected here.
    """
    text = str(url).strip()
    if len(text) > 2048:
        raise GuardError(f"{name} is longer than 2048 characters")
    if re.search(r"[\x00-\x20\x7f\\]", text):
        raise GuardError(f"{name} contains whitespace, control or backslash characters")
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018  (raises ValueError on a malformed port)
    except ValueError:
        raise GuardError(f"{name} is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise GuardError(f"{name} must be an absolute http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise GuardError(f"{name} must not contain a user name or password")
    if "%" in parts.hostname:
        raise GuardError(f"{name} has an encoded host name")
    # NFKC turns look-alike digits and dots into the ASCII ones a resolver would use.
    host = unicodedata.normalize("NFKC", parts.hostname).replace("\u3002", ".")
    host = host.lower().rstrip(".")
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        raise GuardError(f"{name} points to a local host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if re.fullmatch(r"[0-9a-fx.]+", host) and (
            labels[-1].isdigit() or any(x.startswith("0x") for x in labels)
        ):
            raise GuardError(f"{name} uses a non-standard numeric host") from None
        if "." not in host:
            raise GuardError(f"{name} must use a full domain name") from None
        return text
    if not ip.is_global or ip in _NAT64:
        raise GuardError(f"{name} points to a private or reserved address")
    return text


def resolve_local_file(path: str, allow_dir: Path | None, max_bytes: int) -> Path:
    """Resolve a local file strictly inside OPENAI_ADS_ALLOW_LOCAL_DIR (symlinks followed).

    Callers must read through the returned real path with a cap (``read(max_bytes + 1)``):
    the size check here is racy (TOCTOU).
    """
    if allow_dir is None:
        raise GuardError("local files are disabled; the owner must set OPENAI_ADS_ALLOW_LOCAL_DIR")
    try:
        root = allow_dir.resolve()
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        real = candidate.resolve()
    except (OSError, ValueError, RuntimeError):
        raise GuardError(f"{path!r} is not a valid path") from None
    if not real.is_relative_to(root):
        raise GuardError(f"{path!r} is outside OPENAI_ADS_ALLOW_LOCAL_DIR")
    if not real.is_file():
        raise GuardError(f"{path!r} is not a file")
    if real.stat().st_size > max_bytes:
        raise GuardError(f"{path!r} is larger than {max_bytes} bytes")
    return real
