"""create_ad, update_ad, preview_ad, upload_image and update_brand."""

from __future__ import annotations

import html
import re
from typing import Any, Literal

from ..editing import WRITE, check_text, compact, read_current
from ..errors import AdsResponseError, GuardError
from ..executor import Mutation
from ..guards import (
    Kind,
    check_kinds,
    resolve_local_file,
    validate_id,
    validate_public_url,
)
from ..registry import Registrar, ToolSpec
from ..runtime import Runtime

MAX_IMAGE_BYTES = 20 * 1024 * 1024
REVIEW_WARNING = "a changed creative goes through review again and may stop showing meanwhile"
# Ads Manager shows these limits; the API accepts 50 and 100 and its docs do not mention them.
SHORT = {"title": 32, "body": 54}
BRAND_WARNING = "changing the legal or brand name pauses all ads until the account passes review"


def _long_text(texts: dict[str, Any]) -> list[str]:
    return [
        f"{key} has {len(texts[key])} characters: over {limit} it may be cut off in some placements"
        for key, limit in SHORT.items()
        if len(texts.get(key) or "") > limit
    ]


def _images(file_id: str | None, file_ids: list[str] | None) -> dict[str, Any]:
    if file_id and file_ids:
        raise GuardError("pass either file_id or file_ids")
    if file_id:
        return {"file_id": validate_id(file_id, "file id")}
    if file_ids is None:
        return {}
    ids = [validate_id(x, "file id") for x in file_ids]
    if not 4 <= len(ids) <= 6:
        raise GuardError("file_ids takes 4-6 square images; for one image use file_id")
    if len(set(ids)) != len(ids):
        raise GuardError("file_ids must be distinct")
    return {"file_ids": ids}


def _expected(payload: dict[str, Any]) -> dict[str, Any]:
    """The API answers with images[].file_id, never with file_ids."""
    creative = payload.get("creative") or {}
    if "file_ids" not in creative:
        return payload
    wanted = {k: v for k, v in creative.items() if k != "file_ids"}
    wanted["images"] = [{"file_id": x} for x in creative["file_ids"]]
    return {**payload, "creative": wanted}


