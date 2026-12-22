import asyncio
import json

import httpx
import pytest

from mcp_openai_ads.errors import AdsAPIError, GuardError
from mcp_openai_ads.executor import Mutation, digest
from mcp_openai_ads.guards import Kind


def pause(oid="cmpn_1"):
    return Mutation(
        "POST",
        f"/campaigns/{oid}/pause",
        kinds=frozenset({Kind.WRITE}),
        read_path=f"/campaigns/{oid}",
        watch=("status",),
        expect={"status": "paused"},
    )


def activate(oid="cmpn_1"):
    return Mutation(
        "POST",
        f"/campaigns/{oid}/activate",
        kinds=frozenset({Kind.SPEND}),
        read_path=f"/campaigns/{oid}",
        watch=("status",),
        expect={"status": "active"},
    )


def campaign(status, oid="cmpn_1"):
    return httpx.Response(200, json={"id": oid, "status": status})


async def test_dry_run_sends_nothing_and_shows_diff(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    write = mock_api.post("/campaigns/cmpn_1/pause")
    out = await rt.executor.run(acc_a, [pause()], dry_run=True, plan_id=None, tool="t")
    assert out["dry_run"] is True and out["plan_id"] is None
    assert out["changes"][0]["diff"] == {"status": {"from": "active", "to": "paused"}}
    assert not write.called


async def test_write_applies_without_plan_and_verifies(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("active"), campaign("paused")])
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={"id": "cmpn_1", "status": "paused"})
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    item = out["results"][0]
    assert item["applied"] is True and item["verified"] is True
    assert item["after"]["status"] == "paused"


async def test_spend_requires_plan(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("paused"))
    with pytest.raises(GuardError, match="plan_id"):
        await rt.executor.run(acc_a, [activate()], dry_run=False, plan_id=None, tool="t")


async def test_spend_with_plan_applies(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[campaign("paused"), campaign("paused"), campaign("active")]
    )
    write = mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    plan = await rt.executor.run(acc_a, [activate()], dry_run=True, plan_id=None, tool="t")
    assert plan["plan_id"].startswith("plan_")
    out = await rt.executor.run(
        acc_a, [activate()], dry_run=False, plan_id=plan["plan_id"], tool="t"
    )
    assert write.call_count == 1
    assert out["results"][0]["verified"] is True


async def test_state_change_between_dry_run_and_apply_is_refused(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("paused"), campaign("archived")])
    write = mock_api.post("/campaigns/cmpn_1/activate")
    plan = await rt.executor.run(acc_a, [activate()], dry_run=True, plan_id=None, tool="t")
    with pytest.raises(GuardError, match="changed since the dry-run"):
        await rt.executor.run(
            acc_a, [activate()], dry_run=False, plan_id=plan["plan_id"], tool="t"
        )
    assert not write.called


async def test_plan_bound_to_arguments(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("paused"))
    mock_api.get("/campaigns/cmpn_2").mock(return_value=campaign("paused", "cmpn_2"))
    plan = await rt.executor.run(acc_a, [activate("cmpn_1")], dry_run=True, plan_id=None, tool="t")
    with pytest.raises(GuardError, match="arguments differ"):
        await rt.executor.run(
            acc_a, [activate("cmpn_2")], dry_run=False, plan_id=plan["plan_id"], tool="t"
        )


async def test_kinds_checked_before_any_request(make_runtime, acc_a, mock_api):
    runtime = make_runtime(enable_spend=False)
    with pytest.raises(GuardError, match="OPENAI_ADS_ENABLE_SPEND=true"):
        await runtime.executor.run(acc_a, [activate()], dry_run=True, plan_id=None, tool="t")
    assert not mock_api.calls


async def test_uncertain_failure_reads_back(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("active"), campaign("paused")])
    mock_api.post("/campaigns/cmpn_1/pause").mock(side_effect=httpx.ReadTimeout("slow"))
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    item = out["results"][0]
    assert item["applied"] == "unknown" and item["verified"] is True
    entry = json.loads(rt.audit.path.read_text().splitlines()[-1])
    assert entry["outcome"] == "uncertain"


