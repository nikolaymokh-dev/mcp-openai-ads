import json

import pytest

from mcp_openai_ads.errors import GuardError

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
AD = {
    "id": "ad_1", "name": "Ad 1", "status": "active", "review_status": "approved",
    "creative": {
        "type": "chat_card", "title": "Old title", "body": "Old", "file_id": "file_1",
        "target_url": "https://example.com/", "image_url": "https://cdn.example.com/x.png",
    },
}


@pytest.fixture(autouse=True)
def _account(mock_api):
    mock_api.get("/ad_account").respond(
        json={"id": "adacct_5", "currency_code": "USD", "legal_name": "L", "brand_name": "B",
              "account_name": "A", "url": "https://example.com/"}
    )


def sent(route):
    return json.loads(route.calls.last.request.content)


GOOD = dict(ad_group_id="adgrp_1", name="Promo 1", title="Promo", body="Online",
            target_url="https://example.com/ru", file_id="file_1")


async def test_create_ad(h, mock_api):
    write = mock_api.post("/ads").respond(json={"id": "ad_9"})
    mock_api.get("/ads/ad_9").respond(json={"id": "ad_9"})
    await h.call("create_ad", **GOOD, dry_run=False)
    assert sent(write) == {
        "ad_group_id": "adgrp_1", "name": "Promo 1", "status": "paused",
        "creative": {"type": "chat_card", "title": "Promo", "body": "Online",
                     "target_url": "https://example.com/ru", "file_id": "file_1"},
    }


@pytest.mark.parametrize(
    "kwargs, message",
    [
        (dict(title="ab"), "title"),
        (dict(title="x" * 51), "title"),
        (dict(body="x" * 101), "body"),
        (dict(target_url="http://localhost/x"), "local"),
        (dict(file_id=None), "file_id"),
        (dict(file_ids=["f1", "f2", "f3", "f4"]), "either"),
        (dict(file_id=None, file_ids=["f1", "f2", "f3"]), "4"),
        (dict(file_id=None, file_ids=["f1", "f1", "f2", "f3"]), "distinct"),
    ],
)
async def test_create_ad_invalid(h, mock_api, kwargs, message):
    with pytest.raises(GuardError, match=message):
        await h.call("create_ad", **{**GOOD, **kwargs})


async def test_update_title_sends_whole_creative(h, mock_api):
    mock_api.get("/ads/ad_1").respond(json=AD)
    write = mock_api.post("/ads/ad_1").respond(json={})
    out = await h.call("update_ad", ad_id="ad_1", title="New title", dry_run=False)
    assert sent(write) == {
        "creative": {"type": "chat_card", "title": "New title", "body": "Old",
                     "file_id": "file_1", "target_url": "https://example.com/"}
    }
    assert any("review" in w for w in out["warnings"])


async def test_update_multi_image_ad_keeps_images(h, mock_api):
    creative = {"type": "chat_card", "title": "Old", "body": "B", "target_url": "https://example.com/",
                "images": [{"file_id": f} for f in ("f1", "f2", "f3", "f4")]}
    mock_api.get("/ads/ad_1").respond(json={**AD, "creative": creative})
    write = mock_api.post("/ads/ad_1").respond(json={})
    await h.call("update_ad", ad_id="ad_1", body="New", dry_run=False)
    assert sent(write)["creative"] == {"type": "chat_card", "title": "Old", "body": "New"}


async def test_update_template_ad_refused(h, mock_api):
    mock_api.get("/ads/ad_1").respond(
        json={**AD, "creative": {"type": "product_ad_template", "title": "T", "body": ""}}
    )
    with pytest.raises(GuardError, match="product"):
        await h.call("update_ad", ad_id="ad_1", title="New title")


async def test_preview_ad_is_read_and_returns_url(make_server, mock_api):
    h = make_server(read_only=True)
    mock_api.post("/ads/ad_1/preview").respond(
        json={"data": [{"body": '<iframe src="https://p.example.com/a?x=1&amp;y=2"></iframe>'}]}
    )
    out = await h.call("preview_ad", ad_id="ad_1")
    assert out["preview_url"] == "https://p.example.com/a?x=1&y=2"


