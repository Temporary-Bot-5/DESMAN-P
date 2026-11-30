"""Release-tag updates for the owner's registry, with schema consent and rollback.

The updater runs separately from the service it restarts. External commands and waits
are injectable; importing this module never contacts git, systemd or the live registry.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from cryptography.exceptions import InvalidSignature

from desman.core import filelock
from desman.i18n import t
from desman.net import sign
from desman.registry import admin, store

DAILY_TIMER = "desman-registry-daily.timer"
HEALTH_TIMER = "desman-registry-health.timer"
TIMERS = [DAILY_TIMER, HEALTH_TIMER]
_RECOVERABLE = (OSError, subprocess.SubprocessError, RuntimeError, ValueError, sqlite3.Error)
# Journal entries that leave an Update warning in health until a later run clears them.
WARNINGS = ("update_waiting", "update_failed", "update_refused")


class Runner(Protocol):
    def __call__(self, args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]: ...


def run(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    if args[0] == "git":
        args = ["git", "--no-replace-objects", "-c", f"core.hooksPath={os.devnull}", *args[1:]]
    return subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _command(runner: Runner, app: Path, args: list[str]) -> str:
    result = runner(args, cwd=app)
    if result.returncode:
        # Outputs may contain credentials (remote URLs, pip indexes). Keep diagnostics to
        # the executable and status; never journal arbitrary output from a subprocess.
        raise RuntimeError(f"{Path(args[0]).name}: exit {result.returncode}")
    return result.stdout.strip()


def _schema(path: Path) -> int:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _changed_schema(path: Path, current: int) -> bool:
    try:
        return _schema(path) != current
    except (OSError, sqlite3.Error):
        return True  # an unreadable migrated DB also needs restoration


def _log(directory: Path, action: str, details: dict[str, Any]) -> None:
    # No migrations: the service owns schema upgrades, never the updater's old code.
    conn = sqlite3.connect(directory / store.DB_NAME, isolation_level=None)
    try:
        store.log(conn, action, details=details)
    finally:
        conn.close()


def release_message(tag: str, commit: str) -> bytes:
    """Signed bytes for the owner and verifier of an annotated registry tag."""
    if not re.fullmatch(r"v[0-9A-Za-z._+-]+", tag) or not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", commit
    ):
        raise ValueError(t("Expected a release tag and a full commit ID."))
    return f"DESMAN-REGISTRY-UPDATE-v1\n{tag}\n{commit}\n".encode("ascii")


def _verify_release(git: Callable[..., str], tag: str, commit: str) -> None:
    try:
        _, _, signature = git("cat-file", "tag", f"refs/tags/{tag}").partition("\n\n")
        if not re.fullmatch(r"[0-9a-f]{128}", signature):
            raise ValueError("expected a hexadecimal signature")
        sign.load_root(sign.ROOT_PUB).verify(bytes.fromhex(signature), release_message(tag, commit))
    except (InvalidSignature, OSError, RuntimeError, ValueError) as e:
        raise RuntimeError(t("The release tag has no valid registry root signature.")) from e


def _binds(node: ast.AST) -> str | None:
    """A name bound by a definition, handler or match pattern."""
    named = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler
    if isinstance(node, named | ast.MatchAs | ast.MatchStar):
        name = node.name
        return name if isinstance(name, str) else None
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


# The reader refuses a module that could reach its own globals by another road than the
# name (frames, __dict__, exec through pickle...): store.py may import only these, and use no
# dunder attribute (its docstring says so; a test reads the real file). This keeps the
# consent question honest for ordinary code; the guard is the root signature and the schema
# check after installation, which rolls back a change made without consent.
_REFLECTION = frozenset(
    {"globals", "locals", "vars", "setattr", "getattr", "delattr", "exec", "eval", "compile"}
    | {"__import__", "__builtins__", "breakpoint"}
)
_FRAME_ATTRS = ("f_", "gi_", "cr_", "ag_", "tb_")
_STORE_IMPORTS = frozenset(
    {"__future__", "bisect", "hashlib", "json", "os", "sqlite3", "uuid", "collections"}
    | {"contextlib", "dataclasses", "datetime", "pathlib", "typing", "cryptography", "desman"}
)


def _imported(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.ImportFrom):
        return [node.module or ""] if node.level == 0 else [""]  # relative: refused
    return [alias.name for alias in node.names]


def _candidate_schema(source: str) -> int | None:
    """Recognize the registry's annotated tuple without evaluating any expression."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    declarations = [
        node
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "MIGRATIONS"
    ]
    if len(declarations) != 1:
        return None
    declaration = declarations[0]
    if any(
        isinstance(node, ast.Name)
        and node.id == "MIGRATIONS"
        and not isinstance(node.ctx, ast.Load)
        and node is not declaration.target
        or isinstance(node, ast.alias)
        and (node.asname or node.name.split(".")[0]) in {"MIGRATIONS", "*"}
        or _binds(node) == "MIGRATIONS"
        or isinstance(node, ast.Attribute)
        and (
            node.attr == "modules"
            or node.attr == "MIGRATIONS"
            and not isinstance(node.ctx, ast.Load)
        )
        or isinstance(node, ast.Name)
        and node.id in _REFLECTION
        or isinstance(node, ast.Attribute)
        and (node.attr.startswith("__") or node.attr.startswith(_FRAME_ATTRS))
        or isinstance(node, ast.Import | ast.ImportFrom)
        and any(name.split(".")[0] not in _STORE_IMPORTS for name in _imported(node))
        for node in ast.walk(tree)
    ):
        return None
    value = declaration.value
    if isinstance(value, ast.Tuple) and all(
        isinstance(item, ast.JoinedStr)
        or (isinstance(item, ast.Constant) and isinstance(item.value, str))
        for item in value.elts
    ):
        return len(value.elts)
    return None