async def test_hard_failure_on_first_item_raises(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(400, json={"error": {"message": "nope"}})
    with pytest.raises(AdsAPIError, match="nope"):
        await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")


async def test_failure_mid_batch_reports_progress(rt, acc_a, mock_api):
    for oid in ("cmpn_1", "cmpn_2", "cmpn_3"):
        mock_api.get(f"/campaigns/{oid}").mock(return_value=campaign("active", oid))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    mock_api.post("/campaigns/cmpn_2/pause").respond(400, json={"error": {"message": "nope"}})
    batch = [pause("cmpn_1"), pause("cmpn_2"), pause("cmpn_3")]
    out = await rt.executor.run(acc_a, batch, dry_run=False, plan_id=None, tool="t")
    assert out["stopped"] is True
    assert [r["applied"] for r in out["results"]] == [True, False]
    assert out["not_attempted"][0]["path"] == "/campaigns/cmpn_3/pause"


async def test_create_gets_stable_idempotency_key(rt, acc_a, mock_api):
    route = mock_api.post("/campaigns").respond(json={"id": "cmpn_9", "status": "paused"})
    m = Mutation(
        "POST",
        "/campaigns",
        body={"name": "x", "status": "paused"},
        create=True,
        expect={"status": "paused"},
    )
    await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    keys = [c.request.headers["Idempotency-Key"] for c in route.calls]
    assert keys[0] == keys[1] and keys[0].startswith("mcp-")


async def test_applied_mutation_is_audited(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="set_status")
    entry = json.loads(rt.audit.path.read_text().splitlines()[-1])
    assert entry["tool"] == "set_status" and entry["outcome"] == "applied"
    assert entry["before"]["status"] == "active" and entry["account"] == "main"


async def test_batch_limit(rt, acc_a):
    with pytest.raises(GuardError, match="at most 50"):
        await rt.executor.run(
            acc_a, [pause(f"cmpn_{i}") for i in range(51)], dry_run=True, plan_id=None, tool="t"
        )


def test_digest_is_key_order_independent():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})


def destroy(oid="cmpn_1"):
    return Mutation(
        "DELETE",
        f"/campaigns/{oid}",
        kinds=frozenset({Kind.DESTRUCTIVE}),
        read_path=f"/campaigns/{oid}",
        watch=("status",),
    )


async def test_plan_from_another_account_rejected(make_runtime, acc_a, mock_api):
    from mcp_openai_ads.config import AccountConfig

    other = AccountConfig("second", "OPENAI_ADS_API_KEY__SECOND", "test-key-bbbbbbbbbbbb")
    runtime = make_runtime(accounts=(acc_a, other))
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("paused"))
    plan = await runtime.executor.run(acc_a, [activate()], dry_run=True, plan_id=None, tool="t")
    with pytest.raises(GuardError, match="arguments differ"):
        await runtime.executor.run(
            other, [activate()], dry_run=False, plan_id=plan["plan_id"], tool="t"
        )


async def test_destructive_without_plan_rejected_before_reads(rt, acc_a, mock_api):
    with pytest.raises(GuardError, match="plan_id"):
        await rt.executor.run(acc_a, [destroy()], dry_run=False, plan_id=None, tool="t")
    assert not mock_api.calls


async def test_require_plan_true_on_write_needs_plan(rt, acc_a, mock_api):
    m = Mutation("POST", "/campaigns/cmpn_1/pause", read_path="/campaigns/cmpn_1",
                 watch=("status",), require_plan=True)
    with pytest.raises(GuardError, match="plan_id"):
        await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")


async def test_require_plan_false_cannot_drop_spend_plan(rt, acc_a, mock_api):
    m = Mutation("POST", "/campaigns/cmpn_1/activate", kinds=frozenset({Kind.SPEND}),
                 read_path="/campaigns/cmpn_1", watch=("status",), require_plan=False)
    with pytest.raises(GuardError, match="plan_id"):
        await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")


