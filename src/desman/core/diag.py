"""Best-effort local diagnostic journal (ADR 0022)."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
import traceback
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

from desman.core import db, filelock

if TYPE_CHECKING:
    from collections.abc import Iterator

    from desman.config import Config

DAILY_CAP = 5 * 1024 * 1024
RETENTION_DAYS = 7
MAX_LINE = 128 * 1024
MAX_READ = 10_000
_FILE = re.compile(r"diagnostics-(\d{4}-\d{2}-\d{2})\.(?:jsonl|cap)")
_PEM = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----[\s\S]*?-----END [^-\n]*PRIVATE KEY-----")
_ids: ContextVar[dict[str, str] | None] = ContextVar("diagnostic_ids", default=None)
_temporary: ContextVar[bool] = ContextVar("diagnostic_temporary", default=False)
_settings: tuple[bool, Config | None, tuple[str, ...]] = (False, None, ())


def _directory() -> Path:
    return db.data_dir() / "logs"


def _files(*, include_caps: bool = False) -> Iterator[tuple[date, Path]]:
    for path in _directory().glob("diagnostics-*" if include_caps else "diagnostics-*.jsonl"):
        match = _FILE.fullmatch(path.name)
        if match:
            with suppress(ValueError):
                yield date.fromisoformat(match[1]), path


def secrets(config: Config | None = None) -> tuple[str, ...]:
    """Additional credentials that need exact matching, including bare PEM payloads."""
    found = {os.environ.get("HF_TOKEN", "")}
    for name in ("node.key", "operator.key"):
        with suppress(OSError, UnicodeError):
            path = db.data_dir() / name
            if not path.is_file():
                continue
            with path.open(encoding="utf-8") as file:
                key = file.read(4096).strip()
            found.add(key)
            found.update(line for line in key.splitlines() if not line.startswith("-----"))
    configured = (
        {key.value for keys in config.api_keys.values() for key in keys} if config else set()
    )
    variants = {
        encoded
        for key in found | configured
        if key
        for encoded in (
            escape(key),
            json.dumps(key)[1:-1],
            json.dumps(key, ensure_ascii=False)[1:-1],
        )
        if encoded != key
    }
    return tuple(sorted((found | variants) - {""}, key=len, reverse=True))


def configure(enabled: bool, config: Config | None) -> None:
    global _settings
    try:
        extra = secrets(config) if enabled else ()
    except Exception:
        enabled, extra = False, ()
    _settings = (enabled, config, extra)
    with suppress(Exception):
        cutoff = datetime.now(UTC).date() - timedelta(days=RETENTION_DAYS)
        for day, path in _files(include_caps=True):
            if day <= cutoff:
                with suppress(OSError):
                    path.unlink()


def enabled() -> bool:
    return _settings[0]


@contextmanager
def context(
    *, session: str | None = None, task: str | None = None, temporary: bool = False
) -> Iterator[None]:
    ids = dict(_ids.get() or {})
    if session is not None:
        ids["session"] = session
    if task is not None:
        ids["task"] = task
    token = _ids.set(ids)
    privacy = _temporary.set(temporary or _temporary.get())
    try:
        yield
    except BaseException as exc:
        if _temporary.get():
            exception("temporary chat", exc)
        raise
    finally:
        _temporary.reset(privacy)
        _ids.reset(token)


def redact(
    value: Any, config: Config | None, extra: tuple[str, ...], limit: int | None = None
) -> Any:
    from desman.providers import REDACTED, redact_keys

    if isinstance(value, str):
        value = _PEM.sub(REDACTED, value)
        for secret in extra:
            value = value.replace(secret, REDACTED)
        value = redact_keys(value, config)[0]
        home = str(Path.home())
        if home and home != "/":
            value = re.sub(re.escape(home) + r"(?=[/\\]|$)", "~", value)
        return value[:limit]
    if isinstance(value, dict):
        return {
            redact(k, config, extra, limit): redact(v, config, extra, limit)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, config, extra, limit) for item in value]
    return value


def event(name: str, /, **fields: Any) -> None:
    active, config, extra = _settings
    if not active or _temporary.get():
        return
    with suppress(Exception):
        now = datetime.now(UTC)
        record = {"at": now.isoformat(), "pid": os.getpid(), "event": name}
        clean = redact({**fields, **(_ids.get() or {})}, config, extra, 4000)
        if name == "exception" and isinstance(fields.get("traceback"), str):
            clean["traceback"] = redact(fields["traceback"], config, extra)[-20_000:]
        clean.update(record)
        clean["event"] = redact(name, config, extra, 4000)
        line = _line(clean)
        while len(line) > MAX_LINE:
            stack, message = clean.get("traceback"), clean.get("message")
            if stack and isinstance(stack, str):
                clean["traceback"] = stack[len(stack) - len(stack) // 2 :]
            if message and isinstance(message, str):
                clean["message"] = message[: len(message) // 2]
            shortened = _line(clean)
            if len(shortened) == len(line):
                break
            line = shortened
        if len(line) > MAX_LINE:
            return
        directory = _directory()
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            return
        directory.mkdir(mode=0o700, exist_ok=True)
        if os.name != "nt" and directory.stat().st_mode & 0o077:
            directory.chmod(0o700)
        path = directory / f"diagnostics-{now.date()}.jsonl"
        cap = path.with_suffix(".cap")
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        with (
            _append_lock(directory / "diagnostics.lock", flags | nofollow)
            if sys.platform == "win32"
            else nullcontext()
        ):
            if cap.exists():
                return
            append = 0 if sys.platform == "win32" else os.O_APPEND
            fd = os.open(path, flags | append | nofollow, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return
                if sys.platform != "win32" and info.st_mode & 0o077:
                    os.fchmod(fd, 0o600)
                marker = _line({**record, "event": "cap_reached"})
                if info.st_size + len(line) + len(marker) > DAILY_CAP:
                    claim = os.open(cap, flags | os.O_EXCL, 0o600)
                    os.close(claim)
                    line = marker
                elif cap.exists():
                    return
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, line)
            finally:
                os.close(fd)


@contextmanager
def _append_lock(path: Path, flags: int) -> Iterator[None]:
    fd = os.open(path, flags, 0o600)
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            try:
                filelock.lock(fd, blocking=False)
            except BlockingIOError:
                time.sleep(0.01)
            else:
                break
        else:
            raise TimeoutError("Diagnostic journal lock is busy")
        try:
            yield
        finally:
            filelock.unlock(fd)
    finally:
        os.close(fd)


def _line(value: dict[str, Any]) -> bytes:
    return (
        json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=False) + "\n"
    ).encode("utf-8", errors="backslashreplace")


def exception(where: str, exc: BaseException) -> None:
    if enabled() or _temporary.get():
        with suppress(Exception):
            if getattr(exc, "_desman_diagnostic_recorded", False):
                return
            if _temporary.get():
                # Once the context unwinds, outer handlers must still keep this private.
                exc._desman_diagnostic_recorded = True  # type: ignore[attr-defined]
                return
            message = str(exc)
            stack = "".join(traceback.format_exception(exc))
            exc._desman_diagnostic_recorded = True  # type: ignore[attr-defined]
            event(
                "exception",
                where=where,
                type=type(exc).__name__,
                message=message,
                traceback=stack,
            )


def _rows(since: datetime, now: datetime) -> Iterator[dict[str, Any]]:
    for day, path in sorted(_files()):
        if (
            not since.astimezone(UTC).date() <= day <= now.date()
            or not path.is_file()
            or path.is_symlink()
        ):
            continue
        with suppress(OSError), path.open("rb") as file:
            data = file.read(DAILY_CAP + MAX_LINE)
            for line in data.split(b"\n")[:-1]:
                if len(line) > MAX_LINE:
                    continue
                with suppress(ValueError, TypeError, KeyError, RecursionError):
                    row = json.loads(line)
                    if isinstance(row, dict) and since <= db.parse_iso(row["at"]) <= now:
                        yield row


def read(since: datetime, sessions: set[str], tasks: set[str]) -> list[dict[str, Any]]:
    from collections import deque

    def matches(row: dict[str, Any]) -> bool:
        session, task = row.get("session"), row.get("task")
        return (isinstance(session, str) and session in sessions) or (
            isinstance(task, str) and task in tasks
        )

    found: deque[dict[str, Any]] = deque(maxlen=MAX_READ)
    with suppress(Exception):
        now = datetime.now(UTC)
        pids = {
            row["pid"] for row in _rows(since, now) if type(row.get("pid")) is int and matches(row)
        }
        for row in _rows(since, now):
            if matches(row):
                found.append(row)
            elif row.get("session") is None and row.get("task") is None:
                name, pid = row.get("event"), row.get("pid")
                process_event = name in ("provider_error", "start", "config_changed", "cap_reached")
                process_exception = (
                    name == "exception"
                    and row.get("where") in ("cli", "page_request")
                    and isinstance(row.get("type"), str)
                    and row.keys() <= {"at", "pid", "event", "where", "type", "command"}
                )
                if type(pid) is int and pid in pids and (process_event or process_exception):
                    found.append(row)
    return sorted(found, key=lambda row: db.parse_iso(row["at"]))


def clear() -> None:
    with suppress(Exception):
        for _, path in _files(include_caps=True):
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            (_directory() / "diagnostics.lock").unlink(missing_ok=True)  # Windows appends
