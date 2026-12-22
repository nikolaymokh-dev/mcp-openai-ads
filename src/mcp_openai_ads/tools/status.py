"""set_status: activate, pause or archive the ad account, campaigns, ad groups and ads."""

from __future__ import annotations

from typing import Any, Literal

from ..drafts import draft_error, find_drafts
from ..editing import present
from ..errors import AdsAPIError, GuardError
from ..executor import MAX_BATCH, Mutation
from ..guards import Kind, check_kinds, validate_id
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

Entity = Literal["account", "campaign", "ad_group", "ad"]
Status = Literal["active", "paused", "archived"]

COLLECTIONS = {"campaign": "/campaigns", "ad_group": "/ad_groups", "ad": "/ads"}
ACTIONS = {"active": "activate", "paused": "pause", "archived": "archive"}
# Activation starts spending: show the money settings and refuse if they change meanwhile.
MONEY = {"campaign": ("budget",), "ad_group": ("bidding_config",)}
KINDS = {"paused": Kind.WRITE, "active": Kind.SPEND, "archived": Kind.DESTRUCTIVE}
WARNINGS = {
    "active": (
        "Activation can start delivery and spend; delivery may not start until "
        "parent objects are active and reviews pass."
    ),
    "archived": "Archiving is irreversible: archived objects cannot be reactivated.",
}


def _endpoints() -> tuple[tuple[str, str], ...]:
    eps = [
        ("POST", f"{base}/{{id}}/{action}")
        for base in COLLECTIONS.values()
        for action in ACTIONS.values()
    ]
    eps += [("POST", "/ad_account/activate"), ("POST", "/ad_account/pause")]
    return tuple(eps)


def register(reg: Registrar, rt: Runtime) -> None:
    @reg.tool(
        ToolSpec("set_status", "core", (Kind.WRITE, Kind.SPEND, Kind.DESTRUCTIVE), _endpoints())
    )
    async def set_status(
        entity: Entity,
        status: Status,
        ids: list[str] | None = None,
        account: str | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Change status: paused (safe), active (starts spend), archived (irreversible).
        entity: account | campaign | ad_group | ad; ids required except for account
        (max 50 per call). dry_run=true (default) only previews. To apply, repeat the call
        with dry_run=false; active/archived also need the plan_id from that preview
        (single use, 10 min), pause does not. account is required when several accounts
        are configured. If a result has applied="unknown" or the response has
        stopped=true, re-read the state before retrying."""
        kind = KINDS[status]
        check_kinds(rt.config, {kind})
        oids: list[str] = []
        if entity == "account":
            if ids:
                raise GuardError("entity=account takes no ids")
            if status == "archived":
                raise GuardError("an ad account cannot be archived")
        else:
            if not ids:
                raise GuardError(f"ids are required for entity={entity}")
            checked = [validate_id(raw, f"{entity} id") for raw in ids]
            oids = list(dict.fromkeys(checked))
            if len(oids) > MAX_BATCH:
                raise GuardError(f"at most {MAX_BATCH} ids per call")
        acc = await rt.accounts.pick(account, mutation=True)
        if entity == "account":
            mutations = [
                Mutation(
                    "POST",
                    f"/ad_account/{ACTIONS[status]}",
                    kinds=frozenset({kind}),
                    read_path="/ad_account",
                    watch=("status",),
                    expect={"status": status},
                    label=f"account {acc.alias} → {status}",
                )
            ]
        else:
            base = COLLECTIONS[entity]
            money = MONEY.get(entity, ()) if status == "active" else ()
            mutations = [
                Mutation(
                    "POST",
                    f"{base}/{oid}/{ACTIONS[status]}",
                    kinds=frozenset({kind}),
                    read_path=f"{base}/{oid}",
                    watch=("status", *money),
                    context=money,
                    expect={"status": status},
                    label=f"{entity} {oid} → {status}",
                )
                for oid in oids
            ]
        warnings = [WARNINGS[status]] if status in WARNINGS else []
        # Looked up first: a failure after an activation would hide that it was sent.
        info = await rt.accounts.info(acc) if status == "active" and entity in MONEY else None
        try:
            out = await rt.executor.run(
                acc, mutations, dry_run=dry_run, plan_id=plan_id, tool="set_status",
                warnings=warnings,
            )
            return present(out, info) if info else out
        except AdsAPIError as exc:
            # The API lists draft campaigns but answers 404 when one is read by id.
            if exc.status != 404 or exc.method != "GET" or entity == "account":
                raise
            drafts = await find_drafts(rt, acc, COLLECTIONS[entity], oids)
            if not drafts:
                raise
            raise draft_error(entity, drafts) from None