def _backup(directory: Path, now: datetime) -> Path:
    folder = directory / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    dest = folder / now.astimezone(UTC).strftime("registry-preupdate-%Y%m%d-%H%M%SZ.db")
    admin.backup(directory / store.DB_NAME, dest)
    pattern = re.compile(r"registry-preupdate-(\d{8}-\d{6}Z)\.db", re.ASCII)
    files = []
    for path in folder.iterdir():
        match = pattern.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            try:
                stamp = datetime.strptime(match[1], "%Y%m%d-%H%M%SZ").replace(tzinfo=UTC)
            except ValueError:
                continue
            if stamp <= now + timedelta(minutes=5):
                files.append(path)
    for path in sorted(files)[:-14]:
        path.unlink()
    return dest


def _restore(directory: Path, backup: Path) -> None:
    path = directory / store.DB_NAME
    # The service is stopped by the caller. Restore through SQLite so Windows
    # does not need to replace a file held by an otherwise idle connection.
    with (
        closing(sqlite3.connect(backup.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(path, timeout=5)) as target,
    ):
        source.backup(target)
    path.chmod(0o600)


def _wait_health(
    app: Path,
    runner: Runner,
    sleep: Callable[[float], None],
    command: list[str],
    baseline: Counter[str] | None = None,
) -> None:
    """Wait until the database and the server answer, and nothing else fails anew.

    Checks that failed before the update (an expired assignment, an old backup, little disk
    space) say nothing about the release and would roll a good one back. `baseline`: the
    checks that failed then; None (a rollback) waits for the core only.
    """
    command = [*command, "--json"]
    for attempt in range(30):
        result = runner(command, cwd=app)
        if result.returncode == 0 or (
            _registry_ready(result.stdout)
            and (baseline is None or not _failing(result.stdout) - baseline)
        ):
            return
        if attempt < 29:
            sleep(2)
    raise RuntimeError("health failed")


def _registry_ready(output: str) -> bool:
    try:
        value = json.loads(output)
    except ValueError:
        return False
    checks = value.get("checks") if isinstance(value, dict) else None
    if not isinstance(checks, list):
        return False
    core = [c for c in checks if isinstance(c, dict) and c.get("name") in ("database", "server")]
    return {c["name"] for c in core if c.get("level") == "ok"} == {"database", "server"} and all(
        c.get("level") == "ok" for c in core
    )


# The updater's own backup and install use disk: a `disk` failure during the update is not
# the release's. `update` is the updater's own state.
_NOT_THE_RELEASE = frozenset({"disk", "update"})


def _failing(output: str) -> Counter[str]:
    """How many checks of each name are at level fail in `health --json` (unreadable: none).

    Counted, not a set: `assignments` and `backup` may each appear twice.
    """
    try:
        value = json.loads(output)
    except ValueError:
        return Counter()
    checks = value.get("checks") if isinstance(value, dict) else None
    if not isinstance(checks, list):
        return Counter()
    return Counter(
        str(c.get("name"))
        for c in checks
        if isinstance(c, dict)
        and c.get("level") == "fail"
        and c.get("name") not in _NOT_THE_RELEASE
    )


def _baseline(app: Path, runner: Runner, command: list[str]) -> Counter[str]:
    """The checks failing before the update; unreadable (the old server down): none."""
    try:
        result = runner([*command, "--json"], cwd=app)
    except (OSError, subprocess.SubprocessError):
        return Counter()
    return _failing(result.stdout) if _registry_ready(result.stdout) else Counter()


def update(
    directory: Path,
    *,
    app: Path | None = None,
    check: bool = False,
    allow_schema: bool = False,
    to: str | None = None,
    runner: Runner = run,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, bool]:
    """Return a translated message and success flag. Never create or migrate a database."""
    directory = directory.resolve()
    if not (directory / store.DB_NAME).is_file():
        raise admin.AdminError(
            t(
                "No database at {path}: the registry has not run yet.",
                path=str(directory / store.DB_NAME),
            )
        )
    with (directory / store.UPDATE_LOCK).open("a+b") as lock:
        for attempt in range(10):
            try:
                filelock.lock(lock.fileno(), blocking=False)
                break
            except BlockingIOError:
                # health and daily probe this lock for a moment (store.update_running);
                # an admin command holds it while it runs (admin.outside_update)
                if attempt == 9:
                    # A timer run tries again tomorrow; an explicit request did not happen.
                    explicit = to is not None or allow_schema
                    return t(
                        "The registry is busy (another update or an admin command); the next run tries again."
                    ), not explicit
                sleep(0.2)
        previous = None
        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGTERM, _terminate)
        try:
            return _update(
                directory,
                app,
                check,
                allow_schema,
                to,
                runner,
                sleep,
                now or datetime.now(UTC),
                which,
            )
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, sqlite3.Error) as e:
            raise admin.AdminError(t("Registry update refused: {error}", error=str(e)[:500])) from e
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
            filelock.unlock(lock.fileno())


