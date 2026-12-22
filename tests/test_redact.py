import logging

from mcp_openai_ads.redact import MASK, RedactingFilter, Redactor, mask_tail


def test_text_masks_known_secrets_and_bearer():
    r = Redactor(["supersecretkey123"])
    out = r.text("key=supersecretkey123 Authorization: Bearer abc.def-ghi")
    assert "supersecretkey123" not in out
    assert "abc.def-ghi" not in out
    assert out.count(MASK) == 2


def test_short_values_are_not_treated_as_secrets():
    assert Redactor(["abc"]).text("abc") == "abc"


def test_obj_masks_secret_fields_recursively():
    out = Redactor().obj(
        {"name": "x", "api_key": "plain", "nested": [{"password": "p"}], "secret": None}
    )
    assert out == {"name": "x", "api_key": MASK, "nested": [{"password": MASK}], "secret": None}


def test_add_secret_later():
    r = Redactor()
    r.add("late-secret-value")
    assert r.text("late-secret-value") == MASK


def test_mask_tail():
    assert mask_tail("abcdefgh12345678") == "****5678"
    assert mask_tail("abc") == MASK


def test_logging_filter(caplog):
    flt = RedactingFilter(Redactor(["log-secret-12345"]))
    caplog.handler.addFilter(flt)
    try:
        logging.getLogger("t.redact").warning("value %s", "log-secret-12345")
    finally:
        caplog.handler.removeFilter(flt)
    assert "log-secret-12345" not in caplog.text
    assert MASK in caplog.text


def _flt_handler(secret):
    import io

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(RedactingFilter(Redactor([secret])))
    logger = logging.getLogger("t.redact.h")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_filter_masks_traceback():
    logger, stream = _flt_handler("tb-secret-value-99")
    try:
        raise ValueError("boom tb-secret-value-99")
    except ValueError:
        logger.exception("failed")
    assert "tb-secret-value-99" not in stream.getvalue()
    assert "ValueError" in stream.getvalue()


def test_filter_masks_stack_info_and_exc_text():
    flt = RedactingFilter(Redactor(["stack-secret-123"]))
    rec = logging.LogRecord("n", logging.ERROR, "p", 1, "m", None, None)
    rec.exc_text = "x stack-secret-123"
    rec.stack_info = "y stack-secret-123"
    assert flt.filter(rec) is True
    assert "stack-secret-123" not in rec.exc_text
    assert "stack-secret-123" not in rec.stack_info


def test_filter_never_raises_on_bad_args():
    logger, stream = _flt_handler("bad-args-secret-1")
    logger.warning("value %d bad-args-secret-1", "notanumber")
    assert "bad-args-secret-1" not in stream.getvalue()


def test_secret_as_dict_key():
    out = Redactor(["key-as-dict-key-1"]).obj({"key-as-dict-key-1": "v"})
    assert out == {MASK: "v"}


def test_tuple_bytes_set():
    r = Redactor(["container-secret-1"])
    assert r.obj(("container-secret-1",)) == [MASK]
    assert r.obj(b"x container-secret-1") == "x " + MASK
    assert r.obj({"container-secret-1"}) == [MASK]
    assert r.obj(frozenset({"container-secret-1"})) == [MASK]
    assert r.obj(5) == 5


def test_lowercase_bearer_and_encoded_token():
    out = Redactor().text("authorization: bearer abc%2Fdef:ghi done")
    assert "abc" not in out
    assert out.endswith("done")


def test_trailing_newline_secret():
    r = Redactor(["newline-secret-123\n"])
    assert r.text("newline-secret-123") == MASK


def test_overlapping_secrets_longest_first():
    r = Redactor(["abcdefgh", "abcdefgh1234"])
    assert r.text("abcdefgh1234") == MASK


def test_non_str_values_under_secret_names():
    out = Redactor().obj(
        {"x-api-key": 12345, "apiKey": {"a": 1}, "Refresh-Token": "t", "Authorization": "z"}
    )
    assert out == {
        "x-api-key": MASK,
        "apiKey": MASK,
        "Refresh-Token": MASK,
        "Authorization": MASK,
    }


def test_json_escaped_and_url_encoded_secret():
    r = Redactor(['sec"ret\\value/1+2'])
    import json
    from urllib.parse import quote

    assert r.text(json.dumps('sec"ret\\value/1+2')) == '"' + MASK + '"'
    assert r.text("q=" + quote('sec"ret\\value/1+2', safe="")) == "q=" + MASK


def test_mask_tail_threshold():
    assert mask_tail("a" * 15) == MASK
    assert mask_tail("a" * 12 + "7654") == "****7654"
    assert mask_tail("c" * 16) == "****cccc"
