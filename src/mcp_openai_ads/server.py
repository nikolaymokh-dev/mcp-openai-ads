"""FastMCP server factory and stdio entry point."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.fastmcp import FastMCP

from .config import Config, load_config
from .errors import AdsError
from .redact import RedactingFilter
from .registry import Registrar
from .runtime import Runtime
from .tools import (
    account,
    ad_edit,
    ad_group_edit,
    campaign_edit,
    entities,
    insights,
    lookup,
    status,
)

INSTRUCTIONS = """OpenAI Ads (ads in ChatGPT) via the Advertiser API. Unofficial server.
Pass `account` (alias from list_accounts, or adacct_…) to choose the ad account; changes
require it when several accounts are configured. Mutating tools exist only if the server owner
enabled them and default to dry_run=true: show the returned plan (request and before → after
diff) to the user and apply only after they agree. Activation, budget or bid increases and
archiving also need the plan_id from that dry-run. New objects are always created paused.
Money is in the account currency (50 = 50.00 USD); *_micros fields are shown next to a
readable amount."""

TOOL_MODULES = (
    account,
    entities,
    insights,
    lookup,
    campaign_edit,
    ad_group_edit,
    ad_edit,
    status,
)


@dataclass
class Server:
    mcp: FastMCP
    registrar: Registrar
    runtime: Runtime


def build_server(config: Config, runtime: Runtime | None = None) -> Server:
    rt = runtime or Runtime(config)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await rt.client.aclose()

    mcp = FastMCP("mcp-openai-ads", instructions=INSTRUCTIONS, lifespan=lifespan)
    reg = Registrar(mcp, config, rt.redactor)
    for module in TOOL_MODULES:
        module.register(reg, rt)
    return Server(mcp, reg, rt)


def _configure_logging(config: Config, rt: Runtime) -> None:
    """Route all logs to stderr through a redacting handler (replaces any existing ones)."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(rt.redactor))
    logging.basicConfig(level=config.log_level, handlers=[handler], force=True)
    logging.captureWarnings(True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    try:
        config = load_config()
        rt = Runtime(config)
        _configure_logging(config, rt)
        server = build_server(config, rt)
        # FastMCP.__init__ may install its own handler: re-apply ours so none is unredacted.
        _configure_logging(config, rt)
    except (AdsError, OSError) as exc:
        message = " ".join(str(exc).split())
        print(f"mcp-openai-ads: {message}", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        server.mcp.run()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as exc:  # last resort: log through the redacting handler, no traceback
        logging.getLogger("mcp_openai_ads").error("server stopped: %s: %s", type(exc).__name__, exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