def _terminate(signum: int, frame: object) -> None:
    raise SystemExit(128 + signum)  # unwinds through the updater's cleanup


def _update(
    directory: Path,
    app: Path | None,
    check: bool,
    allow_schema: bool,
    to: str | None,
    runner: Runner,
    sleep: Callable[[float], None],
    now: datetime,
    which: Callable[[str], str | None],
) -> tuple[str, bool]:
    marker = directory / store.UPDATE_MARKER
    if marker.exists():
        raise RuntimeError(t("A previous registry update needs manual recovery."))
    source = Path(__file__).resolve().parent if app is None else app.resolve()
    app = Path(_command(runner, source, ["git", "rev-parse", "--show-toplevel"]))

    def git(*args: str) -> str:
        return _command(runner, app, ["git", *args])

    # Timers rule: an earlier run that left the maintenance timers stopped is retried on every
    # real run until a start succeeds (journaled once as update_timers_started, which health
    # and the warning logic skip). A failed retry never blocks the update itself and keeps
    # "current" from clearing the warning.
    timers_down = False
    if not check and _timers_pending(directory):
        try:
            _command(runner, app, ["systemctl", "--user", "start", *TIMERS])
            _log(directory, "update_timers_started", {})
        except (OSError, subprocess.SubprocessError, RuntimeError):
            timers_down = True

    # --force: a tag the owner re-signed under the same name replaces the local copy
    # (a plain fetch refuses to clobber it and every later update would fail). The
    # signature and forward ancestry are checked below either way.
    git("fetch", "--tags", "--force", "origin")
    tags = git(
        "-c", "versionsort.suffix=-", "tag", "--merged", "origin/master", "--sort=-v:refname", "v*"
    ).splitlines()
    if to is not None and to not in tags:
        raise RuntimeError(t("The release tag must be on origin/master."))
    if not tags:
        if timers_down:
            return t("Registry update failed at {step}.", step=step_message("start timers")), False
        return t("Registry is up to date."), True
    tag = to or tags[0]
    old = git("rev-parse", "HEAD")
    commit = git("rev-parse", f"refs/tags/{tag}^{{commit}}")
    ancestor = runner(["git", "merge-base", "--is-ancestor", old, commit], cwd=app)
    if ancestor.returncode not in (0, 1):
        raise RuntimeError("git merge-base failed")
    if old == commit or ancestor.returncode == 1:
        if to is not None and old != commit:
            return t(
                "Release {tag} is older than the installed version or on another branch: refused.",
                tag=tag,
            ), False
        if timers_down:
            return t("Registry update failed at {step}.", step=step_message("start timers")), False
        if not check:
            row = _latest(directory)
            if row is not None and row[0] in WARNINGS:
                _log(directory, "update_current", {"tag": tag, "commit": old})
        if to is not None:
            return t("Registry is already at release {tag}.", tag=tag), True
        return t("Registry is up to date."), True
    try:
        _verify_release(git, tag, commit)
    except RuntimeError:
        if not check:
            row = _latest(directory)
            details = _details(row[1]) if row is not None else {}
            if not (
                row is not None
                and row[0] == "update_refused"
                and details.get("tag") == tag
                and details.get("commit") == commit
            ):
                _log(directory, "update_refused", {"tag": tag, "commit": commit})
        raise
    if git("status", "--porcelain"):
        raise RuntimeError(t("The registry checkout has uncommitted changes."))
    current = _schema(directory / store.DB_NAME)
    try:
        target = _candidate_schema(git("show", f"{commit}:src/desman/registry/store.py"))
    except (OSError, subprocess.SubprocessError, RuntimeError):
        target = None
    if target is not None and target < current:
        raise RuntimeError(t("The database is newer than the release schema."))
    waiting = target is None or target > current
    if check:
        if waiting and not allow_schema:
            if target is None:
                return t(
                    "Release {tag} would wait (schema unknown); needs --allow-schema.", tag=tag
                ), True
            return t(
                "Release {tag} would wait (schema {before} → {after}); needs --allow-schema.",
                tag=tag,
                before=current,
                after=target,
            ), True
        return t("Release {tag} would apply.", tag=tag), True
    if waiting and not allow_schema:
        row = _latest(directory)
        details = _details(row[1]) if row is not None else {}
        if not (
            row is not None
            and row[0] == "update_waiting"
            and details.get("tag") == tag
            and details.get("to_schema") == target
        ):
            _log(
                directory,
                "update_waiting",
                {"tag": tag, "from_schema": current, "to_schema": target},
            )
        return waiting_message(tag, unknown=target is None), not timers_down
    python = str(app / ".venv/bin/python")
    try:
        has_pip = runner([python, "-m", "pip", "--version"], cwd=app).returncode == 0
    except (OSError, subprocess.SubprocessError):
        has_pip = False
    if has_pip:
        installer = [python, "-m", "pip", "install", "-e", "."]
    elif uv := which("uv"):
        installer = [uv, "pip", "install", "--python", python, "-e", "."]
    else:
        raise RuntimeError(
            t("No installer available: install pip in the registry venv or put uv on PATH.")
        )
    step = "stop timers"
    failure: Exception | None = None
    rolled_back = False
    rollback_errors: list[dict[str, str]] = []
    backup: Path | None = None
    changed = False
    service = "desman-registry.service"
    health_command = [str(app / ".venv/bin/desman-registry"), "--dir", str(directory), "health"]
    baseline: Counter[str] = Counter()
    touched = False  # the service was stopped: a failure must start it again
    interrupted = True  # cleared when the try or its rollback handler ends normally
    try:
        _command(runner, app, ["systemctl", "--user", "stop", *TIMERS])
        # What fails already (read only) is not held against the release.
        baseline = _baseline(app, runner, health_command)
        step = "stop service"
        touched = True
        _command(
            runner, app, ["systemctl", "--user", "stop", service, "desman-registry-daily.service"]
        )
        step = "backup"
        backup = _backup(directory, now)
        step = "checkout"
        # The marker goes down only now: an interruption before this point leaves the old
        # code and database untouched, so the next start must not be quarantined.
        marker.write_text("allow-schema" if allow_schema else "no-schema", encoding="ascii")
        changed = True  # checkout may partially succeed before reporting failure
        git("checkout", "--detach", commit)
        step = "pip"
        _command(runner, app, installer)
        step = "restart"
        _command(runner, app, ["systemctl", "--user", "restart", service])
        step = "health"
        _wait_health(app, runner, sleep, health_command, baseline)
        if not allow_schema and _changed_schema(directory / store.DB_NAME, current):
            raise RuntimeError("database schema changed without consent")
        marker.unlink()
        interrupted = False
    except _RECOVERABLE as e:
        failure = e
        rolled_back = True
        service_stopped = True
        if changed:
            try:
                _command(runner, app, ["systemctl", "--user", "stop", service])
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                rollback_errors.append({"step": "stop candidate", "reason": str(e)[:500]})
                rolled_back = service_stopped = False
        if changed and service_stopped:
            try:
                git("checkout", "--detach", old)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
                rollback_errors.append({"step": "checkout", "reason": str(e)[:500]})
                rolled_back = False
            if rolled_back:
                try:
                    _command(runner, app, installer)
                except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                    # The install is editable: the old checkout's code runs anyway (e.g. PyPI
                    # unreachable). The rollback health check below decides.
                    rollback_errors.append({"step": "reinstall", "reason": str(e)[:500]})
        try:
            if (
                service_stopped
                and backup is not None
                and _changed_schema(directory / store.DB_NAME, current)
            ):
                _restore(directory, backup)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, sqlite3.Error) as e:
            rollback_errors.append({"step": "restore database", "reason": str(e)[:500]})
            rolled_back = False
        try:
            if rolled_back and touched:
                _command(runner, app, ["systemctl", "--user", "restart", service])
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            rollback_errors.append({"step": "restart", "reason": str(e)[:500]})
            rolled_back = False
        if rolled_back and touched:
            try:
                _wait_health(app, runner, sleep, health_command)
                marker.unlink(missing_ok=True)
            except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                rollback_errors.append({"step": "health", "reason": str(e)[:500]})
                rolled_back = False
        interrupted = False
    finally:
        if interrupted and touched and not marker.exists():
            # Ctrl+C or SIGTERM (SystemExit), even inside the rollback: without a marker
            # nothing was changed, so the old release must serve again.
            with suppress(OSError, subprocess.SubprocessError):
                runner(["systemctl", "--user", "start", service], cwd=app)
        try:
            # Health keeps running so monitoring sees a pending recovery; the daily writer
            # stays paused while the marker exists.
            timers = [HEALTH_TIMER] if marker.exists() else TIMERS
            _command(runner, app, ["systemctl", "--user", "start", *timers])
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            rollback_errors.append({"step": "start timers", "reason": str(e)[:500]})
            if failure is None:
                failure = e
                step = "start timers"
    if failure is not None:
        installed = step == "start timers"  # only the timers failed: the release serves
        _log(
            directory,
            "update_failed",
            {
                "step": step,
                "reason": str(failure)[:500],
                "rolled_back": rolled_back,
                "rollback_errors": rollback_errors,
                **({"installed": tag} if installed else {}),
            },
        )
        if installed:
            return t(
                "Registry updated to {tag}, but its maintenance timers did not start; the next update run retries them.",
                tag=tag,
            ), False
        return t(
            "Registry update failed at {step}; rolled back: {rollback}.",
            step=step_message(step),
            rollback=t("yes") if rolled_back else t("no"),
        ), False
    _log(
        directory,
        "update_applied",
        {"from": old, "to": tag, "backup": backup.name if backup else None},
    )
    return t("Registry updated to {tag}.", tag=tag), True


