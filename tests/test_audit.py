import json
import os
import stat
from pathlib import Path

from mcp_openai_ads.audit import AuditLog, write_secret
from mcp_openai_ads.redact import MASK, Redactor


def test_record_appends_redacted_jsonl_with_owner_only_perms(tmp_path):
    log = AuditLog(tmp_path / "state", Redactor(["api-key-1234567890"]))
    log.record({"tool": "set_status", "body": {"note": "api-key-1234567890"}})
    log.record({"tool": "set_status", "body": None})
    lines = log.path.read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["tool"] == "set_status"
    assert first["body"]["note"] == MASK
    assert "ts" in first
    assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "state").st_mode) == 0o700


def test_write_secret(tmp_path):
    fake = "c" * 14 + "7654"
    out = write_secret(tmp_path, "conversions_api_key", "key_1", {"api_key": fake})
    path = out["secret_file"]
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == {"api_key": fake}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert out["masked"] == {"api_key": "****7654"}
    assert fake not in json.dumps(out)


# --- hardening ---------------------------------------------------------------

import datetime  # noqa: E402
import decimal  # noqa: E402

import pytest  # noqa: E402

from mcp_openai_ads.errors import AdsError, GuardError  # noqa: E402


def _log(tmp_path, secrets=()):
    return AuditLog(tmp_path / "state", Redactor(list(secrets)))


def test_second_secret_same_kind_id_same_second_keeps_both(tmp_path):
    a = write_secret(tmp_path, "k", "id1", {"api_key": "a" * 20})
    b = write_secret(tmp_path, "k", "id1", {"api_key": "b" * 20})
    assert a["secret_file"] != b["secret_file"]
    assert json.load(open(a["secret_file"]))["api_key"] == "a" * 20
    assert json.load(open(b["secret_file"]))["api_key"] == "b" * 20


@pytest.mark.parametrize("kind", ["../x", "a/b", "", "k" * 41, "ключ", "A", "a.b"])
def test_bad_kind_rejected(tmp_path, kind):
    with pytest.raises(GuardError):
        write_secret(tmp_path, kind, "id", {"api_key": "x" * 20})
    assert not (tmp_path / "secrets").exists() or not list((tmp_path / "secrets").iterdir())


@pytest.mark.parametrize("object_id", ["../x", "a/b", "", "i" * 500, "идентификатор", "é́"])
def test_object_id_is_sanitised(tmp_path, object_id):
    out = write_secret(tmp_path, "k", object_id, {"api_key": "x" * 20})
    path = Path(out["secret_file"])
    assert path.parent == tmp_path / "secrets"
    assert path.name.isascii()
    assert len(path.name) < 150


def test_secret_value_masked_in_later_audit_lines(tmp_path):
    redactor = Redactor()
    secret = "zZ9-unique-secret-value"
    write_secret(tmp_path, "k", "id", {"api_key": secret, "n": 5}, redactor=redactor)
    log = AuditLog(tmp_path, redactor)
    log.record({"tool": "t", "note": f"leak {secret}"})
    text = log.path.read_text()
    assert secret not in text
    assert MASK in text


def test_write_secret_failure_unlinks_and_says_not_saved(tmp_path, monkeypatch):
    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", boom)
    secret = "s3cret-value-abcdef"
    with pytest.raises(AdsError) as exc:
        write_secret(tmp_path, "k", "id", {"api_key": secret})
    assert "NOT saved" in str(exc.value)
    assert secret not in str(exc.value)
    assert list((tmp_path / "secrets").iterdir()) == []


def test_non_str_secret_persisted_but_not_masked(tmp_path):
    out = write_secret(tmp_path, "k", "id", {"api_key": "x" * 20, "n": 5})
    assert json.load(open(out["secret_file"]))["n"] == 5
    assert "n" not in out["masked"]


def test_loose_dirs_and_log_are_tightened(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    os.chmod(state, 0o755)
    (state / "audit.jsonl").write_text("")
    os.chmod(state / "audit.jsonl", 0o644)
    log = AuditLog(state, Redactor())
    log.record({"a": 1})
    assert stat.S_IMODE(os.stat(state).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
    sec = state / "secrets"
    sec.mkdir()
    os.chmod(sec, 0o755)
    write_secret(state, "k", "id", {"api_key": "x" * 20})
    assert stat.S_IMODE(os.stat(sec).st_mode) == 0o700


def test_symlinked_dir_or_log_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(GuardError):
        AuditLog(link, Redactor()).record({"a": 1})
    with pytest.raises(GuardError):
        write_secret(link, "k", "id", {"api_key": "x" * 20})
    state = tmp_path / "state"
    state.mkdir()
    (state / "audit.jsonl").symlink_to(real / "target")
    with pytest.raises((GuardError, AdsError)):
        AuditLog(state, Redactor()).record({"a": 1})
    assert not (real / "target").exists()


def test_large_entry_is_one_line(tmp_path):
    log = _log(tmp_path)
    log.record({"blob": "x" * 50_000})
    log.record({"b": 1})
    lines = log.path.read_text().splitlines()
    assert len(lines) == 2
    assert len(json.loads(lines[0])["blob"]) == 50_000


def test_unusual_values_produce_valid_json(tmp_path):
    log = _log(tmp_path)
    log.record(
        {
            "d": decimal.Decimal("1.5"),
            "t": datetime.datetime(2026, 1, 1),
            "b": b"bytes",
            "s": {1, 2},
        }
    )
    json.loads(log.path.read_text().splitlines()[0])


def test_serialisation_failure_writes_fallback_line(tmp_path):
    secret = "circular-secret-value"
    log = _log(tmp_path, [secret])
    entry: dict = {"tool": "t", "note": secret}
    entry["self"] = entry
    log.record(entry)
    log.record({(1, 2): "tuple key"})
    lines = log.path.read_text().splitlines()
    assert len(lines) == 2
    for line in lines:
        data = json.loads(line)
        assert "audit_error" in data and "repr" in data and "ts" in data
        assert len(data["repr"]) <= 600
    assert secret not in log.path.read_text()


def test_ts_cannot_be_overridden_and_is_utc_millis(tmp_path):
    log = _log(tmp_path)
    log.record({"ts": "1999-01-01", "x": 1})
    ts = json.loads(log.path.read_text())["ts"]
    assert ts != "1999-01-01"
    parsed = datetime.datetime.fromisoformat(ts)
    assert parsed.utcoffset() == datetime.timedelta(0)
    assert len(ts.split(".")[1].split("+")[0]) == 3


def test_unwritable_dir_raises_clear_error_no_partial_line(tmp_path):
    state = tmp_path / "state"
    log = AuditLog(state, Redactor())
    log.record({"a": 1})
    before = log.path.read_text()
    os.chmod(state, 0o500)
    try:
        if os.access(state, os.W_OK):
            pytest.skip("running with privileges that ignore dir modes")
        os.chmod(log.path, 0o400)
        with pytest.raises(AdsError, match="audit"):
            log.record({"b": 2})
    finally:
        os.chmod(state, 0o700)
    assert log.path.read_text() == before