async def test_plan_reuse_rejected(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("paused"))
    mock_api.post("/campaigns/cmpn_1/activate").respond(json={})
    plan = await rt.executor.run(acc_a, [activate()], dry_run=True, plan_id=None, tool="t")
    await rt.executor.run(acc_a, [activate()], dry_run=False, plan_id=plan["plan_id"], tool="t")
    with pytest.raises(GuardError, match="already used"):
        await rt.executor.run(
            acc_a, [activate()], dry_run=False, plan_id=plan["plan_id"], tool="t"
        )


async def test_mixed_write_spend_batch_needs_plan(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.get("/campaigns/cmpn_2").mock(return_value=campaign("paused", "cmpn_2"))
    with pytest.raises(GuardError, match="plan_id"):
        await rt.executor.run(
            acc_a, [pause("cmpn_1"), activate("cmpn_2")], dry_run=False, plan_id=None, tool="t"
        )


async def test_uncertain_create_without_read_path(rt, acc_a, mock_api):
    mock_api.post("/campaigns").mock(side_effect=httpx.ReadTimeout("slow"))
    m = Mutation("POST", "/campaigns", body={"name": "x"}, create=True)
    out = await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    item = out["results"][0]
    assert item["applied"] == "unknown" and item["verified"] is None
    assert "check whether it was created" in item["next"]


async def test_read_back_failure_gives_verified_none(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[campaign("active"), httpx.Response(404, json={"error": {"message": "x"}})]
    )
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    assert out["results"][0]["applied"] is True and out["results"][0]["verified"] is None


async def test_audit_failure_after_send_does_not_raise(rt, acc_a, mock_api, monkeypatch):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("active"), campaign("paused")])
    post = mock_api.post("/campaigns/cmpn_1/pause").respond(json={})

    def boom(entry):
        raise OSError("disk full")

    monkeypatch.setattr(rt.audit, "record", boom)
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    assert post.called
    item = out["results"][0]
    assert item["applied"] is True and "disk full" in item["audit_error"]
    assert any("audit" in w for w in out["warnings"])


async def test_audit_unwritable_before_send_refuses(rt, acc_a, mock_api, monkeypatch):
    from mcp_openai_ads.errors import AdsError

    def boom():
        raise AdsError("audit log is not writable")

    monkeypatch.setattr(rt.audit, "check_writable", boom)
    with pytest.raises(AdsError, match="not writable"):
        await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    assert not mock_api.calls


async def test_audit_unwritable_for_real(make_runtime, acc_a, mock_api):
    runtime = make_runtime()
    runtime.audit.path.parent.mkdir(parents=True)
    runtime.audit.path.mkdir()  # a directory where the log file should be
    from mcp_openai_ads.errors import AdsError

    try:
        with pytest.raises(AdsError):
            await runtime.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
        assert not mock_api.calls
    finally:
        await runtime.aclose()


async def test_keys_differ_by_ordinal_and_are_stable(rt, acc_a, mock_api):
    route = mock_api.post("/campaigns").respond(json={"id": "c", "status": "paused"})
    m = Mutation("POST", "/campaigns", body={"name": "x"}, create=True)
    await rt.executor.run(acc_a, [m, m], dry_run=False, plan_id=None, tool="t")
    await rt.executor.run(acc_a, [m, m], dry_run=False, plan_id=None, tool="t")
    keys = [c.request.headers["Idempotency-Key"] for c in route.calls]
    assert keys[0] != keys[1] and keys[:2] == keys[2:]


async def test_key_independent_of_plan(rt, acc_a, mock_api):
    route = mock_api.post("/campaigns").respond(json={"id": "c", "status": "paused"})
    m = Mutation("POST", "/campaigns", body={"name": "x"}, create=True)
    await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    await rt.executor.run(acc_a, [m], dry_run=False, plan_id="plan_zzz", tool="t")
    keys = [c.request.headers["Idempotency-Key"] for c in route.calls]
    assert keys[0] == keys[1]