def _timers_pending(directory: Path) -> bool:
    """Whether the newest run that touched the timers left them stopped."""
    conn = sqlite3.connect((directory / store.DB_NAME).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return _timers_down(conn)
    finally:
        conn.close()


def _timers_down(conn: sqlite3.Connection) -> bool:
    rows = conn.execute(
        "SELECT action, details_json FROM registry_log WHERE action GLOB 'update_*' "
        "ORDER BY seq DESC"
    )
    for action, raw in rows:
        if action in ("update_refused", "update_waiting", "update_current"):
            continue  # these runs never stop or start the timers
        details = _details(raw)
        # rolled_back False: the run kept the marker (daily paused) or only the timers failed
        return bool(
            action == "update_failed"
            and (_timers_failed(details) or details.get("rolled_back") is False)
        )
    return False


def _timers_failed(details: dict[str, Any]) -> bool:
    errors = details.get("rollback_errors")
    return details.get("step") == "start timers" or (
        isinstance(errors, list)
        and any(isinstance(e, dict) and e.get("step") == "start timers" for e in errors)
    )


def _details(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _latest(directory: Path) -> tuple[str, object] | None:
    conn = sqlite3.connect((directory / store.DB_NAME).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT action, details_json FROM registry_log WHERE action GLOB 'update_*' "
            "AND action != 'update_timers_started' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return None if row is None else (str(row[0]), row[1])
    finally:
        conn.close()


def waiting_message(tag: str, *, unknown: bool) -> str:
    if unknown:
        return t(
            "Release {tag} waits: its database schema could not be checked; run desman-registry update --allow-schema after checking it.",
            tag=tag,
        )
    return t(
        "Release {tag} waits: it changes the database; run desman-registry update --allow-schema.",
        tag=tag,
    )


def step_message(step: str) -> str:
    return {
        "stop timers": t("stop timers"),
        "stop service": t("stop service"),
        "backup": t("backup"),
        "checkout": t("checkout"),
        "pip": t("install packages"),
        "restart": t("restart"),
        "health": t("health"),
        "start timers": t("start timers"),
    }.get(step, "?")


def health_message(code: str) -> str:
    if code == "current":
        return t("Current.")
    if code == "in progress":
        return t("A registry update is running.")
    if code == "recovery needed":
        return t("A previous registry update needs manual recovery.")
    if code.startswith("refused "):
        return t(
            "Release {tag} was refused: it has no valid registry root signature.",
            tag=code.removeprefix("refused "),
        )
    if code.startswith("waiting unknown schema "):
        return waiting_message(code.removeprefix("waiting unknown schema "), unknown=True)
    if code.startswith("waiting "):
        return waiting_message(code.removeprefix("waiting "), unknown=False)
    return t("Registry update failed at {step}.", step=step_message(code.removeprefix("failed ")))


def update_health(conn: sqlite3.Connection) -> admin.HealthCheck:
    timers_down = _timers_down(conn)
    row = conn.execute(
        "SELECT action, details_json FROM registry_log WHERE action GLOB 'update_*' "
        "AND action != 'update_timers_started' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    failed_step = _details(row[1]).get("step") if row and row[0] == "update_failed" else None
    if timers_down and failed_step in (None, "start timers"):
        # Stopped maintenance outranks a later wait or refusal: no backups, no trust list.
        # A failure at an earlier step is shown instead (its run also left the timers down).
        return admin.HealthCheck("update", "warn", "failed start timers")
    if row is None or row[0] not in WARNINGS:
        return admin.HealthCheck("update", "ok", "current")
    details = _details(row[1])
    if row[0] == "update_refused":
        message = f"refused {details.get('tag') or '?'}"
    elif row[0] == "update_waiting":
        prefix = "waiting unknown schema" if details.get("to_schema") is None else "waiting"
        message = f"{prefix} {details.get('tag') or '?'}"
    else:
        message = f"failed {details.get('step') or '?'}"
    return admin.HealthCheck("update", "warn", message)
