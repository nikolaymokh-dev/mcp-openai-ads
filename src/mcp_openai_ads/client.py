"""HTTP client for api.ads.openai.com: auth headers, retries, rate limits, pagination."""

from __future__ import annotations

import asyncio
import datetime
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from . import __version__
from .config import AccountConfig, Config
from .errors import AdsAPIError, AdsResponseError, GuardError, from_response
from .redact import Redactor

API_BASE = "https://api.ads.openai.com/v1"
RETRY_STATUSES = frozenset({429, 502, 503, 504})
UNCERTAIN_STATUSES = frozenset({502, 503, 504})
MAX_ATTEMPTS = 3
RETRY_BUDGET_SECONDS = 30.0
ENDPOINT_RPM = 480  # 80% of the documented 600 rpm per endpoint
MAX_PAGE = 500

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]

_log = logging.getLogger("mcp_openai_ads.client")
_PATH_RE = re.compile(r"^(/[A-Za-z0-9_.-]+)+$")
_ID_SEGMENT = re.compile(r"^(?=.*\d)[A-Za-z0-9_-]+$|^[A-Za-z0-9_-]{24,}$")
# Failures where the request provably never reached the server: always safe to retry.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class TokenBucket:
    """Async token bucket: `per_minute` tokens per minute, burst up to a full minute."""

    def __init__(self, per_minute: int, clock: Clock, sleep: Sleep) -> None:
        self.capacity = float(max(1, per_minute))
        self.tokens = self.capacity
        self.rate = self.capacity / 60.0
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                elapsed = now - self._updated
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self._updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                await self._sleep((1 - self.tokens) / self.rate)


def endpoint_template(method: str, path: str) -> str:
    """Group paths per endpoint for rate limiting: /campaigns/cmpn_1/pause → {id}."""
    segments = ["{id}" if _ID_SEGMENT.match(s) else s for s in path.split("/")]
    return f"{method} {'/'.join(segments)}"


def _check_path(path: str) -> None:
    if not _PATH_RE.fullmatch(path) or any(s in (".", "..") for s in path.split("/")):
        raise GuardError(f"invalid API path {path!r}")