async def test_key_independent_of_batch_position(rt, acc_a, mock_api):
    route = mock_api.post("/campaigns").respond(json={"id": "c", "status": "paused"})
    a = Mutation("POST", "/campaigns", body={"name": "a"}, create=True)
    m = Mutation("POST", "/campaigns", body={"name": "m"}, create=True)
    await rt.executor.run(acc_a, [a, m], dry_run=False, plan_id=None, tool="t")
    await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    keys = [c.request.headers["Idempotency-Key"] for c in route.calls]
    assert keys[1] == keys[2] and keys[0] != keys[1]


async def test_same_path_different_bodies_allowed_exact_duplicate_rejected(rt, acc_a, mock_api):
    mock_api.get("/audiences/aud_1").mock(return_value=httpx.Response(200, json={"id": "aud_1"}))

    def chunk(ids):
        return Mutation("POST", "/audiences/aud_1/add", body={"ids": ids},
                        read_path="/audiences/aud_1")

    out = await rt.executor.run(
        acc_a, [chunk(["a"]), chunk(["b"])], dry_run=True, plan_id=None, tool="t"
    )
    assert len(out["changes"]) == 2
    with pytest.raises(GuardError, match="duplicate"):
        await rt.executor.run(
            acc_a, [chunk(["a"]), chunk(["a"])], dry_run=True, plan_id=None, tool="t"
        )


async def test_audit_warning_is_truthful_for_unknown_outcome(rt, acc_a, mock_api, monkeypatch):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("active"), campaign("paused")])
    mock_api.post("/campaigns/cmpn_1/pause").mock(side_effect=httpx.ReadTimeout("slow"))

    def boom(entry):
        raise OSError("disk full")

    monkeypatch.setattr(rt.audit, "record", boom)
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    assert out["results"][0]["applied"] == "unknown"
    assert any("outcome: unknown" in w for w in out["warnings"])
    assert not any("was applied" in w for w in out["warnings"])


async def test_unmocked_request_fails_without_network(rt, acc_a):
    # no mock_api fixture: any real connection attempt must be blocked, not sent
    from mcp_openai_ads.errors import AdsError

    with pytest.raises(AdsError):
        await rt.client.get(acc_a, "/campaigns/cmpn_1")


async def test_extra_plan_id_on_write_is_ignored(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id="plan_x", tool="t")
    assert "plan_id not needed, ignored" in out["warnings"]
    entry = json.loads(rt.audit.path.read_text().splitlines()[-1])
    assert entry["plan_id"] is None


async def test_unexpected_exception_at_index_1_stops_batch(rt, acc_a, mock_api, monkeypatch):
    for oid in ("cmpn_1", "cmpn_2"):
        mock_api.get(f"/campaigns/{oid}").mock(return_value=campaign("active", oid))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    real = rt.client.request

    async def flaky(acc, method, path, **kw):
        if path.endswith("cmpn_2/pause"):
            raise RuntimeError("boom")
        return await real(acc, method, path, **kw)

    monkeypatch.setattr(rt.client, "request", flaky)
    out = await rt.executor.run(
        acc_a, [pause("cmpn_1"), pause("cmpn_2")], dry_run=False, plan_id=None, tool="t"
    )
    assert out["stopped"] is True and out["results"][1]["applied"] is False


