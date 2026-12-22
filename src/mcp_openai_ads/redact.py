"""Strip API keys and other secrets from anything that may reach the model, logs or disk."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

MASK = "****"
SECRET_FIELDS = frozenset(
    {"api_key", "secret", "password", "private_key", "access_token", "client_secret"}
)


def _norm(name: str) -> str:
    return re.sub(r"[-_\s]", "", name.lower())


_SECRET_FIELDS_NORM = frozenset(
    {_norm(f) for f in SECRET_FIELDS}
    | {
        "apikey",
        "xapikey",
        "secret",
        "password",
        "privatekey",
        "accesstoken",
        "refreshtoken",
        "clientsecret",
        "authorization",
        "token",
    }
)
_PATTERNS = (
    (re.compile(r"(Bearer\s+)[^\s\"',;]+", re.IGNORECASE), r"\g<1>" + MASK),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"), MASK),
)
_MIN_SECRET_LEN = 8
_MIN_TAIL_LEN = 16


class Redactor:
    """Replaces known secrets and secret-looking values with a mask."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: set[str] = set()
        for secret in secrets:
            self.add(secret)

    def add(self, secret: str | None) -> None:
        if not secret:
            return
        secret = secret.strip()
        if len(secret) < _MIN_SECRET_LEN:
            return
        self._secrets.add(secret)
        for form in (json.dumps(secret)[1:-1], quote(secret, safe="")):
            if form != secret:
                self._secrets.add(form)

    def text(self, value: str) -> str:
        for secret in sorted(self._secrets, key=len, reverse=True):
            value = value.replace(secret, MASK)
        for pattern, replacement in _PATTERNS:
            value = pattern.sub(replacement, value)
        return value

    def obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, bytes | bytearray):
            return self.text(bytes(value).decode(errors="replace"))
        if isinstance(value, dict):
            return {
                self.obj(k) if isinstance(k, str) else k: (
                    MASK
                    if v is not None and isinstance(k, str) and _norm(k) in _SECRET_FIELDS_NORM
                    else self.obj(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, list | tuple | set | frozenset):
            return [self.obj(v) for v in value]
        return value


def mask_tail(secret: str) -> str:
    """Show only the last 4 characters of long secrets, so the owner can tell keys apart."""
    return f"{MASK}{secret[-4:]}" if len(secret) >= _MIN_TAIL_LEN else MASK


class RedactingFilter(logging.Filter):
    """Logging filter that redacts message, traceback and stack info of every record.

    Attach it to handlers: logger-level filters don't see records propagated from children.
    Never raises.
    """

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = self._redactor.text(record.getMessage())
            record.args = None
            if record.exc_info:
                record.exc_text = self._redactor.text(
                    logging.Formatter().formatException(record.exc_info)
                )
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = self._redactor.text(record.exc_text)
            if record.stack_info:
                record.stack_info = self._redactor.text(record.stack_info)
        except Exception:
            record.msg = self._redactor.text(str(record.msg) + " " + repr(record.args))
            record.args = None
        return True
