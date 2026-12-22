import pytest
from mcp.server.fastmcp import FastMCP

from mcp_openai_ads.errors import AdsError
from mcp_openai_ads.guards import Kind
from mcp_openai_ads.redact import Redactor
from mcp_openai_ads.registry import Registrar, ToolSpec


def test_registrar_filters_by_group_and_kind(make_config):
    cfg = make_config(enable_writes=False, tool_groups=frozenset({"core"}))
    reg = Registrar(FastMCP("t"), cfg, Redactor())

    @reg.tool(ToolSpec("r", "core", (Kind.READ,)))
    async def r() -> dict:
        return {}

    @reg.tool(ToolSpec("w", "core", (Kind.WRITE, Kind.SPEND)))
    async def w() -> dict:
        return {}

    @reg.tool(ToolSpec("f", "feeds", (Kind.READ,)))
    async def f() -> dict:
        return {}

    assert set(reg.registered) == {"r"}
    assert set(reg.declared) == {"r", "w", "f"}
    assert reg.declared["w"].min_kind is Kind.WRITE


async def test_registered_tools_redact_output_and_keep_signature(make_config):
    mcp = FastMCP("t")
    reg = Registrar(mcp, make_config(), Redactor(["secret-value-123"]))

    @reg.tool(ToolSpec("echo", "core", (Kind.READ,)))
    async def echo(text: str, count: int = 1) -> dict:
        """Echo."""
        return {"text": text * count}

    tool = mcp._tool_manager.get_tool("echo")
    assert set(tool.parameters["properties"]) == {"text", "count"}
    assert tool.annotations.readOnlyHint is True
    assert await tool.fn(text="secret-value-123") == {"text": "****"}


async def test_unexpected_exceptions_are_redacted(make_config):
    mcp = FastMCP("t")
    reg = Registrar(mcp, make_config(), Redactor(["secret-value-123"]))

    @reg.tool(ToolSpec("boom", "core", (Kind.READ,)))
    async def boom() -> dict:
        raise RuntimeError("boom secret-value-123")

    with pytest.raises(AdsError) as exc:
        await mcp._tool_manager.get_tool("boom").fn()
    assert "secret-value-123" not in str(exc.value)


def test_duplicate_tool_names_fail(make_config):
    reg = Registrar(FastMCP("t"), make_config(), Redactor())

    @reg.tool(ToolSpec("x", "core", (Kind.READ,)))
    async def x1() -> dict:
        return {}

    with pytest.raises(ValueError, match="duplicate"):

        @reg.tool(ToolSpec("x", "core", (Kind.READ,)))
        async def x2() -> dict:
            return {}


def test_build_server_registers_account_tools(h):
    assert {"list_accounts", "get_account"} <= h.names


async def test_guarded_redacts_non_api_ads_errors(make_config):
    from mcp_openai_ads.errors import ConfigError, GuardError

    mcp = FastMCP("t")
    reg = Registrar(mcp, make_config(), Redactor(["secret-value-123"]))

    @reg.tool(ToolSpec("g", "core", (Kind.READ,)))
    async def g() -> dict:
        raise GuardError("bad secret-value-123")

    @reg.tool(ToolSpec("c", "core", (Kind.READ,)))
    async def c() -> dict:
        raise ConfigError("cfg secret-value-123")

    with pytest.raises(GuardError) as e1:
        await mcp._tool_manager.get_tool("g").fn()
    assert "secret-value-123" not in str(e1.value)
    with pytest.raises(ConfigError) as e2:
        await mcp._tool_manager.get_tool("c").fn()
    assert "secret-value-123" not in str(e2.value)


def test_sync_tool_functions_are_rejected(make_config):
    reg = Registrar(FastMCP("t"), make_config(), Redactor())
    with pytest.raises(TypeError, match="async"):

        @reg.tool(ToolSpec("s", "core", (Kind.READ,)))
        def s() -> dict:
            return {}


def test_write_tool_not_registered_when_read_only(make_config):
    reg = Registrar(FastMCP("t"), make_config(read_only=True), Redactor())

    @reg.tool(ToolSpec("w", "core", (Kind.WRITE,)))
    async def w() -> dict:
        return {}

    assert "w" in reg.declared and "w" not in reg.registered