async def test_upload_by_url(h, mock_api):
    write = mock_api.post("/upload").respond(json={"file_id": "file_7"})
    out = await h.call("upload_image", image_url="https://example.com/a.png", dry_run=False)
    assert out["results"][0]["after"]["file_id"] == "file_7"
    assert sent(write) == {"image_url": "https://example.com/a.png"}


async def test_upload_local_file(make_server, mock_api, tmp_path):
    (tmp_path / "a.png").write_bytes(PNG)
    (tmp_path / "b.png").write_text("not an image, maybe a password list")
    h = make_server(allow_local_dir=tmp_path)
    write = mock_api.post("/upload").respond(json={"file_id": "file_7"})
    await h.call("upload_image", file_path="a.png", dry_run=False)
    assert PNG in write.calls.last.request.content
    with pytest.raises(GuardError, match="PNG"):
        await h.call("upload_image", file_path="b.png", dry_run=False)
    with pytest.raises(GuardError, match="exactly one"):
        await h.call("upload_image")
    assert write.call_count == 1


async def test_brand_name_change_needs_plan(h, mock_api):
    write = mock_api.post("/ad_account/brand").respond(json={})
    with pytest.raises(GuardError, match="needs confirmation"):
        await h.call("update_brand", brand_name="EAI", dry_run=False)
    plan = await h.call("update_brand", brand_name="EAI")
    assert plan["plan_id"] and any("pause" in w for w in plan["warnings"])
    assert plan["changes"][0]["diff"] == {"brand_name": {"from": "B", "to": "EAI"}}
    assert not write.called


async def test_brand_url_only_is_plain_write(h, mock_api):
    write = mock_api.post("/ad_account/brand").respond(json={})
    out = await h.call("update_brand", url="https://example.com/", dry_run=False)
    assert out["results"][0]["verified"] is True and sent(write) == {"url": "https://example.com/"}
    with pytest.raises(GuardError, match="<"):
        await h.call("update_brand", account_name="a<b")


async def test_multi_image_create_is_verified(h, mock_api):
    ids = ["f1", "f2", "f3", "f4"]
    mock_api.post("/ads").respond(json={"id": "ad_9"})
    mock_api.get("/ads/ad_9").respond(
        json={"id": "ad_9", "name": "Promo 1", "status": "paused",
              "creative": {"type": "chat_card", "title": "Promo", "body": "Online",
                           "target_url": "https://example.com/ru",
                           "images": [{"file_id": f, "url": None} for f in ids]}}
    )
    args = {**GOOD, "file_id": None, "file_ids": ids}
    out = await h.call("create_ad", **args, dry_run=False)
    assert out["results"][0]["verified"] is True


async def test_blank_urls_are_refused(h, mock_api):
    mock_api.get("/ads/ad_1").respond(json=AD)
    with pytest.raises(GuardError, match="target_url"):
        await h.call("update_ad", ad_id="ad_1", title="New title", target_url="")
    with pytest.raises(GuardError, match="url"):
        await h.call("update_brand", account_name="EAI", url="")


async def test_favicon_alone_is_not_claimed_verified(h, mock_api):
    mock_api.post("/ad_account/brand").respond(json={})
    out = await h.call("update_brand", favicon_file_id="file_1", dry_run=False)
    assert out["results"][0]["verified"] is None


@pytest.mark.parametrize("title, body, count", [("x" * 32, "y" * 54, 0), ("x" * 33, "y" * 55, 2)])
async def test_long_text_warning(h, mock_api, title, body, count):
    mock_api.get("/ads/ad_1").respond(json=AD)
    for out in (
        await h.call("create_ad", **{**GOOD, "title": title, "body": body}),
        await h.call("update_ad", ad_id="ad_1", title=title, body=body),
    ):
        assert sum("cut off" in w for w in out["warnings"]) == count
