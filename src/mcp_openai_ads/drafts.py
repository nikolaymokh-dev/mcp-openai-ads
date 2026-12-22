"""Draft objects: the API lists draft campaigns but answers 404 when one is read by id."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .config import AccountConfig
from .errors import AdsError, GuardError
from .runtime import Runtime

# Array parameters need the [] suffix: the API rejects repeated bare names.
WITH_ISSUES = {"include[]": ["serving_issues"]}


async def find_drafts(
    rt: Runtime, acc: AccountConfig, collection: str, ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Which of `ids` are drafts, by id, according to the collection listing."""
    wanted = set(ids)
    try:
        page = await rt.client.paginate(acc, collection, WITH_ISSUES)
    except AdsError:
        return {}  # only an explanation is lost; the caller reports the original error
    return {
        o["id"]: o
        for o in page["data"]
        if isinstance(o, dict) and o.get("is_draft") and o.get("id") in wanted
    }


def draft_error(entity: str, ids: Iterable[str]) -> GuardError:
    return GuardError(
        f"{entity} {', '.join(ids)}: still a draft, the API does not return it by id, so it "
        "cannot be changed here. Nothing was sent. Publish it in Ads Manager first."
    )