def _clean(params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not params:
        return None
    return {k: v for k, v in params.items() if v is not None}


def _retry_after(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.UTC)
        return max(0.0, (when - datetime.datetime.now(datetime.UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


def _json(resp: httpx.Response, redact: Callable[[str], str]) -> Any:
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError:
        return {"raw": redact(resp.text[:1000])}


class AdsClient:
    """Async client for the Ads API.

    `base_url` and `transport` exist for tests only: a different base_url would send the
    Bearer key to another host. `files` passed to `request` must be bytes (not streams),
    because a stream cannot be re-sent on retry.
    """

    def __init__(
        self,
        config: Config,
        redactor: Redactor,
        *,
        base_url: str = API_BASE,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._config = config
        self._redactor = redactor
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(config.timeout, connect=10.0),
            follow_redirects=False,
            transport=transport,
            headers={
                "Accept": "application/json",
                "User-Agent": f"mcp-openai-ads/{__version__}",
            },
        )
        self._key_buckets: dict[str, TokenBucket] = {}
        self._endpoint_buckets: dict[tuple[str, str], TokenBucket] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self, acc: AccountConfig, idempotency_key: str | None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {acc.key}"}
        if acc.partner:
            if not acc.account_id:
                raise GuardError(
                    f"partner account {acc.alias!r} has no account id; "
                    "the OpenAI-Ad-Account header cannot be set"
                )
            headers["OpenAI-Ad-Account"] = acc.account_id
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def _throttle(self, acc: AccountConfig, method: str, path: str) -> None:
        rpm = self._config.max_rpm
        if acc.key_env not in self._key_buckets:
            self._key_buckets[acc.key_env] = TokenBucket(rpm, self._clock, self._sleep)
        endpoint = (acc.key_env, endpoint_template(method, path))
        if endpoint not in self._endpoint_buckets:
            self._endpoint_buckets[endpoint] = TokenBucket(
                min(ENDPOINT_RPM, rpm), self._clock, self._sleep
            )
        await self._key_buckets[acc.key_env].acquire()
        await self._endpoint_buckets[endpoint].acquire()

    async def _backoff(self, attempt: int, retry_after: float | None, started: float) -> bool:
        if retry_after is not None:
            delay = retry_after
        else:
            delay = 0.5 * 2 ** (attempt - 1) + self._jitter() * 0.25
        if self._clock() - started + delay > RETRY_BUDGET_SECONDS:
            return False
        await self._sleep(delay)
        return True

    async def request(
        self,
        acc: AccountConfig,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        files: Any = None,
        data: Any = None,
        idempotency_key: str | None = None,
        timeout: float | None = None,
        safe: bool = False,
    ) -> Any:
        """`safe` marks a POST without side effects: retried like a GET, never uncertain."""
        _check_path(path)
        redact = self._redactor.text
        headers = self._headers(acc, idempotency_key)
        keyed = idempotency_key is not None
        is_get = safe or method == "GET"
        replayable = is_get or keyed
        safe_hint = (
            "the request may or may not have been applied; "
            + (
                "retrying with the same Idempotency-Key is safe"
                if keyed
                else "re-read the object before retrying"
            )
        )
        started = self._clock()
        attempt = 0
        while True:
            attempt += 1
            await self._throttle(acc, method, path)
            try:
                resp = await self._http.request(
                    method,
                    path,
                    params=_clean(params),
                    json=json,
                    files=files,
                    data=data,
                    headers=headers,
                    timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except httpx.RequestError as exc:
                never_sent = isinstance(exc, _NEVER_SENT)
                if (never_sent or replayable) and attempt < MAX_ATTEMPTS:
                    if await self._backoff(attempt, None, started):
                        continue
                uncertain = not never_sent and not is_get
                raise AdsAPIError(
                    0,
                    redact(f"network error: {type(exc).__name__}"),
                    code="network_error",
                    hint=safe_hint if uncertain else None,
                    method=method,
                    path=path,
                    uncertain=uncertain,
                ) from None
            _log.debug("%s %s -> %s", method, path, resp.status_code)
            if 300 <= resp.status_code < 400:
                raise AdsAPIError(
                    resp.status_code,
                    "unexpected redirect from the API; not followed",
                    method=method,
                    path=path,
                )
            if resp.status_code < 400:
                return _json(resp, redact)
            retry_after = _retry_after(resp)
            status = resp.status_code
            # 429 means the request was rejected, so replaying it is always safe.
            can_retry = status in RETRY_STATUSES and (status == 429 or replayable)
            if can_retry and attempt < MAX_ATTEMPTS:
                if await self._backoff(attempt, retry_after, started):
                    continue
            err = from_response(
                resp,
                method=method,
                path=path,
                key_env=acc.key_env,
                retry_after=retry_after,
                redactor=redact,
            )
            if status >= 500 and safe:
                err.hint = "temporary API error; nothing was changed, try again later"
            elif status >= 500 and not is_get:
                err.uncertain = True
                err.hint = f"{err.hint}; {safe_hint}" if err.hint else safe_hint
            raise err

    async def get(
        self, acc: AccountConfig, path: str, params: Mapping[str, Any] | None = None
    ) -> Any:
        return await self.request(acc, "GET", path, params=params)

    async def post(
        self,
        acc: AccountConfig,
        path: str,
        json: Any = None,
        *,
        idempotency_key: str | None = None,
    ) -> Any:
        return await self.request(acc, "POST", path, json=json, idempotency_key=idempotency_key)

    async def patch(self, acc: AccountConfig, path: str, json: Any = None) -> Any:
        return await self.request(acc, "PATCH", path, json=json)

    async def delete(self, acc: AccountConfig, path: str) -> Any:
        return await self.request(acc, "DELETE", path)

    async def paginate(
        self,
        acc: AccountConfig,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        max_items: int = MAX_PAGE,
        after: str | None = None,
    ) -> dict[str, Any]:
        """Follow `last_id` cursors until `max_items` items or the end of the list."""
        if max_items <= 0:
            raise GuardError("max_items must be positive")
        items: list[Any] = []
        cursor = after
        has_more = False
        seen: set[str] = set()
        while len(items) < max_items:
            page_params = {**(params or {}), "limit": min(MAX_PAGE, max_items - len(items))}
            if cursor:
                page_params["after"] = cursor
            page = await self.get(acc, path, page_params)
            if not isinstance(page, dict):
                raise AdsResponseError(f"unexpected non-object page from {path}")
            data = page.get("data") or []
            if not isinstance(data, list):
                raise AdsResponseError(f"unexpected page data from {path}")
            items.extend(data)
            has_more = bool(page.get("has_more"))
            cursor = page.get("last_id")
            if not has_more or not cursor or not data:
                break
            if cursor in seen:
                has_more = False
                break
            seen.add(cursor)
        if len(items) > max_items:
            items = items[:max_items]
            last = items[-1]
            cursor = last.get("id") if isinstance(last, dict) else None
            has_more = True
        return {
            "data": items,
            "has_more": has_more,
            "next_after": cursor if has_more else None,
        }
