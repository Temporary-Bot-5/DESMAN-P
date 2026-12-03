"""Requests to copy a workspace file or create a folder after the person confirms."""

from __future__ import annotations

import errno
import json
import ntpath
import os
import re
import shutil
import sqlite3
import stat
import sys
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from hashlib import file_digest, sha256
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, BinaryIO, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

import desman
from desman.config import default_config_path, home_config_dir, project_root
from desman.core import db, diag, filelock, operator
from desman.core.models import Origin
from desman.core.states import TaskStatus
from desman.core.workspace import PathEscapeError, Workspace, workspace_root_for
from desman.i18n import t

if TYPE_CHECKING:
    from desman.core.store import Store

Operation = Literal["make_folder", "place_file"]
State = Literal["applied", "failed", "refused", "declined"]
Reason = Literal[
    "exists",
    "link",
    "not_folder",
    "outside_home",
    "hidden",
    "desman_dir",
    "source_changed",
    "source_missing",
    "source_invalid",
    "bad_name",
    "io_error",
    "destination_changed",
    "superseded",
]
PERMANENT_REFUSALS = frozenset(
    {"bad_name", "outside_home", "hidden", "desman_dir", "link", "source_changed"}
)
RETRYABLE_FAILURES = frozenset(
    {"exists", "not_folder", "destination_changed", "io_error", "source_missing"}
)
TOOLS = ("make_folder", "place_file")
REQUESTED = "handover_requested"
KNOWN = {
    "Desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
    "Documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "Downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "Pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
    "Music": "4BD8D571-6D19-48D3-BE97-422220080E43",
    "Videos": "18989B1D-99B5-455B-841C-AB7C74E4DDFC",
}
BLOCKED = {
    "appdata",
    "library",
    "start menu",
    "startup",
    "powershell",
    "windowspowershell",
    "site-packages",
    "dist-packages",
}
BLOCKED_NAMES = {"sitecustomize.py", "usercustomize.py"}
PACKAGE_DIR = Path(desman.__file__).resolve().parent
BINARY = getattr(os, "O_BINARY", 0)
LINK_TAGS = {
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
}
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class Refused(ValueError):
    """The requested path cannot be used."""

    def __init__(self, code: Reason) -> None:
        super().__init__(code)
        self.code = code


class Request(BaseModel):
    model_config = ConfigDict(frozen=True)

    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    op: Operation
    path: str
    source: str | None = None
    size: int | None = None
    sha256: str | None = None


class Pending(Request):
    task_id: str
    resolved: str | None = None
    refusal: Reason | None = None
    last_failure: Reason | None = None


class Decision(Pending):
    state: State
    reason: Reason | None = None


def reason_text(reason: Reason | None) -> str:
    return (
        {
            "exists": t("The destination already exists."),
            "link": t("The path goes through a symbolic link or junction."),
            "not_folder": t("A parent of the destination is not a folder."),
            "outside_home": t("The destination must be inside your home folder."),
            "hidden": t("Hidden folders, system folders and traversal are forbidden."),
            "desman_dir": t("The destination is in a DESMAN directory."),
            "source_changed": t("The workspace source changed."),
            "source_missing": t("The workspace source is missing."),
            "source_invalid": t(
                "The workspace source must be a readable regular file without links."
            ),
            "bad_name": t("The handover path has an invalid name."),
            "io_error": t("A file operation failed."),
            "destination_changed": t("The destination changed after confirmation."),
            "superseded": t("A newer handover to the same destination was decided."),
        }.get(reason, "")
        if reason is not None
        else ""
    )


def _linux_folder(home: Path, name: str) -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if not config.is_absolute():
        config = home / ".config"
    key = "XDG_DOWNLOAD_DIR" if name == "Downloads" else f"XDG_{name.upper()}_DIR"
    try:
        lines = (config / "user-dirs.dirs").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return home / name
    for line in reversed(lines):
        match = re.fullmatch(r"\s*" + key + r'="((?:[^"\\]|\\.)*)"\s*(?:#.*)?', line)
        if match:
            value = match[1]
            if value == "$HOME" or value.startswith("$HOME/"):
                value = str(home) + value[5:]
            elif not value.startswith("/"):
                continue
            return Path(re.sub(r'\\(["\\`$])', r"\1", value))
    return home / name