async def test_duplicate_non_create_rejected(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    with pytest.raises(GuardError, match="duplicate"):
        await rt.executor.run(acc_a, [pause(), pause()], dry_run=True, plan_id=None, tool="t")


def _audit_lines(rt):
    return [json.loads(x) for x in rt.audit.path.read_text().splitlines()]


async def test_cancellation_during_send_is_audited_uncertain(rt, acc_a, mock_api, monkeypatch):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))

    real = rt.client.request

    async def cancelled(acc, method, path, **kw):
        if method == "POST":
            raise asyncio.CancelledError
        return await real(acc, method, path, **kw)

    monkeypatch.setattr(rt.client, "request", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    last = _audit_lines(rt)[-1]
    assert last["outcome"] == "uncertain" and last["error"] == "CancelledError"


async def test_cancellation_during_read_back_is_audited_applied(rt, acc_a, mock_api, monkeypatch):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    real_get = rt.client.get
    calls = []

    async def get(acc, path, params=None):
        calls.append(path)
        if len(calls) == 2:
            raise asyncio.CancelledError
        return await real_get(acc, path, params)

    monkeypatch.setattr(rt.client, "get", get)
    with pytest.raises(asyncio.CancelledError):
        await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    last = _audit_lines(rt)[-1]
    assert last["outcome"] == "applied" and last["verified"] is None


@pytest.mark.parametrize("index", [0, 1])
async def test_decoding_error_on_read_back_keeps_applied(rt, acc_a, mock_api, index):
    ids = ["cmpn_1", "cmpn_2"]
    for oid in ids:
        seq = [campaign("active", oid)]
        bad = ids.index(oid) == index
        seq.append(httpx.DecodingError("bad") if bad else campaign("paused", oid))
        mock_api.get(f"/campaigns/{oid}").mock(side_effect=seq)
        mock_api.post(f"/campaigns/{oid}/pause").respond(json={})
    out = await rt.executor.run(
        acc_a, [pause("cmpn_1"), pause("cmpn_2")], dry_run=False, plan_id=None, tool="t"
    )
    assert "stopped" not in out
    assert out["results"][index]["applied"] is True and out["results"][index]["verified"] is None
    assert [e["outcome"] for e in _audit_lines(rt)] == ["applied", "applied"]


async def test_verify_swallows_unexpected_exception(rt, acc_a, mock_api, monkeypatch):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("active"))
    mock_api.post("/campaigns/cmpn_1/pause").respond(json={})
    real_get = rt.client.get
    n = []

    async def get(acc, path, params=None):
        n.append(1)
        if len(n) == 2:
            raise RuntimeError("weird")
        return await real_get(acc, path, params)

    monkeypatch.setattr(rt.client, "get", get)
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    assert out["results"][0]["applied"] is True and out["results"][0]["verified"] is None