def _mime(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise GuardError("the file is not a PNG, JPEG or WebP image")


def register(reg: Registrar, rt: Runtime) -> None:
    async def run(tool: str, account: Any, mutation: Mutation, **kw: Any) -> dict[str, Any]:
        return await rt.executor.run(account, [mutation], tool=tool, declared=(Kind.WRITE,), **kw)

    @reg.tool(ToolSpec("create_ad", "core", (Kind.WRITE,), (("POST", "/ads"),)))
    async def create_ad(
        ad_group_id: str,
        name: str,
        title: str,
        body: str,
        target_url: str,
        file_id: str | None = None,
        file_ids: list[str] | None = None,
        account: str | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a paused ad: title 3-50 characters (best up to 32), body up to 100 (best up to
        54), landing page URL and an image from upload_image (file_id; or file_ids with 4-6
        square images on enabled accounts). name is internal. dry_run=true (default) previews.
        The ad is reviewed before it can show. Repeating an identical create returns the same
        ad."""
        check_kinds(rt.config, WRITE)
        images = _images(file_id, file_ids)
        if not images:
            raise GuardError("pass file_id from upload_image")
        payload = {
            "ad_group_id": validate_id(ad_group_id, "ad group id"),
            "name": check_text(name, "name", 3, 1000),
            "status": "paused",
            "creative": {
                "type": "chat_card",
                "title": check_text(title, "title", 3, 50),
                "body": check_text(body, "body", 0, 100),
                "target_url": validate_public_url(target_url, "target_url"),
                **images,
            },
        }
        acc = await rt.accounts.pick(account, mutation=True)
        mutation = Mutation(
            "POST",
            "/ads",
            body=payload,
            create=True,
            read_after="/ads/{id}",
            expect=_expected({k: payload[k] for k in ("name", "status", "creative")}),
            show=("creative",),
            label=f"create ad {payload['name']!r}",
        )
        return await run(
            "create_ad",
            acc,
            mutation,
            dry_run=dry_run,
            plan_id=plan_id,
            warnings=_long_text(payload["creative"]),
        )

    @reg.tool(ToolSpec("update_ad", "core", (Kind.WRITE,), (("POST", "/ads/{ad_id}"),)))
    async def update_ad(
        ad_id: str,
        name: str | None = None,
        title: str | None = None,
        body: str | None = None,
        target_url: str | None = None,
        file_id: str | None = None,
        file_ids: list[str] | None = None,
        account: str | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Change an ad; omitted fields stay as they are. Any change of title, body, URL or
        image sends the ad to review again. Status is changed with set_status.
        dry_run=true (default) previews."""
        check_kinds(rt.config, WRITE)
        oid = validate_id(ad_id, "ad id")
        images = _images(file_id, file_ids)
        changes = compact(
            {
                "title": None if title is None else check_text(title, "title", 3, 50),
                "body": None if body is None else check_text(body, "body", 0, 100),
                "target_url": None
                if target_url is None
                else validate_public_url(target_url, "target_url"),
            }
        )
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = check_text(name, "name", 3, 1000)
        if not (payload or changes or images):
            raise GuardError("nothing to change")
        acc = await rt.accounts.pick(account, mutation=True)
        saved = await read_current(rt, acc, "ad", "/ads", oid)
        warnings = []
        if changes or images:
            old = saved.get("creative")
            if not isinstance(old, dict) or old.get("type") != "chat_card":
                raise GuardError("only chat_card ads can be edited here, not product templates")
            multi = len(old.get("images") or []) > 1
            # The API wants the whole creative back; several images are kept when omitted.
            kept = ("title", "body", "price") + (() if multi else ("target_url", "file_id"))
            creative = {"type": "chat_card", **compact({k: old.get(k) for k in kept})}
            if not multi and not images and old.get("image_crop"):
                creative["image_crop"] = old["image_crop"]
            if "file_ids" in images:
                creative.pop("file_id", None)
                creative.pop("price", None)
                if old.get("target_url"):
                    creative["target_url"] = old["target_url"]
            elif multi and images:
                raise GuardError("this ad has several images: pass file_ids, not file_id")
            creative.update(changes)
            creative.update(images)
            payload["creative"] = creative
            warnings.append(REVIEW_WARNING)
            warnings.extend(_long_text(changes))
        mutation = Mutation(
            "POST",
            f"/ads/{oid}",
            body=payload,
            read_path=f"/ads/{oid}",
            watch=("status", *payload),
            expect=_expected(payload),
            label=f"update ad {oid}",
        )
        return await run(
            "update_ad", acc, mutation, dry_run=dry_run, plan_id=plan_id, warnings=warnings
        )

    @reg.tool(ToolSpec("preview_ad", "core", (Kind.READ,), (("POST", "/ads/{ad_id}/preview"),)))
    async def preview_ad(ad_id: str, account: str | None = None) -> dict[str, Any]:
        """Link to a temporary preview of an ad (valid for 24 hours). Works for paused ads,
        not for drafts."""
        oid = validate_id(ad_id, "ad id")
        acc = await rt.accounts.pick(account)
        raw = await rt.client.request(acc, "POST", f"/ads/{oid}/preview", safe=True)
        try:
            frame = str(raw["data"][0]["body"])
        except (KeyError, IndexError, TypeError):
            raise AdsResponseError("the API returned no preview for this ad") from None
        found = re.search(r"""src=["']([^"']+)["']""", frame)
        if not found:
            return {"account": acc.alias, "ad_id": oid, "preview_html": frame[:5000]}
        return {"account": acc.alias, "ad_id": oid, "preview_url": html.unescape(found[1])}

    @reg.tool(ToolSpec("upload_image", "core", (Kind.WRITE,), (("POST", "/upload"),)))
    async def upload_image(
        image_url: str | None = None,
        file_path: str | None = None,
        purpose: Literal["ad", "account_favicon"] = "ad",
        account: str | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload an image and get its file_id (results[0].after.file_id) for create_ad, or
        for update_brand with purpose=account_favicon (min 128x128). Pass a public image_url
        or a PNG/JPEG/WebP file_path inside the folder the server owner allowed.
        dry_run=true (default) previews."""
        check_kinds(rt.config, WRITE)
        if bool(image_url) == bool(file_path):
            raise GuardError("pass exactly one of image_url and file_path")
        payload: dict[str, Any] = {} if purpose == "ad" else {"purpose": purpose}
        upload = None
        if image_url:
            payload["image_url"] = validate_public_url(image_url, "image_url")
        else:
            real = resolve_local_file(
                file_path or "", rt.config.allow_local_dir, MAX_IMAGE_BYTES
            )
            try:
                with real.open("rb") as fh:
                    content = fh.read(MAX_IMAGE_BYTES + 1)
            except OSError:
                raise GuardError("the image file cannot be read") from None
            if len(content) > MAX_IMAGE_BYTES:
                raise GuardError(f"the image is larger than {MAX_IMAGE_BYTES} bytes")
            upload = (real.name, content, _mime(content))
        acc = await rt.accounts.pick(account, mutation=True)
        mutation = Mutation(
            "POST",
            "/upload",
            body=payload or None,
            file=upload,
            show=("file_id",),
            label="upload image",
        )
        return await run("upload_image", acc, mutation, dry_run=dry_run, plan_id=plan_id)

    @reg.tool(ToolSpec("update_brand", "core", (Kind.WRITE,), (("POST", "/ad_account/brand"),)))
    async def update_brand(
        brand_name: str | None = None,
        legal_name: str | None = None,
        account_name: str | None = None,
        url: str | None = None,
        favicon_file_id: str | None = None,
        account: str | None = None,
        dry_run: bool = True,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Change how the advertiser is shown: brand_name (public), legal_name, account_name
        (internal), url, icon (file id from upload_image with purpose=account_favicon).
        A new brand or legal name pauses all ads until the account is reviewed, so it needs
        the plan_id from the preview. This is not the ChatGPT business profile."""
        check_kinds(rt.config, WRITE)
        payload: dict[str, Any] = {}
        names = {"brand_name": brand_name, "legal_name": legal_name, "account_name": account_name}
        for key, value in compact(names).items():
            payload[key] = check_text(value, key, 2, 1000)
            if "<" in value or ">" in value:
                raise GuardError(f"{key} must not contain < or >")
        if url is not None:
            payload["url"] = validate_public_url(url, "url")
        if favicon_file_id:
            payload["favicon_file_id"] = validate_id(favicon_file_id, "file id")
        if not payload:
            raise GuardError("nothing to change")
        renamed = "brand_name" in payload or "legal_name" in payload
        acc = await rt.accounts.pick(account, mutation=True)
        mutation = Mutation(
            "POST",
            "/ad_account/brand",
            body=payload,
            read_path="/ad_account",
            watch=("status", *(k for k in payload if k != "favicon_file_id")),
            expect=payload,
            loose=("favicon_file_id",),
            require_plan=True if renamed else None,
            label=f"update brand of account {acc.alias}",
        )
        return await run(
            "update_brand", acc, mutation, dry_run=dry_run, plan_id=plan_id,
            warnings=[BRAND_WARNING] if renamed else [],
        )
