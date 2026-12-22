"""Shared fixtures."""

from __future__ import annotations

import socket
from dataclasses import dataclass

import pytest
import respx

from mcp_openai_ads.client import API_BASE
from mcp_openai_ads.config import AccountConfig, Config
from mcp_openai_ads.runtime import Runtime
from mcp_openai_ads.server import Server, build_server

KEY_A = "test-key-aaaaaaaaaaaa"


class FakeClock:
    """Monotonic clock whose sleep() advances time instantly."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def acc_a() -> AccountConfig:
    return AccountConfig("main", "OPENAI_ADS_API_KEY__MAIN", KEY_A)


@pytest.fixture
def make_config(tmp_path, acc_a):
    """Config with one account 'main', all write flags on and state in tmp_path."""

    def _make(**overrides) -> Config:
        base = dict(
            accounts=(acc_a,),
            state_dir=tmp_path / "state",
            enable_writes=True,
            enable_spend=True,
            enable_destructive=True,
            timeout=5.0,
        )
        base.update(overrides)
        return Config(**base)

    return _make


@pytest.fixture
def mock_api():
    """Mock api.ads.openai.com; any request without a matching route fails the test."""
    with respx.mock(base_url=API_BASE, assert_all_called=False) as router:
        yield router


@pytest.fixture
def make_runtime(make_config, clock):
    def _make(**overrides) -> Runtime:
        cfg = make_config(**overrides)
        return Runtime(cfg, sleep=clock.sleep, clock=clock, jitter=lambda: 0.0)

    return _make


@pytest.fixture
async def rt(make_runtime):
    runtime = make_runtime()
    yield runtime
    await runtime.aclose()


@dataclass
class Harness:
    server: Server

    @property
    def rt(self) -> Runtime:
        return self.server.runtime

    @property
    def names(self) -> set[str]:
        return {t.name for t in self.server.mcp._tool_manager.list_tools()}

    async def call(self, name: str, /, **kwargs):
        tool = self.server.mcp._tool_manager.get_tool(name)
        assert tool is not None, f"tool {name} is not registered"
        return await tool.fn(**kwargs)


@pytest.fixture
def make_server(make_runtime):
    def _build(**overrides) -> Harness:
        runtime = make_runtime(**overrides)
        return Harness(build_server(runtime.config, runtime))

    return _build


@pytest.fixture
def h(make_server) -> Harness:
    """Server with one account 'main', all write flags on, state in tmp_path."""
    return make_server()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Tests must never open real internet sockets (AF_UNIX and pipes stay allowed)."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _blocked(sock) -> bool:
        return sock.family in (socket.AF_INET, socket.AF_INET6)

    def connect(self, address):
        if _blocked(self):
            raise OSError("network access is blocked in tests")
        return real_connect(self, address)

    def connect_ex(self, address):
        if _blocked(self):
            raise OSError("network access is blocked in tests")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
