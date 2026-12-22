"""Error types and parsing of Ads API error responses.

Messages are safe to show to the model: API text goes through the redactor first.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

FEATURE_HINT = (
    "this feature is not enabled for the ad account; "
    "contact your OpenAI partner representative"
)


class AdsError(Exception):
    """Base class for all errors raised by the server."""


class ConfigError(AdsError):
    """Invalid environment configuration."""


class GuardError(AdsError):
    """A guardrail refused the call. The message says how to proceed."""


class AdsResponseError(AdsError):
    """The API answered with a malformed or unexpected response."""


class AdsAPIError(AdsError):
    """The Ads API returned an error, or the request failed in transit."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        request_id: str | None = None,
        method: str | None = None,
        path: str | None = None,
        uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.hint = hint
        self.request_id = request_id
        self.method = method
        self.path = path
        self.uncertain = uncertain

    def to_dict(self) -> dict[str, Any]:
        data = {
            "error": "api_error",
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "request_id": self.request_id,
            "request": (
                " ".join(p for p in (self.method, self.path) if p)
                if self.method or self.path
                else None
            ),
            "uncertain": True if self.uncertain else None,
        }
        return {k: v for k, v in data.items() if v is not None}

    def __str__(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


MAX_MESSAGE = 1000


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _loc_parts(loc: Any) -> list[Any]:
    if isinstance(loc, (str, int)):
        return [loc]
    if isinstance(loc, list):
        return loc
    return []


def _parse_body(body: Any, raw_text: str) -> tuple[str, str | None]:
    """Return (message, code) from the error formats the API may use."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = err.get("message") or json.dumps(err, ensure_ascii=False)
            return str(message), _text(err.get("code") or err.get("type"))
        if isinstance(err, str):
            return err, _text(body.get("code"))
        detail = body.get("detail")
        if isinstance(detail, list):
            parts = []
            for item in detail:
                if isinstance(item, dict):
                    loc = ".".join(
                        str(x) for x in _loc_parts(item.get("loc")) if x != "body"
                    )
                    msg = str(item.get("msg", ""))
                    parts.append(f"{loc}: {msg}" if loc else msg)
                else:
                    parts.append(str(item))
            message = "; ".join(p for p in parts if p)
            return message or "validation failed (no details)", "validation_error"
        if detail is not None:
            return str(detail), None
        if body.get("message"):
            return str(body["message"]), _text(body.get("code"))
    return (raw_text or "").strip() or "no error details", None


def hint_for(
    status: int, message: str, path: str, key_env: str, retry_after: float | None
) -> str | None:
    low = message.lower()
    if status == 401:
        return (
            f"the API key from {key_env} is invalid or revoked; "
            "create a new one in Ads Manager → Settings → API keys"
        )
    if "conversion bidding is not enabled" in low:
        return FEATURE_HINT
    if status == 403 and path.startswith("/ad_account/brand"):
        return FEATURE_HINT
    feature_paths = {"/conversions/pixels", "/conversions/api_keys"}
    if status == 404 and path.rstrip("/") in feature_paths and "not found" in low:
        return FEATURE_HINT
    if "client data source not found" in low:
        return (
            "the event setting references a conversion source "
            "that does not exist in this account"
        )
    if status == 403:
        return "access denied: check the account, the key's access and feature availability"
    if status == 404:
        return "not found: check the exact id, the selected account and the resource type"
    if status == 409:
        return (
            "conflict: an Idempotency-Key was reused with a different body, "
            "or the resource changed; re-read it before retrying"
        )
    if status == 413:
        return "request too large for this endpoint"
    if status == 429:
        wait = f" (retry after ~{retry_after:.0f}s)" if retry_after else ""
        return f"rate limited even after retries{wait}; wait and try again"
    if status >= 500:
        return "temporary failure on the OpenAI side; the change may or may not have been saved"
    return None


def from_response(
    resp: httpx.Response,
    *,
    method: str,
    path: str,
    key_env: str,
    retry_after: float | None,
    redactor: Callable[[str], str],
) -> AdsAPIError:
    try:
        body = resp.json()
    except ValueError:
        body = None
    try:
        message, code = _parse_body(body, resp.text)
    except Exception:
        message, code = (resp.text or "").strip() or "no error details", None
    message = redactor(message)[:MAX_MESSAGE] or "no error details"
    if code is not None:
        code = redactor(code)[:MAX_MESSAGE]
    request_id = (
        resp.headers.get("x-request-id")
        or resp.headers.get("openai-request-id")
        or resp.headers.get("request-id")
    )
    if request_id is not None:
        request_id = redactor(request_id)
    return AdsAPIError(
        resp.status_code,
        message,
        code=code,
        hint=hint_for(resp.status_code, message, path, key_env, retry_after),
        request_id=request_id,
        method=method,
        path=path,
    )
