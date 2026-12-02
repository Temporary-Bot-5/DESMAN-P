"""Per-task workspace and the path guard every file operation goes through (B5, first part).

File names come from LLM output, so every path is hostile until checked. The old prototype
wrote `files: {"/etc/x": ...}` or `../../.bashrc` wherever it was told. Here:

- each task gets its own directory, `<root>/<task_id>`, and nothing outside it is reachable;
- a path must be relative, `/`-separated and portable: no absolute paths, drive letters,
  backslashes, `..`, `:` or control characters (`check_path`);
- symlinks are never followed, not even ones that point back inside: the sandbox (3.3) will let
  generated code create links, and a link that is harmless now can be swapped later;
- on POSIX every component is opened relative to its parent's descriptor with `O_NOFOLLOW`, so
  there is no window between checking a path and using it. Writes go to a temporary file that is
  renamed into place: a crash never leaves half a file, and a hard link is replaced, not written
  through.

Elsewhere (Windows) the same rules are checked with `lstat` before each use; that leaves a small
race, acceptable until the sandbox lands.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, Final

from desman.core import db
from desman.core.atomic import replace_file, retry_sharing

WORKSPACES_DIR: Final = "workspaces"
_TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DRIVE = re.compile(r"[A-Za-z]:")
_TMP_PREFIX: Final = ".desman-tmp-"
MAX_NAME_BYTES: Final = 255  # common file system limits, so an over-long name is the caller's
MAX_PATH_BYTES: Final = 1024  # mistake (quality), not an OSError mistaken for an outage
_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY: Final = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC: Final = getattr(os, "O_CLOEXEC", 0)
_BINARY: Final = getattr(os, "O_BINARY", 0)
_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)

# Descriptor-relative calls make the guard race-free; without them we fall back to lstat checks.
SECURE: bool = all(f in os.supports_dir_fd for f in (os.open, os.mkdir, os.rename, os.unlink))


class PathEscapeError(ValueError):
    """A path that would leave the workspace or is not allowed in it."""


def default_workspace_root() -> Path:
    """Next to the database: $DESMAN_DATA_DIR/workspaces or ~/.local/share/desman/workspaces."""
    return db.default_db_path().parent / WORKSPACES_DIR


def workspace_root_for(conn: sqlite3.Connection) -> Path:
    """Next to the database `conn` is open on; the default location for in-memory databases."""
    for _seq, name, file in conn.execute("PRAGMA database_list"):
        if name == "main" and file:
            return Path(file).parent / WORKSPACES_DIR
    return default_workspace_root()


def check_path(path: str) -> tuple[str, ...]:
    """Validate a workspace-relative path and return its components (`.` and empty dropped)."""
    if not isinstance(path, str):
        raise PathEscapeError(f"path must be a string, not {type(path).__name__}")
    try:
        path.encode()
    except UnicodeEncodeError as e:  # lone surrogates, e.g. from JSON or undecodable names
        raise PathEscapeError(f"path {path[:80]!r} cannot be encoded: {e.reason}") from e
    if any(ord(ch) < 32 or ch == "\x7f" for ch in path):
        raise PathEscapeError(f"control character in path {path!r}")
    if "\\" in path:
        raise PathEscapeError(f"backslash in path {path!r}: use '/'")
    if path.startswith("/") or _DRIVE.match(path):
        raise PathEscapeError(f"absolute path {path!r}: paths are relative to the workspace")
    parts = tuple(part for part in path.split("/") if part not in ("", "."))
    if not parts:
        raise PathEscapeError(f"empty path {path!r}")
    if len(path.encode()) > MAX_PATH_BYTES:
        raise PathEscapeError(f"path longer than {MAX_PATH_BYTES} bytes")
    for part in parts:
        if part == "..":
            raise PathEscapeError(f"'..' in path {path!r}")
        if ":" in part:
            raise PathEscapeError(f"':' in path {path!r}")
        if len(part.encode()) > MAX_NAME_BYTES:
            raise PathEscapeError(f"name longer than {MAX_NAME_BYTES} bytes in path {path[:80]!r}…")
        if part.startswith(_TMP_PREFIX):
            raise PathEscapeError(f"reserved name in path {path!r}")
    return parts


def is_work_file(path: str) -> bool:
    """Exclude runtime caches from task file inventories."""
    return not any(part in {"__pycache__", ".pytest_cache"} for part in Path(path).parts[:-1])


class Workspace:
    """The directory of one task. All file access by agents goes through it."""

    def __init__(self, root: Path, task_id: str) -> None:
        if not _TASK_ID.fullmatch(task_id):
            raise PathEscapeError(f"bad task id {task_id!r}")
        self.task_id = task_id
        self.root = root.resolve() / task_id
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise PathEscapeError(f"workspace {self.root} is not a plain directory")

    # There is deliberately no method returning an absolute path to a file: a path checked now
    # can be swapped for a symlink before the caller opens it. Use read/write/exists/files.

    def write(self, path: str, data: bytes | str, *, executable: bool = False) -> str:
        """Create or replace a file, making parent directories as needed.

        Returns the normalized relative path (as `files()` would list it)."""
        payload = data.encode() if isinstance(data, str) else data
        parts = check_path(path)
        mode = 0o700 if executable else 0o600
        if not SECURE:
            self._write_fallback(parts, payload, mode)
            return "/".join(parts)
        with self._parent(parts, create=True) as parent:
            tmp = f"{_TMP_PREFIX}{secrets.token_hex(8)}"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY
            fd = os.open(tmp, flags, mode, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                # rename() replaces the entry itself: a symlink or hard link there is not followed.
                os.rename(tmp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                with suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=parent)
                raise
        return "/".join(parts)

    def mkdir(self, path: str) -> None:
        """Create a directory and its parents without crossing symlinks."""
        parts = check_path(path)
        if not SECURE:
            self._check_no_links(parts)
            self.root.joinpath(*parts).mkdir(mode=0o700, parents=True)
            return
        with self._parent(parts, create=True) as parent:
            os.mkdir(parts[-1], 0o700, dir_fd=parent)

    def is_executable(self, path: str) -> bool:
        """Whether the owner can execute this regular, unlinked file."""
        return bool(self._file_stat(path).st_mode & stat.S_IXUSR)

    def _portable_read_target(self, path: str, parts: tuple[str, ...]) -> Path:
        self._check_no_links(parts)
        target = self.root.joinpath(*parts)
        if not target.is_file():
            raise FileNotFoundError(f"no file {path!r} in workspace")
        if target.stat().st_nlink > 1:
            raise PathEscapeError(f"{path!r} has other hard links")
        return target

    def read(self, path: str, *, limit: int = -1) -> bytes:
        if SECURE:
            with self.open_read(path) as file:
                return file.read(limit)
        target = self._portable_read_target(path, check_path(path))
        if limit < 0:
            return retry_sharing(target.read_bytes)

        def read_file() -> bytes:
            with target.open("rb") as file:
                return file.read(limit)

        return retry_sharing(read_file)

    @contextmanager
    def open_read(self, path: str) -> Iterator[BinaryIO]:
        """Open a guarded binary stream for bounded reads."""
        parts = check_path(path)
        if not SECURE:
            target = self._portable_read_target(path, parts)
            with retry_sharing(lambda: target.open("rb")) as file:
                yield file
            return
        with self._parent(parts, create=False) as parent:
            # O_NONBLOCK: a FIFO planted under this name must not hang the open.
            flags = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | _NONBLOCK
            fd = _open(parts[-1], flags, parent, path)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise PathEscapeError(f"{path!r} is not a regular file")
                # A hard link is the file itself, wherever its other names are: generated
                # code could have linked one from outside the workspace.
                if info.st_nlink > 1:
                    raise PathEscapeError(f"{path!r} has other hard links")
                yield f

    def size(self, path: str) -> int:
        """Size of a regular, unlinked file without reading its contents."""
        return self._file_stat(path).st_size

    def mtime(self, path: str) -> float:
        """Modification time of a regular, unlinked file."""
        return self._file_stat(path).st_mtime

    def _file_stat(self, path: str) -> os.stat_result:
        parts = check_path(path)
        if not SECURE:
            self._check_no_links(parts)
            info = self.root.joinpath(*parts).lstat()
        else:
            with self._parent(parts, create=False) as parent:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise PathEscapeError(f"{path!r} is not a regular, unlinked file")
        return info

    def read_text(self, path: str) -> str:
        return self.read(path).decode()

    def exists(self, path: str) -> bool:
        """True for a regular file reachable without crossing a symlink."""
        try:
            parts = check_path(path)
            if not SECURE:
                self._check_no_links(parts)
                mode = self.root.joinpath(*parts).lstat().st_mode
            else:
                with self._parent(parts, create=False) as parent:
                    mode = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False).st_mode
        except (PathEscapeError, OSError):
            return False
        return stat.S_ISREG(mode)

    def scan(self, max_files: int, max_bytes: int) -> tuple[list[tuple[str, bytes]], bool]:
        """Every regular file's bytes, for code that checks what the workspace holds (never
        for a model): hard-linked files and names `files()` refuses included, since generated
        code can make them to hide a file; symlinks never followed, pipes never waited on.
        Also whether that is all of it (False past `max_files` files or `max_bytes` bytes, or
        when a file or directory could not be read)."""
        found: list[tuple[str, bytes]] = []
        if self.root.is_symlink() or not self.root.is_dir():
            return found, True
        total = 0
        unread: list[OSError] = []
        for dirpath, _dirnames, filenames in os.walk(
            self.root, onerror=unread.append, followlinks=False
        ):
            base = Path(dirpath)
            relative = base.relative_to(self.root).as_posix()
            prefix = "" if relative == "." else relative + "/"
            for name in filenames:
                if len(found) >= max_files:
                    return found, False
                try:
                    data = _read_regular(base / name, max_bytes - total + 1)
                except FileNotFoundError:
                    continue  # gone meanwhile
                except OSError:
                    return found, False  # e.g. made unreadable: it may hide anything
                if data is None:
                    continue
                total += len(data)
                if total > max_bytes:
                    return found, False
                found.append((prefix + name, data))
        return found, not unread

    def files(self, *, on_skip: Callable[[str], None] | None = None) -> list[str]:
        """Regular files in the workspace, as sorted `/`-separated relative paths.

        Names the guard would refuse (generated code can create any name) and files with other
        hard links are left out, so everything listed can be read back."""
        return sorted(self.iter_files(on_skip=on_skip))

    def iter_files(
        self,
        *,
        on_skip: Callable[[str], None] | None = None,
        on_directory: Callable[[str], None] | None = None,
    ) -> Iterator[str]:
        """Yield guarded regular files in traversal order."""
        if self.root.is_symlink():  # os.walk would follow the top directory
            return
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            base = Path(dirpath)  # followlinks=False: linked directories are not entered
            if on_directory is not None and base != self.root:
                relative = base.relative_to(self.root).as_posix()
                try:
                    check_path(relative)
                    if not stat.S_ISDIR(base.lstat().st_mode):
                        raise PathEscapeError(f"{relative!r} is not a directory")
                except (FileNotFoundError, PermissionError, PathEscapeError):
                    if on_skip is not None:
                        on_skip(relative)
                    dirnames.clear()
                    continue
                on_directory(relative)
            if on_skip is not None:
                # followlinks=False never enters a linked directory: say it was left out.
                for name in list(dirnames):
                    if (base / name).is_symlink():
                        dirnames.remove(name)
                        on_skip((base / name).relative_to(self.root).as_posix())
            for name in filenames:
                full = base / name
                if name.startswith(_TMP_PREFIX):
                    continue
                relative = full.relative_to(self.root).as_posix()
                try:
                    check_path(relative)
                    info = full.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                        raise PathEscapeError(f"{relative!r} is not a regular, unlinked file")
                except (OSError, PathEscapeError) as error:
                    if on_skip is not None:
                        if isinstance(error, OSError) and not isinstance(
                            error, (FileNotFoundError, PermissionError)
                        ):
                            raise
                        on_skip(relative)
                    continue
                yield relative

    @contextmanager
    def _parent(self, parts: tuple[str, ...], *, create: bool) -> Iterator[int]:
        """Descriptor of the directory holding `parts[-1]`, walked without following links."""
        dir_flags = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC
        fd = _open(str(self.root), dir_flags, None, ".")  # the task directory may be swapped too
        try:
            for i, part in enumerate(parts[:-1]):
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=fd)
                child = _open(part, dir_flags, fd, "/".join(parts[: i + 1]))
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def _check_no_links(self, parts: tuple[str, ...]) -> None:
        if self.root.is_symlink():
            raise PathEscapeError(f"symlink in path '.': workspace {self.root} was replaced")
        current = self.root
        for i, part in enumerate(parts):
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                return  # nothing below a missing component can be a link
            if stat.S_ISLNK(mode):
                raise PathEscapeError(f"symlink in path {'/'.join(parts[: i + 1])!r}")
            if i < len(parts) - 1 and not stat.S_ISDIR(mode):
                raise NotADirectoryError(f"{'/'.join(parts[: i + 1])!r} is not a directory")

    def _write_fallback(self, parts: tuple[str, ...], payload: bytes, mode: int) -> None:
        self._check_no_links(parts)
        target = self.root.joinpath(*parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_no_links(parts)  # again, now that the parents exist
        tmp = target.parent / f"{_TMP_PREFIX}{secrets.token_hex(8)}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, mode)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            replace_file(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


def _open(name: str, flags: int, dir_fd: int | None, shown: str) -> int:
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as e:
        # O_NOFOLLOW on a link gives ELOOP; O_DIRECTORY on a link to a directory gives ENOTDIR.
        if _is_link(name, dir_fd):
            raise PathEscapeError(f"symlink in path {shown!r}") from e
        raise


def _is_link(name: str, dir_fd: int | None) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _read_regular(path: Path, limit: int) -> bytes | None:
    """At most `limit` bytes of a regular file; None for a symlink, pipe, device or socket."""
    if path.is_symlink():
        return None
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as file:
            return file.read(limit)
    finally:
        os.close(fd)
