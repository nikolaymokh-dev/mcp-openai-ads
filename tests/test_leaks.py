"""The API key must never reach tool output, errors, logs or the audit log."""

import io
import json
import logging

import httpx
import pytest

from mcp_openai_ads.config import AccountConfig
from mcp_openai_ads.errors import AdsAPIError
from mcp_openai_ads.redact import RedactingFilter

KEY_B = "test-key-bbbbbbbbbbbb"


def _blob(outputs, caplog, h) -> str:
    audit = h.rt.audit.path
    text = audit.read_text() if audit.exists() else ""
    return json.dumps(outputs, default=str) + caplog.text + text


async def test_key_never_leaks(h, acc_a, mock_api, caplog):
    key = acc_a.key
    caplog.set_level(logging.DEBUG)
    echo = {"error": {"message": f"invalid key {key}; Authorization: Bearer {key}"}}
    account = mock_api.get("/ad_account").respond(401, json=echo)
    mock_api.get("/campaigns/cmpn_1").respond(
        json={"id": "cmpn_1", "status": "active", "note": key}
    )
    pause = mock_api.post("/campaigns/cmpn_1/pause").respond(
        json={"id": "cmpn_1", "status": "paused", "note": key}
    )

    outputs = [await h.call("list_accounts")]
    with pytest.raises(AdsAPIError) as exc:
        await h.call("get_account")
    outputs += [str(exc.value), repr(exc.value), exc.value.to_dict()]
    outputs.append(
        await h.call(
            "set_status", entity="campaign", status="paused", ids=["cmpn_1"], dry_run=False
        )
    )

    assert account.called and pause.call_count == 1
    assert key not in _blob(outputs, caplog, h)


async def test_dry_run_preview_does_not_leak(h, acc_a, mock_api, caplog):
    caplog.set_level(logging.DEBUG)
    get = mock_api.get("/campaigns/cmpn_1").respond(
        json={"id": "cmpn_1", "status": "active", "note": acc_a.key}
    )
    out = await h.call("set_status", entity="campaign", status="paused", ids=["cmpn_1"])
    assert out["dry_run"] is True and out["changes"][0]["diff"]
    assert get.called
    assert acc_a.key not in _blob([out], caplog, h)


async def test_other_accounts_key_in_response_is_masked(make_server, acc_a, mock_api, caplog):
    acc_b = AccountConfig("other", "OPENAI_ADS_API_KEY__OTHER", KEY_B)
    h = make_server(accounts=(acc_a, acc_b))
    caplog.set_level(logging.DEBUG)
    route = mock_api.get("/ad_account").respond(
        json={"id": "adacct_1", "name": f"leaked {KEY_B}", "status": "active"}
    )
    mock_api.get("/ad_account/spend_limit_windows").respond(json={"note": KEY_B})
    out = [await h.call("get_account", account="main"), await h.call("list_accounts")]
    assert route.called
    blob = _blob(out, caplog, h)
    assert KEY_B not in blob and acc_a.key not in blob


async def test_transport_error_does_not_leak(h, acc_a, mock_api, caplog):
    caplog.set_level(logging.DEBUG)
    route = mock_api.get("/ad_account").mock(
        side_effect=httpx.ReadTimeout(f"timed out for {acc_a.key}")
    )
    with pytest.raises(AdsAPIError) as exc:
        await h.call("get_account")
    assert route.called
    outputs = [str(exc.value), repr(exc.value), exc.value.to_dict()]
    assert acc_a.key not in _blob(outputs, caplog, h)


def test_redacting_filter_masks_log_records(h, acc_a):
    key = acc_a.key
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter(h.rt.redactor))
    logger = logging.getLogger("test_leaks.direct")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info(f"Authorization: Bearer {key}")
        logger.info(f"x {key}")
        try:
            raise RuntimeError(f"boom {key}")
        except RuntimeError:
            logger.exception("failed")
    finally:
        logger.removeHandler(handler)
    text = stream.getvalue()
    assert "failed" in text and "RuntimeError" in text
    assert key not in text