async def test_real_fastmcp_path_error_is_redacted(h):
    key_like = "sk-" + "a" * 40
    with pytest.raises(Exception) as exc:
        await h.server.mcp.call_tool("get_account", {"account": f"nope {key_like}"})
    assert key_like not in str(exc.value)
    assert "unknown account" in str(exc.value)


async def test_real_fastmcp_path_success_structure(h, mock_api):
    mock_api.get("/ad_account").respond(json={"id": "adacct_5", "currency_code": "USD"})
    mock_api.get("/ad_account/spend_limit_windows").respond(json={"data": []})
    out = await h.server.mcp.call_tool("get_account", {})
    structured = out[1] if isinstance(out, tuple) else out
    assert structured["alias"] == "main"
    assert structured["account"]["id"] == "adacct_5"


def test_main_bad_env_exits_2_quietly(monkeypatch, capsys):
    from mcp_openai_ads.server import main

    for k in list(__import__("os").environ):
        if k.startswith("OPENAI_ADS_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("OPENAI_ADS_BOGUS_THING", "1")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "mcp-openai-ads" in out.err and "\n" not in out.err.strip()


def test_main_startup_oserror_exits_2(monkeypatch, capsys):
    from mcp_openai_ads import server

    for k in list(__import__("os").environ):
        if k.startswith("OPENAI_ADS_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("OPENAI_ADS_API_KEY", "k" * 20)

    def boom(*a, **k):
        raise OSError("cannot create state dir")

    monkeypatch.setattr(server, "Runtime", boom)
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == "" and "cannot create state dir" in out.err


async def test_lifespan_closes_client(h):
    closed = []

    async def fake_close():
        closed.append(1)

    h.rt.client.aclose = fake_close
    async with h.server.mcp._mcp_server.lifespan(h.server.mcp._mcp_server):
        pass
    assert closed == [1]


def test_main_configures_redacting_handlers_after_fastmcp_init(monkeypatch, capsys):
    import logging
    import os

    from mcp.server.fastmcp import FastMCP

    from mcp_openai_ads import server
    from mcp_openai_ads.redact import RedactingFilter

    for k in list(os.environ):
        if k.startswith("OPENAI_ADS_"):
            monkeypatch.delenv(k)
    key = "sk-" + "z" * 30
    monkeypatch.setenv("OPENAI_ADS_API_KEY", key)
    monkeypatch.setenv("OPENAI_ADS_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(FastMCP, "run", lambda self, *a, **k: None)

    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        server.main()
        assert root.handlers
        for handler in root.handlers:
            assert any(isinstance(f, RedactingFilter) for f in handler.filters), handler
        assert root.level == logging.DEBUG
        logging.getLogger("probe").error("leak %s", key)
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
    out = capsys.readouterr()
    assert out.out == ""
    assert key not in out.err and "leak" in out.err


async def test_guarded_handles_error_subclass_with_custom_init(make_config):
    from mcp_openai_ads.errors import GuardError

    class Odd(GuardError):
        def __init__(self, a, b):
            super().__init__(f"{a} {b} secret-value-123")

    mcp = FastMCP("t")
    reg = Registrar(mcp, make_config(), Redactor(["secret-value-123"]))

    @reg.tool(ToolSpec("o", "core", (Kind.READ,)))
    async def o() -> dict:
        raise Odd(1, 2)

    with pytest.raises(GuardError) as exc:
        await mcp._tool_manager.get_tool("o").fn()
    assert "secret-value-123" not in str(exc.value)


def test_main_unexpected_run_failure_exits_1_without_traceback(monkeypatch, capsys):
    import logging
    import os

    from mcp_openai_ads import server

    for k in list(os.environ):
        if k.startswith("OPENAI_ADS_"):
            monkeypatch.delenv(k)
    key = "sk-" + "q" * 30
    monkeypatch.setenv("OPENAI_ADS_API_KEY", key)

    def boom(self, *a, **k):
        raise RuntimeError(f"explode {key}")

    monkeypatch.setattr(FastMCP, "run", boom)
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    try:
        with pytest.raises(SystemExit) as exc:
            server.main()
    finally:
        root.handlers[:] = saved
        root.setLevel(level)
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert out.out == "" and key not in out.err and "Traceback" not in out.err
    assert "explode" in out.err
