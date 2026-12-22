import httpx

from mcp_openai_ads.errors import FEATURE_HINT, AdsAPIError, from_response


def _resp(status, body=None, text=None, headers=None):
    if body is not None:
        return httpx.Response(status, json=body, headers=headers)
    return httpx.Response(status, text=text or "", headers=headers)


def _err(resp, path="/campaigns"):
    return from_response(
        resp,
        method="POST",
        path=path,
        key_env="OPENAI_ADS_API_KEY__MAIN",
        retry_after=None,
        redactor=lambda s: s.replace("SECRET", "****"),
    )


def test_openai_style_error_body():
    e = _err(_resp(400, {"error": {"message": "bad name", "code": "invalid_value"}}))
    assert (e.status, e.message, e.code) == (400, "bad name", "invalid_value")


def test_fastapi_detail_list():
    detail = [{"loc": ["body", "budget", "daily_spend_limit_micros"], "msg": "must be positive"}]
    e = _err(_resp(422, {"detail": detail}))
    assert e.message == "budget.daily_spend_limit_micros: must be positive"
    assert e.code == "validation_error"


def test_plain_text_body_and_request_id():
    e = _err(_resp(500, text="upstream exploded", headers={"x-request-id": "req_1"}))
    assert e.message == "upstream exploded"
    assert e.request_id == "req_1"
    assert "temporary failure" in e.hint


def test_401_hint_names_env_var():
    e = _err(_resp(401, {"error": {"message": "invalid key"}}))
    assert "OPENAI_ADS_API_KEY__MAIN" in e.hint


def test_feature_hints():
    bidding = _resp(403, {"error": {"message": "Conversion bidding is not enabled"}})
    assert _err(bidding).hint == FEATURE_HINT
    brand = _resp(403, {"error": {"message": "forbidden"}})
    assert _err(brand, path="/ad_account/brand").hint == FEATURE_HINT
    pixels = _resp(404, {"error": {"message": "Not found"}})
    assert _err(pixels, path="/conversions/pixels").hint == FEATURE_HINT
    source = _resp(400, {"error": {"message": "Client data source not found"}})
    assert "does not exist" in _err(source).hint


def test_message_is_redacted_and_str_is_json():
    e = _err(_resp(400, {"error": {"message": "key SECRET leaked"}}))
    assert "SECRET" not in str(e)
    assert '"status": 400' in str(e)


def test_uncertain_flag_reflected_in_str():
    e = AdsAPIError(503, "unavailable", method="POST", path="/ads/ad_1")
    e.uncertain = True
    assert '"uncertain": true' in str(e)
    assert e.to_dict()["request"] == "POST /ads/ad_1"


def test_from_response_never_raises_on_odd_bodies():
    bodies = [
        {"detail": [{"loc": None, "msg": "m"}]},
        {"detail": [{"loc": "query", "msg": "m"}]},
        {"detail": [{"loc": 3, "msg": "m"}]},
        {"detail": "just text"},
        {"detail": {"a": 1}},
        {"detail": []},
        [1, 2, 3],
        {"error": {"message": None}},
    ]
    for body in bodies:
        e = _err(_resp(422, body))
        assert isinstance(e.message, str) and e.message
    assert _err(_resp(502, text="<html>bad gateway</html>")).message == "<html>bad gateway</html>"


def test_loc_normalisation_and_empty_detail():
    e = _err(_resp(422, {"detail": [{"loc": "query", "msg": "m"}]}))
    assert e.message == "query: m"
    e = _err(_resp(422, {"detail": [{"loc": None, "msg": "m"}]}))
    assert e.message == "m"
    e = _err(_resp(422, {"detail": []}))
    assert e.message == "validation failed (no details)"


def test_raw_text_secret_is_masked():
    e = _err(_resp(500, text="boom SECRET boom"))
    assert "SECRET" not in e.message


def test_redact_before_cap():
    long_msg = "a" * 497 + "SECRET" + "b" * 2000
    e = _err(_resp(500, text=long_msg))
    assert "SECRET" not in e.message and "SEC" not in e.message.replace("****", "")
    assert len(e.message) <= 1000
    e = _err(_resp(400, {"error": {"message": "x" * 5000}}))
    assert len(e.message) == 1000


def test_code_and_request_id_redacted():
    e = _err(_resp(400, {"error": {"message": "m", "code": "SECRET"}},
                   headers={"x-request-id": "SECRET"}))
    assert e.code == "****" and e.request_id == "****"


def test_feature_hint_only_on_collection_path():
    r = _resp(404, {"error": {"message": "Not found"}})
    assert _err(r, path="/conversions/pixels/").hint == FEATURE_HINT
    assert _err(r, path="/conversions/api_keys").hint == FEATURE_HINT
    item = _err(r, path="/conversions/pixels/bad_id").hint
    assert item != FEATURE_HINT and "not found" in item


def test_uncertain_via_constructor_and_no_none_path():
    e = AdsAPIError(503, "x", method="POST", path="/a", uncertain=True)
    assert '"uncertain": true' in str(e)
    assert "None" not in str(AdsAPIError(500, "x", method="POST"))
    assert "request" not in AdsAPIError(500, "x").to_dict()
