"""Runtime: wires config, client, accounts, plans, audit and executor for one server."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable

import httpx

from .accounts import AccountRegistry
from .audit import AuditLog
from .client import AdsClient, Clock, Sleep
from .config import Config
from .executor import Executor
from .guards import PlanStore
from .redact import Redactor


class Runtime:
    def __init__(
        self,
        config: Config,
        *,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        jitter: Callable[[], float] = random.random,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.redactor = Redactor(config.secrets)
        self.client = AdsClient(
            config, self.redactor, sleep=sleep, clock=clock, jitter=jitter, transport=transport
        )
        self.accounts = AccountRegistry(config, self.client)
        self.plans = PlanStore(clock=clock)
        self.audit = AuditLog(config.state_dir, self.redactor)
        self.executor = Executor(config, self.client, self.audit, self.plans)

    async def aclose(self) -> None:
        await self.client.aclose()
