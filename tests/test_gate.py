"""Tool registration gates, checked in a fresh process per environment."""

import json
import os
import subprocess
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CODE = (
    "import asyncio, json;"
    "from mcp_openai_ads.config import load_config;"
    "from mcp_openai_ads.server import build_server;"
    "s = build_server(load_config());"
    "print(json.dumps(sorted(t.name for t in asyncio.run(s.mcp.list_tools()))))"
)
READS = {
    "list_accounts",
    "get_account",
    "list_campaigns",
    "get_campaign",
    "list_ad_groups",
    "get_ad_group",
    "list_ads",
    "get_ad",
    "get_ad_review",
    "get_insights",
    "geo_lookup",
    "get_audit_logs",
    "api_get",
    "preview_ad",
}
WRITES = {
    "set_status",
    "create_campaign",
    "update_campaign",
    "create_ad_group",
    "update_ad_group",
    "create_ad",
    "update_ad",
    "upload_image",
    "update_brand",
}


@pytest.fixture
def clean_env(tmp_path):
    """Env built from scratch: never inherits the developer's OPENAI_ADS_* variables."""

    def _make(**extra: str) -> dict[str, str]:
        env = {k: os.environ[k] for k in ("PATH", "HOME", "SYSTEMROOT") if k in os.environ}
        env["OPENAI_ADS_API_KEY__MAIN"] = "k" * 20
        env["OPENAI_ADS_STATE_DIR"] = str(tmp_path / "state")
        env.update(extra)
        return env

    return _make


@pytest.fixture
def tools(clean_env):
    def _tools(**extra: str) -> set[str]:
        out = subprocess.run(
            [sys.executable, "-c", CODE],
            capture_output=True,
            text=True,
            env=clean_env(**extra),
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=60,
        )
        assert out.returncode == 0, out.stderr
        return set(json.loads(out.stdout))

    return _tools


def test_read_only_by_default(tools):
    assert tools() == READS


def test_writes_flag_registers_set_status(tools):
    assert tools(OPENAI_ADS_ENABLE_WRITES="true") == READS | WRITES


def test_spend_flags_without_writes_register_nothing_more(tools):
    assert tools(OPENAI_ADS_ENABLE_SPEND="true", OPENAI_ADS_ENABLE_DESTRUCTIVE="true") == READS


def test_read_only_overrides_everything(tools):
    got = tools(
        OPENAI_ADS_ENABLE_WRITES="true",
        OPENAI_ADS_ENABLE_SPEND="true",
        OPENAI_ADS_READ_ONLY="true",
    )
    assert got == READS


def test_invalid_env_fails_fast(clean_env):
    out = subprocess.run(
        [sys.executable, "-m", "mcp_openai_ads.server"],
        capture_output=True,
        text=True,
        env=clean_env(OPENAI_ADS_ENABLE_WRITES="k" * 20),
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=60,
    )
    assert out.returncode == 2
    assert "true or false" in out.stderr
    assert "k" * 20 not in out.stderr


async def test_stdio_server_lists_tools_end_to_end(clean_env):
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_openai_ads.server"], env=clean_env()
    )
    with anyio.fail_after(30):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
    assert {t.name for t in listed.tools} == READS
