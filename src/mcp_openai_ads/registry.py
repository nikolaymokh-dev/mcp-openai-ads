"""Tool specs and registration by group and operation kind.

Every registered tool is wrapped so its output is redacted and unexpected exceptions
come back as redacted AdsError messages.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .config import Config
from .errors import AdsAPIError, AdsError, ConfigError, GuardError
from .guards import Kind, kinds_allowed
from .redact import Redactor

ToolFn = Callable[..., Awaitable[Any]]
_ORDER = (Kind.READ, Kind.WRITE, Kind.SPEND, Kind.DESTRUCTIVE)


@dataclass(frozen=True)
class ToolSpec:
    """Declarative tool description: name, group, possible kinds and covered endpoints."""

    name: str
    group: str
    kinds: tuple[Kind, ...]
    endpoints: tuple[tuple[str, str], ...] = ()

    @property
    def min_kind(self) -> Kind:
        return min(self.kinds, key=_ORDER.index)


def _guarded(fn: ToolFn, redactor: Redactor) -> ToolFn:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await fn(*args, **kwargs)
        except AdsAPIError:
            raise  # already redacted when created
        except AdsError as exc:
            message = redactor.text(str(exc))
            if isinstance(exc, GuardError):
                raise GuardError(message) from None
            if isinstance(exc, ConfigError):
                raise ConfigError(message) from None
            raise AdsError(message) from None
        except Exception as exc:  # never leak raw exception text
            raise AdsError(redactor.text(f"{type(exc).__name__}: {exc}")) from None
        return redactor.obj(result)

    return wrapper


class Registrar:
    """Registers a tool only if its group is enabled and its lowest kind is allowed."""

    def __init__(self, mcp: FastMCP, config: Config, redactor: Redactor) -> None:
        self._mcp = mcp
        self._config = config
        self._redactor = redactor
        self.declared: dict[str, ToolSpec] = {}
        self.registered: dict[str, ToolSpec] = {}

    def enabled(self, spec: ToolSpec) -> bool:
        return spec.group in self._config.tool_groups and kinds_allowed(
            self._config, {spec.min_kind}
        )

    def tool(self, spec: ToolSpec) -> Callable[[ToolFn], ToolFn]:
        def decorate(fn: ToolFn) -> ToolFn:
            if not inspect.iscoroutinefunction(fn):
                raise TypeError(f"tool {spec.name} must be an async function")
            if spec.name in self.declared:
                raise ValueError(f"duplicate tool {spec.name}")
            self.declared[spec.name] = spec
            if self.enabled(spec):
                annotations = ToolAnnotations(
                    readOnlyHint=spec.kinds == (Kind.READ,),
                    destructiveHint=Kind.DESTRUCTIVE in spec.kinds,
                    openWorldHint=True,
                )
                self._mcp.tool(name=spec.name, annotations=annotations)(
                    _guarded(fn, self._redactor)
                )
                self.registered[spec.name] = spec
            return fn

        return decorate
