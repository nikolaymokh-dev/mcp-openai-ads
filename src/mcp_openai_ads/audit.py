"""Local audit log of applied mutations and owner-only files for secrets from the API."""

from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import AdsError, GuardError
from .redact import Redactor, mask_tail

_KIND_RE = re.compile(r"[a-z0-9_]{1,40}")
_REPR_CAP = 500


def _ensure_dir(path: Path) -> None:
    """Create `path` as a private (0700) directory; refuse symlinks, tighten loose modes."""
    if path.is_symlink():
        raise GuardError(f"refusing to use symlinked state directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise GuardError(f"state path is not a plain directory: {path}")
    if stat.S_IMODE(os.stat(path).st_mode) != 0o700:
        os.chmod(path, 0o700)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


class AuditLog:
    """Append-only JSONL log, one line per applied (or uncertain) mutation."""

    def __init__(self, state_dir: Path, redactor: Redactor) -> None:
        self._dir = state_dir
        self._redactor = redactor

    @property
    def path(self) -> Path:
        return self._dir / "audit.jsonl"

    def _line(self, entry: dict[str, Any]) -> bytes:
        ts = _now()
        try:
            payload = {**self._redactor.obj(entry), "ts": ts}
            text = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception as exc:  # circular refs, non-str keys, hostile objects...
            try:
                shown = self._redactor.text(repr(entry)[:4096])[:_REPR_CAP]
            except Exception:
                shown = "<unrepresentable>"
            text = json.dumps(
                {"ts": ts, "audit_error": type(exc).__name__, "repr": shown},
                ensure_ascii=False,
            )
        return (text + "\n").encode("utf-8")

    def redact_text(self, text: str) -> str:
        return self._redactor.text(text)

    def check_writable(self) -> None:
        """Raise (AdsError/GuardError) unless the log can be appended to; writes nothing."""
        try:
            _ensure_dir(self._dir)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except GuardError:
            raise
        except OSError as exc:
            raise AdsError(f"audit log is not writable ({self.path}): {exc}") from exc

    def record(self, entry: dict[str, Any]) -> None:
        data = self._line(entry)
        try:
            _ensure_dir(self._dir)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
            fd = os.open(self.path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
        except GuardError:
            raise
        except OSError as exc:
            raise AdsError(f"audit log could not be written to {self.path}: {exc}") from exc


def write_secret(
    state_dir: Path,
    kind: str,
    object_id: str,
    secret_fields: dict[str, Any],
    *,
    redactor: Redactor | None = None,
) -> dict[str, Any]:
    """Store secrets returned by the API in a 0600 file; return only the path and tails.

    `kind` must match [a-z0-9_]{1,40}; `object_id` is reduced to ASCII letters, digits, `_`, `-`.
    Non-string fields are persisted in the file but are not shown in `masked`. When `redactor`
    is given, every string secret is registered with it so it is masked in later audit lines.
    Raises AdsError (message says the secret was NOT saved) if the file cannot be written.
    """
    if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
        raise GuardError("secret kind must match [a-z0-9_]{1,40}")
    safe_id = (
        "".join(c for c in str(object_id) if c.isascii() and (c.isalnum() or c in "_-"))[:64]
        or "unknown"
    )
    payload = json.dumps(secret_fields, ensure_ascii=False, indent=2).encode("utf-8")
    secrets_dir = state_dir / "secrets"
    _ensure_dir(state_dir)
    _ensure_dir(secrets_dir)
    if redactor is not None:
        for value in secret_fields.values():
            if isinstance(value, str):
                redactor.add(value)

    path: Path | None = None
    fd: int | None = None
    try:
        for _ in range(10):
            name = f"{kind}-{safe_id}-{time.time_ns()}-{_secrets.token_hex(4)}.json"
            candidate = secrets_dir / name
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            path = candidate
            break
        if fd is None or path is None:
            raise OSError("could not allocate a unique file name")
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
        raise AdsError(
            f"secret was NOT saved (could not write file in {secrets_dir}): "
            f"{type(exc).__name__}; the secret returned by the API is lost, recreate the object"
        ) from exc
    masked = {k: mask_tail(v) for k, v in secret_fields.items() if isinstance(v, str) and v}
    return {"secret_file": str(path), "masked": masked}