async def test_post_500_is_unknown_with_read_back(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(side_effect=[campaign("active"), campaign("paused")])
    mock_api.post("/campaigns/cmpn_1/pause").respond(500, json={"error": {"message": "boom"}})
    out = await rt.executor.run(acc_a, [pause()], dry_run=False, plan_id=None, tool="t")
    item = out["results"][0]
    assert item["applied"] == "unknown" and item["verified"] is True


async def test_uncertain_spend_stops_batch(rt, acc_a, mock_api):
    for oid in ("cmpn_1", "cmpn_2"):
        mock_api.get(f"/campaigns/{oid}").mock(return_value=campaign("paused", oid))
    mock_api.post("/campaigns/cmpn_1/activate").mock(side_effect=httpx.ReadTimeout("slow"))
    later = mock_api.post("/campaigns/cmpn_2/activate").respond(json={})
    batch = [activate("cmpn_1"), activate("cmpn_2")]
    plan = await rt.executor.run(acc_a, batch, dry_run=True, plan_id=None, tool="t")
    out = await rt.executor.run(acc_a, batch, dry_run=False, plan_id=plan["plan_id"], tool="t")
    assert out["stopped"] is True and out["results"][0]["applied"] == "unknown"
    assert out["not_attempted"][0]["path"] == "/campaigns/cmpn_2/activate"
    assert "stopped after an uncertain outcome; check state before retrying" in out["warnings"]
    assert not later.called


async def test_uncertain_write_continues_batch(rt, acc_a, mock_api):
    for oid in ("cmpn_1", "cmpn_2"):
        mock_api.get(f"/campaigns/{oid}").mock(return_value=campaign("active", oid))
    mock_api.post("/campaigns/cmpn_1/pause").mock(side_effect=httpx.ReadTimeout("slow"))
    mock_api.post("/campaigns/cmpn_2/pause").respond(json={})
    out = await rt.executor.run(
        acc_a, [pause("cmpn_1"), pause("cmpn_2")], dry_run=False, plan_id=None, tool="t"
    )
    assert "stopped" not in out and len(out["results"]) == 2


async def test_dry_run_warns_on_empty_diff(rt, acc_a, mock_api):
    mock_api.get("/campaigns/cmpn_1").mock(return_value=campaign("paused"))
    out = await rt.executor.run(acc_a, [pause()], dry_run=True, plan_id=None, tool="t")
    assert any("already in the target state" in w and "cmpn_1" in w for w in out["warnings"])


def create_campaign(**kw):
    return Mutation(
        "POST",
        "/campaigns",
        body={"name": "New", "status": "paused"},
        expect={"name": "New", "status": "paused"},
        create=True,
        read_after="/campaigns/{id}",
        **kw,
    )


async def test_create_is_verified_by_reading_the_new_object(rt, acc_a, mock_api):
    # The POST answer claims "paused"; only a fresh GET shows what was really saved.
    mock_api.post("/campaigns").respond(json={"id": "cmpn_7", "name": "New", "status": "paused"})
    mock_api.get("/campaigns/cmpn_7").respond(
        json={"id": "cmpn_7", "name": "New", "status": "active"}
    )
    out = await rt.executor.run(
        acc_a, [create_campaign()], dry_run=False, plan_id=None, tool="t"
    )
    item = out["results"][0]
    assert item["applied"] is True and item["verified"] is False
    assert item["after"]["id"] == "cmpn_7"


@pytest.mark.parametrize("answer", [{"status": "paused"}, {"id": "../x"}])
async def test_create_without_usable_id_is_unverified(rt, acc_a, mock_api, answer):
    mock_api.post("/campaigns").respond(json=answer)
    out = await rt.executor.run(
        acc_a, [create_campaign()], dry_run=False, plan_id=None, tool="t"
    )
    assert out["results"][0]["applied"] is True and out["results"][0]["verified"] is None


async def test_expect_matches_nested_subset_and_skips_loose(rt, acc_a, mock_api):
    before = {"id": "cmpn_1", "budget": {"daily_spend_limit_micros": 1}, "targeting": None}
    after = {
        "id": "cmpn_1",
        "budget": {"daily_spend_limit_micros": 2, "lifetime_spend_limit_micros": None},
        "targeting": {"rewritten": "by the API"},
    }
    mock_api.get("/campaigns/cmpn_1").mock(
        side_effect=[httpx.Response(200, json=before), httpx.Response(200, json=after)]
    )
    mock_api.post("/campaigns/cmpn_1").respond(json={})
    m = Mutation(
        "POST",
        "/campaigns/cmpn_1",
        body={"x": 1},
        read_path="/campaigns/cmpn_1",
        watch=("budget",),
        expect={"budget": {"daily_spend_limit_micros": 2}, "targeting": {"countries": ["UZ"]}},
        loose=("targeting",),
    )
    out = await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    item = out["results"][0]
    assert item["verified"] is True and item["not_verified"] == ["targeting"]
    assert set(item["diff"]) == {"budget", "targeting"}


def test_planned_mutation_must_watch_state():
    with pytest.raises(ValueError, match="watch"):
        Mutation("POST", "/x", kinds=frozenset({Kind.SPEND}), read_path="/x")


async def test_undeclared_kind_is_refused(rt, acc_a, mock_api):
    with pytest.raises(GuardError, match="does not declare"):
        await rt.executor.run(
            acc_a, [activate()], dry_run=True, plan_id=None, tool="t", declared=(Kind.WRITE,)
        )
    assert not mock_api.calls


async def test_file_upload_is_multipart_and_audited_by_hash(rt, acc_a, mock_api):
    route = mock_api.post("/upload").respond(json={"file_id": "file_1"})
    m = Mutation(
        "POST", "/upload", body={"purpose": "account_favicon"},
        file=("a.png", b"\x89PNG-secret-bytes", "image/png"), show=("file_id",),
    )
    out = await rt.executor.run(acc_a, [m], dry_run=False, plan_id=None, tool="t")
    sent = route.calls.last.request
    assert sent.headers["content-type"].startswith("multipart/form-data")
    assert b"account_favicon" in sent.content and b"PNG-secret-bytes" in sent.content
    assert out["results"][0]["after"] == {"file_id": "file_1"}
    assert out["results"][0]["request"]["file"]["bytes"] == 17
    log = rt.audit.path.read_text()
    assert "sha256" in log and "secret-bytes" not in log
