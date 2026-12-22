"""Runs mutations through the guardrails: kinds → plan → request → read-back → audit."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .audit import AuditLog
from .client import AdsClient
from .config import AccountConfig, Config
from .errors import AdsAPIError, GuardError
from .guards import PLAN_TTL_SECONDS, Kind, PlanStore, check_kinds, validate_id

MAX_BATCH = 50
SHOW_FIELDS = ("id", "name", "status", "review_status")
PLAN_KINDS = frozenset({Kind.SPEND, Kind.DESTRUCTIVE})


@dataclass(frozen=True)
class Mutation:
    """One API change. `read_path` is the GET used for the diff, plan state and read-back.

    Creates have nothing to read before; `read_after` ("/campaigns/{id}") is read back with
    the id from the answer. `expect` keys listed in `loose` are shown in the diff but not
    verified, because the API never returns them. `compare` replaces the default matching
    for a key as compare(actual, wanted). `assumed` is the watched state the caller based its
    decision on: if it changed before the request is prepared, the call is refused. `context`
    fields of the current object are shown in the preview. `file` is (name, content, type).
    """

    method: str
    path: str
    body: dict[str, Any] | None = None
    kinds: frozenset[Kind] = frozenset({Kind.WRITE})
    read_path: str | None = None
    watch: tuple[str, ...] = ()
    expect: dict[str, Any] = field(default_factory=dict)
    create: bool = False
    require_plan: bool | None = None  # None: required for spend and destructive kinds
    label: str = ""
    read_after: str | None = None
    loose: tuple[str, ...] = ()
    show: tuple[str, ...] = ()
    file: tuple[str, bytes, str] | None = field(default=None, repr=False)
    compare: Mapping[str, Callable[[Any, Any], bool]] = field(default_factory=dict)
    assumed: dict[str, Any] | None = None
    context: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.read_path and not self.watch and _needs_plan([self]):
            raise ValueError("a mutation that needs a plan must watch some state")

    def saved_as(self, key: str, actual: Any) -> bool:
        return self.compare.get(key, matches)(actual, self.expect[key])


def matches(actual: Any, wanted: Any) -> bool:
    """`actual` has everything in `wanted`; extra keys added by the API are fine."""
    if isinstance(wanted, dict):
        return isinstance(actual, dict) and all(
            matches(actual.get(k), v) for k, v in wanted.items()
        )
    if isinstance(wanted, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(wanted)
            and all(matches(a, w) for a, w in zip(actual, wanted, strict=True))
        )
    return bool(actual == wanted)


def digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def project(obj: Any, fields: Sequence[str]) -> dict[str, Any]:
    if not isinstance(obj, dict):
        return {}
    return {f: obj.get(f) for f in fields if f in obj}


def _needs_plan(mutations: Sequence[Mutation]) -> bool:
    return any(m.require_plan is True or bool(m.kinds & PLAN_KINDS) for m in mutations)


def _request(m: Mutation) -> dict[str, Any]:
    out: dict[str, Any] = {"method": m.method, "path": m.path, "body": m.body}
    if m.file:
        name, content, _ = m.file
        out["file"] = {
            "name": name,
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return out


def _describe(m: Mutation, before: Any) -> dict[str, Any]:
    current = before if isinstance(before, dict) else {}
    diff = {
        k: {"from": current.get(k), "to": v}
        for k, v in m.expect.items()
        if not m.saved_as(k, current.get(k))
    }
    out = {"label": m.label or f"{m.method} {m.path}", "request": _request(m), "diff": diff}
    if m.context:
        out["current"] = project(current, m.context)
    return out


def _next_hint(plan_id: str | None, ttl: float = PLAN_TTL_SECONDS) -> str:
    if plan_id:
        return (
            "Nothing was sent. Show this plan to the user. To apply, repeat the same call "
            f"with dry_run=false and plan_id='{plan_id}' (single use, valid "
            f"{int(ttl // 60)} minutes)."
        )
    return (
        "Nothing was sent. Show this plan to the user; to apply, repeat the same call "
        "with dry_run=false."
    )


class Executor:
    def __init__(
        self, config: Config, client: AdsClient, audit: AuditLog, plans: PlanStore
    ) -> None:
        self._config = config
        self._client = client
        self._audit = audit
        self._plans = plans

    async def run(
        self,
        acc: AccountConfig,
        mutations: Sequence[Mutation],
        *,
        dry_run: bool,
        plan_id: str | None,
        tool: str,
        warnings: Sequence[str] = (),
        declared: Iterable[Kind] | None = None,
    ) -> dict[str, Any]:
        if not mutations:
            raise GuardError("nothing to change")
        if len(mutations) > MAX_BATCH:
            raise GuardError(f"at most {MAX_BATCH} objects per call")
        kinds = frozenset().union(*(m.kinds for m in mutations))
        if declared is not None and not kinds <= set(declared):
            extra = ", ".join(sorted(k.value for k in kinds - set(declared)))
            raise GuardError(f"tool {tool} does not declare the kind: {extra}")
        check_kinds(self._config, kinds)
        seen: set[tuple[str, str, str]] = set()
        for m in mutations:
            if not m.create:
                ident = (m.method, m.path, digest(_request(m)))
                if ident in seen:
                    raise GuardError(f"duplicate change in one call: {m.method} {m.path}")
                seen.add(ident)
        needs_plan = _needs_plan(mutations)
        warnings = list(warnings)
        if not dry_run:
            if needs_plan and not plan_id:
                self._plans.consume(None, "", "")  # raises the standard "needs plan" error
            self._audit.check_writable()
        if plan_id and not needs_plan:
            if not dry_run:
                warnings.append("plan_id not needed, ignored")
            plan_id = None
        befores = [await self._read(acc, m) for m in mutations]
        pairs = list(zip(mutations, befores, strict=True))
        for m, before in pairs:
            if m.assumed is not None and project(before, m.watch) != m.assumed:
                raise GuardError(
                    f"{m.path} was changed while this call was being prepared; nothing was "
                    "sent, start again from the current state"
                )
        args_digest = digest([tool, acc.alias, [_request(m) for m in mutations]])
        state_digest = digest([project(b, m.watch) for m, b in pairs])
        base = {
            "account": acc.alias,
            "kinds": sorted(k.value for k in kinds),
            "warnings": warnings,
        }
        if dry_run:
            new_plan = self._plans.issue(args_digest, state_digest) if needs_plan else None
            ttl = self._plans.ttl
            changes = [_describe(m, b) for m, b in pairs]
            for m, c in zip(mutations, changes, strict=True):
                if m.expect and not c["diff"]:
                    base["warnings"] = [
                        *base["warnings"],
                        f"{c['label']}: already in the target state (no change)",
                    ]
            return {
                "dry_run": True,
                **base,
                "plan_id": new_plan,
                "changes": changes,
                "next": _next_hint(new_plan, ttl),
            }
        if needs_plan:
            self._plans.consume(plan_id, args_digest, state_digest)
        ordinals: dict[str, int] = {}
        results: list[dict[str, Any]] = []
        for index, (m, before) in enumerate(pairs):
            req_digest = digest([acc.alias, m.method, m.path, m.body])
            ordinal = ordinals.get(req_digest, 0)
            ordinals[req_digest] = ordinal + 1
            key = f"mcp-{digest([acc.alias, m.method, m.path, m.body, ordinal])[:32]}"
            try:
                item = await self._apply(acc, m, before, plan_id, key, tool)
            except Exception as exc:
                if index == 0:
                    raise
                if isinstance(exc, AdsAPIError):
                    err: dict[str, Any] = exc.to_dict()
                else:
                    err = {"message": self._audit.redact_text(f"{type(exc).__name__}: {exc}")[:500]}
                results.append({**_describe(m, before), "applied": False, "error": err})
                return {
                    "dry_run": False,
                    **base,
                    "results": results,
                    "stopped": True,
                    "not_attempted": [_request(x) for x in mutations[index + 1 :]],
                }
            if "audit_error" in item:
                outcome = "applied" if item["applied"] is True else "unknown"
                base["warnings"] = [
                    *base["warnings"],
                    f"audit log entry failed for {m.method} {m.path}; outcome: {outcome}",
                ]
            results.append(item)
            if (
                item["applied"] == "unknown"
                and m.kinds & PLAN_KINDS
                and index + 1 < len(pairs)
            ):
                base["warnings"] = [
                    *base["warnings"],
                    "stopped after an uncertain outcome; check state before retrying",
                ]
                return {
                    "dry_run": False,
                    **base,
                    "results": results,
                    "stopped": True,
                    "not_attempted": [_request(x) for x in mutations[index + 1 :]],
                }
        return {"dry_run": False, **base, "results": results}

    async def _read(self, acc: AccountConfig, m: Mutation) -> Any:
        if not m.read_path:
            return None
        return await self._client.get(acc, m.read_path)

    async def _apply(
        self,
        acc: AccountConfig,
        m: Mutation,
        before: Any,
        plan_id: str | None,
        key: str | None,
        tool: str,
    ) -> dict[str, Any]:
        key = key if m.create else None
        entry = {
            "tool": tool,
            "account": acc.alias,
            "kinds": sorted(k.value for k in m.kinds),
            "method": m.method,
            "path": m.path,
            "body": m.body,
            **({"file": _request(m)["file"]} if m.file else {}),
            "before": before,
            "plan_id": plan_id,
        }
        show = SHOW_FIELDS + m.watch + m.show
        try:
            if m.file:
                result = await self._client.request(
                    acc, m.method, m.path, data=m.body, files={"file": m.file},
                    idempotency_key=key,
                )
            else:
                result = await self._client.request(
                    acc, m.method, m.path, json=m.body, idempotency_key=key
                )
        except AdsAPIError as exc:
            if not exc.uncertain:
                raise
            fallback = {**entry, "outcome": "uncertain", "after": None, "error": exc.to_dict()}
            after, verified = await self._verify_audited(acc, m, None, fallback)
            item = {
                **_describe(m, before),
                "applied": "unknown",
                "verified": verified,
                "after": project(after, show),
                "error": exc.to_dict(),
            }
            if m.create and not m.read_path:
                item["next"] = (
                    "check whether it was created (list the objects) before retrying; "
                    "if retrying, repeat the identical call - the Idempotency-Key is "
                    "derived from the arguments"
                )
            self._audit_safely(
                item, {**fallback, "after": after, "verified": verified}
            )
            return item
        except GuardError:
            raise  # refused before anything was sent
        except BaseException as exc:  # cancellation or an unexpected error after the send
            self._audit_safely(
                {}, {**entry, "outcome": "uncertain", "error": type(exc).__name__}
            )
            raise
        fallback = {**entry, "outcome": "applied", "after": result}
        after, verified = await self._verify_audited(acc, m, result, fallback)
        item = {
            **_describe(m, before),
            "applied": True,
            "verified": verified,
            "after": project(after, show),
        }
        if unverified := [k for k in m.loose if k in m.expect]:
            item["not_verified"] = unverified
        if m.create and item["after"].get("status") not in (None, m.expect.get("status")):
            item["warning"] = (
                "the returned object is not newly paused: an identical one probably already "
                "existed and was changed since; use a different name to create another"
            )
        self._audit_safely(
            item, {**entry, "outcome": "applied", "after": after, "verified": verified}
        )
        return item

    async def _verify_audited(
        self, acc: AccountConfig, m: Mutation, result: Any, fallback: dict[str, Any]
    ) -> tuple[Any, bool | None]:
        try:
            return await self._verify(acc, m, result)
        except BaseException:  # cancelled while reading back: still leave an audit line
            self._audit_safely({}, {**fallback, "verified": None})
            raise

    def _audit_safely(self, item: dict[str, Any], record: dict[str, Any]) -> None:
        try:
            self._audit.record(record)
        except Exception as exc:
            try:
                msg = self._audit.redact_text(str(exc))[:200]
            except Exception:
                msg = type(exc).__name__
            item["audit_error"] = msg

    async def _verify(
        self, acc: AccountConfig, m: Mutation, result: Any
    ) -> tuple[Any, bool | None]:
        after = result
        read_path = m.read_path
        if m.read_after:
            try:
                read_path = m.read_after.format(id=validate_id(result["id"]))
            except (GuardError, KeyError, TypeError):
                return result, None  # e.g. an uncertain create: there is no id to read
        if read_path:
            try:
                after = await self._client.get(acc, read_path)
            except Exception:  # a read-back problem must never undo an applied change
                return result, None
        if not m.expect or not isinstance(after, dict):
            return after, None
        strict = [k for k in m.expect if k not in m.loose]
        if not strict:
            return after, None
        return after, all(m.saved_as(k, after.get(k)) for k in strict)