def _windows_folder(home: Path, name: str) -> Path:
    if sys.platform == "win32":
        import ctypes
        from uuid import UUID

        guid = (ctypes.c_ubyte * 16).from_buffer_copy(UUID(KNOWN[name]).bytes_le)
        value = ctypes.c_wchar_p()
        try:
            status = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(guid), 0x4000, None, ctypes.byref(value)
            )
            if status == 0 and value.value:
                return Path(value.value)
        except (AttributeError, OSError):
            pass
        finally:
            if value:
                ctypes.windll.ole32.CoTaskMemFree(value)
    return home / name


def _folder(home: Path, name: str) -> Path:
    if sys.platform == "win32":
        return _windows_folder(home, name)
    if sys.platform.startswith("linux"):
        return _linux_folder(home, name)
    if sys.platform == "darwin" and name == "Videos":
        return home / "Movies"
    return home / name


def _reject_link(info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in LINK_TAGS:
        raise Refused("link")


def _lstat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _reject_link(info)
    return info


def _check_destination(
    target: Path, op: Operation, home: Path, *, allow_file: bool = False, as_parent: bool = False
) -> None:
    if target == home:
        return
    parents = target.relative_to(home).parts[:-1]
    for depth in range(1, len(parents) + 1):
        parent = home.joinpath(*parents[:depth])
        info = _lstat(parent)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise Refused("not_folder")
    info = _lstat(target)
    if info is not None and not (
        stat.S_ISREG(info.st_mode)
        and op == "place_file"
        and allow_file
        or stat.S_ISDIR(info.st_mode)
        and op == "make_folder"
    ):
        raise Refused("not_folder" if as_parent else "exists")


def _within(path: Path, directory: Path) -> bool:
    if sys.platform == "darwin":
        # The default macOS volume treats case and Unicode normalization variants alike.
        root = tuple(unicodedata.normalize("NFC", part).casefold() for part in directory.parts)
        prefix = path.parts[: len(root)]
        return tuple(unicodedata.normalize("NFC", part).casefold() for part in prefix) == root
    return path.is_relative_to(directory)


def _windows_reserved(part: str) -> bool:
    isreserved = getattr(os.path, "isreserved", None) or getattr(ntpath, "isreserved", None)
    if isreserved is not None:
        return bool(isreserved(part))
    return PureWindowsPath(part).is_reserved()


def _destination(path: str, home: Path) -> Path:
    """Expand aliases and validate names without inspecting the destination."""
    raw = path.removesuffix("/").split("/")
    if len(raw) < 2 or raw[0] not in {"~", *KNOWN} or any(not part for part in raw[1:]):
        raise Refused("bad_name")
    if raw[0] == "~" and raw[1] in KNOWN:
        raw = raw[1:]
        if len(raw) == 1:
            raise Refused("bad_name")
    base = home if raw[0] == "~" else _folder(home, raw[0])
    target = base.joinpath(*raw[1:])
    if not base.is_absolute() or target == home or not target.is_relative_to(home):
        raise Refused("outside_home")
    _check_length(target)
    parts = (*base.relative_to(home).parts, *raw[1:])
    name = parts[-1].casefold()
    if name in BLOCKED_NAMES or name.endswith(".pth"):
        raise Refused("hidden")
    for part in parts:
        if part.startswith(".") or part.casefold() in BLOCKED:
            raise Refused("hidden")
        if any(c in part for c in "\\:") or any(ord(c) < 32 or ord(c) == 127 for c in part):
            raise Refused("bad_name")
        if sys.platform == "win32" and (
            part.endswith((" ", "."))
            or re.match(r"(?i)^[^.]{1,6}~[0-9]+(?:\.|$)", part) is not None
            or _windows_reserved(part)
            or any(c in part for c in '<>"|?*')
        ):
            raise Refused("bad_name")
    return target


def _check_length(target: Path) -> None:
    try:
        if len(str(target)) > 1024 or any(
            len(part.encode("utf-8")) > 255 for part in target.parts[1:]
        ):
            raise Refused("bad_name")
    except UnicodeEncodeError as e:
        raise Refused("bad_name") from e


def _check_protected(
    target: Path, extra_data: Path | None, *, resolved: Path | None = None
) -> None:
    protected = (
        db.data_dir(),
        default_config_path().parent,
        home_config_dir(),
        project_root(),
        PACKAGE_DIR,
        extra_data,
    )
    for directory in protected:
        if directory is not None and (
            _within(target, Path(os.path.abspath(directory)))
            or (resolved is not None and _within(resolved, directory.resolve()))
        ):
            raise Refused("desman_dir")


def _target(path: str) -> tuple[Path, Path, Path]:
    home = Path.home()
    alias_target = _destination(path, home)
    real_home = home.resolve()
    target = real_home / alias_target.relative_to(home)
    _check_length(target)
    return alias_target, target, real_home


def resolve(
    path: str, op: Operation, *, extra_data: Path | None = None, allow_file: bool = False
) -> Path:
    """Check below home and return the destination for the person's confirmation."""
    alias_target, target, home = _target(path)
    _check_destination(target, op, home, allow_file=allow_file)
    _check_protected(alias_target, extra_data, resolved=target.resolve())
    return target


@contextmanager
def _source(root: Path, task_id: str, path: str | None) -> Iterator[BinaryIO]:
    if path is None:
        raise Refused("source_changed")
    with ExitStack() as stack:
        try:
            if not (root / task_id).is_dir():
                raise Refused("source_missing")
            source = stack.enter_context(Workspace(root, task_id).open_read(path))
        except (FileNotFoundError, NotADirectoryError) as e:
            raise Refused("source_missing") from e
        except PathEscapeError as e:
            raise Refused("source_changed") from e
        yield source


def _source_fingerprint(
    source: BinaryIO, expected: Request | None = None, *, copy_to: BinaryIO | None = None
) -> tuple[int, str]:
    if expected is not None and os.fstat(source.fileno()).st_size != expected.size:
        raise Refused("source_changed")
    size = 0
    digest = sha256()
    for chunk in iter(lambda: source.read(64 * 1024), b""):
        size += len(chunk)
        if expected is not None and expected.size is not None and size > expected.size:
            raise Refused("source_changed")
        digest.update(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    fingerprint = (size, digest.hexdigest())
    if expected is not None and fingerprint != (expected.size, expected.sha256):
        raise Refused("source_changed")
    return fingerprint


def source_matches(root: Path, task_id: str, request: Request) -> bool:
    """Check the current source against the fingerprint recorded by place_file."""
    try:
        with _source(root, task_id, request.source) as source:
            _source_fingerprint(source, request)
    except (OSError, Refused):
        return False
    return True


def _existing_copy(name: str, parent: int | None, size: int, digest: str) -> bool:
    """Check a potential prior publication without following a destination link."""
    flags = os.O_RDONLY | BINARY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        if parent is None:
            info = _lstat(Path(name))
        else:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            _reject_link(info)
        if info is None:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise Refused("exists")
        fd = os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != size
            or file_digest(file, "sha256").hexdigest() != digest
        ):
            raise Refused("exists")
    return True


def prepare(store: Store, requests: list[Pending]) -> list[Pending]:
    """Bind the confirmation window to the paths and source contents it shows."""
    root = workspace_root_for(store.conn)
    prepared = []
    for item in requests:
        resolved = size = digest = None
        refusal: Reason | None = None
        try:
            alias_target, target, home = _target(item.path)
            resolved = str(target)
            if item.op == "place_file":
                with _source(root, item.task_id, item.source) as source:
                    size, digest = _source_fingerprint(source, item)
            _check_destination(target, item.op, home, allow_file=True)
            _check_protected(alias_target, root.parent, resolved=target.resolve())
            if size is not None and digest is not None:
                try:
                    with _parent(target, create=False) as parent:
                        name = target.name if parent is not None else resolved
                        _existing_copy(name, parent, size, digest)
                except FileNotFoundError:
                    pass
        except Refused as e:
            refusal = e.code
        except OSError as e:
            refusal = _write_error(e, item.op)
        except RuntimeError:
            refusal = "io_error"
        prepared.append(
            item.model_copy(
                update={"resolved": resolved, "refusal": refusal, "size": size, "sha256": digest}
            )
        )
    return prepared


def request(op: Operation, path: str, workspace: Workspace, source: str | None = None) -> Request:
    target = _destination(path, Path.home())
    _check_protected(target, workspace.root.parent.parent)
    size = digest = None
    try:
        if source is not None:
            with workspace.open_read(source) as file:
                size, digest = _source_fingerprint(file)
    except FileNotFoundError as e:
        # Windows reports a folder opened as a file this way too.
        if source is not None and (workspace.root / source).is_dir():
            raise Refused("source_invalid") from e
        raise Refused("source_missing") from e
    except (PathEscapeError, OSError) as e:
        raise Refused("source_invalid") from e
    return Request(
        request_id=uuid4().hex,
        op=op,
        path=path,
        source=source,
        size=size,
        sha256=digest,
    )


def _pending_groups(store: Store, task_id: str) -> dict[tuple[str, Path], list[Pending]]:
    """Only live, successful effects of a submitted execution count."""
    with db.read_snapshot(store.conn):
        if (
            store.task_status(task_id) is not TaskStatus.DONE
            or store.origin(task_id) is Origin.NETWORK
        ):
            return {}
        order = {
            key: seq
            for seq, key in store.conn.execute(
                "SELECT seq, json_extract(details_json, '$.request_id') FROM audit_log "
                "WHERE task_id = ? AND action = ?",
                (task_id, REQUESTED),
            )
        }
        if not order:
            return {}
        rows: list[sqlite3.Row] = []
        for sub in store.list_subtasks(task_id):
            execution = store.accepted_execution(sub)
            if execution is not None:
                rows.extend(
                    row
                    for number in store.handover_executions(sub.id, execution)
                    for row in store.effects(sub.id, number)
                    if row["tool"] in TOOLS and row["state"] == "done"
                )
        decided = {
            row[0]
            for row in store.conn.execute(
                "SELECT request_key FROM handovers WHERE task_id = ?", (task_id,)
            )
        }
        accepted = []
        for row in rows:
            try:
                result = json.loads(row["result_json"])
                ok = result["ok"]
                if not isinstance(ok, bool):
                    raise TypeError("Invalid handover result flag")
                if not ok:
                    continue
                item = Request.model_validate(result["output"])
                if item.op != row["tool"] or (
                    item.op == "place_file"
                    and (item.source is None or item.size is None or item.sha256 is None)
                ):
                    raise TypeError("Invalid handover request")
            except (ValidationError, KeyError, TypeError, json.JSONDecodeError):
                diag.event("invalid_handover_result")
                continue
            if item.request_id in order and item.request_id not in decided:
                accepted.append(item)
        found: dict[tuple[str, Path], list[Pending]] = {}
        home = None
        with suppress(RuntimeError):
            home = Path.home()
        for item in sorted(accepted, key=lambda item: order[item.request_id]):
            try:
                destination = _destination(item.path, home) if home is not None else Path(item.path)
            except Refused:
                destination = Path(item.path)
            key = (item.op, destination)
            group = found.pop(key, [])
            group.append(Pending(**item.model_dump(), task_id=task_id))
            found[key] = group
        return found


def pending(store: Store, task_id: str) -> list[Pending]:
    with db.read_snapshot(store.conn):
        pending_items = []
        for group in _pending_groups(store, task_id).values():
            item = group[-1]
            last = store.conn.execute(
                "SELECT json_extract(details_json, '$.reason') FROM operator_log "
                "WHERE handover_request_key = ? AND action = 'handover_decided' "
                "ORDER BY seq DESC LIMIT 1",
                (item.request_id,),
            ).fetchone()
            if last is not None and last[0] in RETRYABLE_FAILURES:
                item = item.model_copy(update={"last_failure": last[0]})
            pending_items.append(item)
        return pending_items


def _open_directory(name: str, parent: int) -> int:
    try:
        return os.open(name, DIR_FLAGS, dir_fd=parent)
    except NotADirectoryError as e:
        # O_DIRECTORY with O_NOFOLLOW can report ENOTDIR for a symlink.
        with suppress(FileNotFoundError):
            _reject_link(os.stat(name, dir_fd=parent, follow_symlinks=False))
        raise Refused("not_folder") from e


@contextmanager
def _parent(target: Path, *, create: bool = True) -> Iterator[int | None]:
    home = Path.home().resolve()
    if not target.is_relative_to(home) or target == home:
        raise Refused("destination_changed")
    parts = target.relative_to(home).parts[:-1]
    if {os.open, os.mkdir, os.link, os.unlink, os.stat} <= os.supports_dir_fd:
        fd = os.open(home, DIR_FLAGS)
        try:
            for name in parts:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(name, dir_fd=fd)
                child = _open_directory(name, fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)
    else:
        current = home
        for part in parts:
            current /= part
            _check_destination(current, "make_folder", home, as_parent=True)
            if create:
                with suppress(FileExistsError):
                    current.mkdir()
                _check_destination(current, "make_folder", home, as_parent=True)
        yield None


def _remove_temp(temp: str, parent: int | None) -> None:
    with suppress(FileNotFoundError):
        info = os.stat(temp, dir_fd=parent, follow_symlinks=False)
        _reject_link(info)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("exists")
        os.unlink(temp, dir_fd=parent)


def _write(target: Path, source: BinaryIO | None, request: Request) -> None:
    with _parent(target) as parent:
        name = target.name if parent is not None else str(target)
        if parent is None:
            _check_destination(target.parent, "make_folder", Path.home().resolve())
        if source is None:
            try:
                os.mkdir(name, dir_fd=parent)
            except FileExistsError:
                if parent is None:
                    _check_destination(target, "make_folder", Path.home().resolve())
                else:
                    try:
                        os.close(_open_directory(name, parent))
                    except Refused as e:
                        if e.code == "not_folder":
                            raise Refused("exists") from e
                        raise
            return
        temp_name = f".desman-handover-{request.request_id}.part"
        temp = temp_name if parent is not None else str(target.with_name(temp_name))
        _remove_temp(temp, parent)
        assert request.size is not None and request.sha256 is not None
        if _existing_copy(name, parent, request.size, request.sha256):
            return
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | BINARY
        fd = os.open(temp, flags, 0o644, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as file:
                _source_fingerprint(source, request, copy_to=file)
                file.flush()
                os.fsync(file.fileno())
            try:
                _publish(temp, name, parent)
            except FileExistsError:
                if not _existing_copy(name, parent, request.size, request.sha256):
                    raise Refused("exists") from None
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)


def _publish(temp: str, name: str, parent: int | None) -> None:
    try:
        if parent is None:
            os.link(temp, name)
        else:
            os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    except OSError as e:
        # Windows filesystems can report ERROR_INVALID_FUNCTION or ERROR_NOT_SUPPORTED.
        unsupported = e.errno in {
            errno.EPERM,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EXDEV,
            errno.EMLINK,
            errno.ENOSYS,
        } or getattr(e, "winerror", None) in {1, 50}
        if not unsupported:
            raise
        if sys.platform == "win32":
            # Windows rename fails if the destination exists.
            os.rename(temp, name)
            return
        src = os.open(temp, os.O_RDONLY | BINARY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
        with os.fdopen(src, "rb") as source:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | BINARY
            fd = os.open(name, flags, 0o644, dir_fd=parent)
            with os.fdopen(fd, "wb") as target:
                try:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
                except BaseException:
                    with suppress(OSError):
                        created = os.fstat(target.fileno())
                        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if os.path.samestat(created, current):
                            os.unlink(name, dir_fd=parent)
                    raise
        os.unlink(temp, dir_fd=parent)


def _write_error(error: OSError, op: Operation) -> Reason:
    if error.errno == errno.ELOOP or getattr(error, "winerror", None) in {681, 1921, 4395}:
        return "link"
    if error.errno == errno.ENOTDIR and op == "make_folder":
        return "not_folder"
    return "io_error"


def _apply(root: Path, item: Pending, original: Request) -> tuple[State, Reason | None]:
    if item.refusal in PERMANENT_REFUSALS:
        return "refused", item.refusal
    try:
        with (
            _source(root, item.task_id, item.source) if item.op == "place_file" else nullcontext()
        ) as source:
            if source is not None:
                fingerprint = _source_fingerprint(source, original)
                if (item.refusal is None or item.sha256 is not None) and fingerprint != (
                    item.size,
                    item.sha256,
                ):
                    raise Refused("source_changed")
                source.seek(0)
            if item.refusal is not None:
                raise Refused(item.refusal)
            target = resolve(item.path, item.op, extra_data=root.parent, allow_file=True)
            if str(target) != item.resolved:
                raise Refused("destination_changed")
            _write(target, source, original)
    except OSError as e:
        code = _write_error(e, item.op)
        return ("refused" if code in PERMANENT_REFUSALS else "failed"), code
    except Refused as e:
        state: State = "failed" if e.code in RETRYABLE_FAILURES else "refused"
        return state, e.code
    except RuntimeError:
        return "failed", "io_error"
    return "applied", None


def decide(
    store: Store,
    requests: list[Pending],
    *,
    apply: bool,
    session_id: str | None = None,
    allowed: bool | Callable[[], bool] = False,
) -> list[Decision]:
    if not requests or (apply and not allowed):
        return []
    task_id = requests[0].task_id
    results = []
    root = workspace_root_for(store.conn)
    root.mkdir(parents=True, exist_ok=True)
    # Serialize handovers independently of SQLite so filesystem work never holds its write lock.
    with (root / ".handover.lock").open("a+b") as lock:
        filelock.lock(lock.fileno())
        try:
            if apply and callable(allowed) and not allowed():
                return []
            current = {
                group[-1].request_id: group for group in _pending_groups(store, task_id).values()
            }
            temporary = store.task_session_is_temporary(task_id)
            for item in requests:
                group = current.pop(item.request_id, None)
                if group is None:
                    continue
                original = group[-1]
                if (item.task_id, item.op, item.path, item.source) != (
                    original.task_id,
                    original.op,
                    original.path,
                    original.source,
                ):
                    continue
                if apply and item.resolved is None and item.refusal is None:
                    [item] = prepare(store, [item])
                elif apply and item.refusal is not None and item.refusal not in PERMANENT_REFUSALS:
                    # The window warned of something the person may have fixed since: look again.
                    [fresh] = prepare(store, [original])
                    if item.resolved is not None and fresh.resolved not in (None, item.resolved):
                        fresh = fresh.model_copy(update={"refusal": "destination_changed"})
                    item = fresh
                state: State
                if not apply and item.refusal in PERMANENT_REFUSALS:
                    state, reason = "refused", item.refusal  # code refused it, not the person
                elif not apply:
                    state, reason = "declined", None
                else:
                    state, reason = _apply(root, item, original)
                result = Decision(**item.model_dump(), state=state, reason=reason)
                decisions = [result]
                with db.transaction(store.conn):
                    if reason is None or reason in PERMANENT_REFUSALS:
                        inserted = store.conn.execute(
                            "INSERT INTO handovers (task_id, request_key, op, path, resolved, "
                            "state, reason, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT (task_id, request_key) DO NOTHING",
                            (
                                task_id,
                                item.request_id,
                                item.op,
                                item.path,
                                result.resolved,
                                state,
                                reason,
                                db.to_iso(store.clock()),
                            ),
                        )
                        if not inserted.rowcount:
                            continue
                        for earlier in group[:-1]:
                            # Migration 54 requires NULL here for declines. The operator
                            # journal records the reason alongside the durable decision.
                            store.conn.execute(
                                "INSERT INTO handovers (task_id, request_key, op, path, "
                                "state, decided_at) VALUES (?, ?, ?, ?, 'declined', ?)",
                                (
                                    task_id,
                                    earlier.request_id,
                                    earlier.op,
                                    earlier.path,
                                    db.to_iso(store.clock()),
                                ),
                            )
                            decisions.append(
                                Decision(
                                    **earlier.model_dump(), state="declined", reason="superseded"
                                )
                            )
                    for decision in decisions:
                        details = decision_details(decision)
                        details.pop("resolved")
                        operator.write(
                            store.conn,
                            "handover_decided",
                            decision.model_dump(include={"op", "state", "reason"})
                            if temporary
                            else details,
                            session_id=session_id,
                            handover_request_key=decision.request_id,
                        )
                results.extend(decisions)
                if not temporary:
                    for decision in decisions:
                        details = decision_details(decision)
                        details.pop("resolved")
                        diag.event("handover_decided", **details)
        finally:
            filelock.unlock(lock.fileno())
    return results


def decision_details(result: Decision) -> dict[str, str | None]:
    return result.model_dump(include={"task_id", "op", "path", "resolved", "state", "reason"})
