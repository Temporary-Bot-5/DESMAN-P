"""Tasks on DESMAN's own code (ROADMAP SC.1, ADR 0025).

A self-change task works on a copy of DESMAN's source in its workspace: code exports the
checkout's commit (`git archive`, so no `.git` reaches the agent: a planted hook or config would
run later in the person's own git) into `repo/`, and records that commit with the task
(`Store.self_base`). The executor reads and edits the copy with the ordinary file tools and
`search_code` / `outline`, and runs DESMAN's own checks on it with `check_desman`: ruff, mypy
and pytest under bubblewrap, with the Python DESMAN runs on mounted read-only.

What the work changed is never the model's word: when it hands in a result, code compares the
copy with the exported commit (`change`), builds the diff with git, and refuses a change that
touches what an agent may never change: a protected file or the list of them (as the exported
commit's `protected.toml` names them), `policy.toml`, a migration already in `db.MIGRATIONS`,
files outside `src/`, `tests/` and `docs/`, or a file that is not UTF-8 text. A refusal is a
failed attempt with the reason as feedback; an accepted change is put into the result by code
(`desman_change`) and written to `change.diff` beside the copy, for the person to read.

Nothing here applies a change to the person's DESMAN: that is `proposals apply` (SC.2), only by
the person's command. Protected: what an agent may change is not the agent's to decide.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from desman.core.coordinator import SELF_FOLDER, SelfChanges, SelfCheck
from desman.core.models import Kind, Priority, SubtaskSpec, TaskSpec
from desman.core.policy import Permission
from desman.core.sandbox import SANDBOX_PATH, Limits, Sandbox, SandboxUnavailable
from desman.core.tools import OUTLINE, SEARCH_CODE, SELF_CHECK_TOOL, Registry, Tool, ToolError
from desman.core.workspace import Workspace, check_path

FOLDER: Final = SELF_FOLDER
"""Where the copy is in the task's workspace (`task_files.COPY_FOLDER` leaves it out of lists)."""
DIFF_FILE: Final = "change.diff"
"""Where the accepted change is written for the person (beside the copy, not in it)."""
EXPORTED: Final = ("src", "tests", "docs", "pyproject.toml", "AGENTS.md")
"""What of the checkout is copied: the code, its tests and documents, its settings and rules."""
AREAS: Final = ("src/", "tests/", "docs/")
"""Where a change may be."""
ALWAYS_REFUSED: Final = frozenset({"src/desman/protected.toml", "src/desman/policy.toml"})
CACHES: Final = frozenset({"__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache"})
"""Folders a check may leave in the copy: never part of a change."""
MIGRATIONS_FILE: Final = "src/desman/core/db.py"
MAX_DIFF_CHARS: Final = 60_000
"""A larger change is refused: the person has to be able to read it."""
GIT_TIMEOUT: Final = 120.0
CHECK_OUTPUT_CHARS: Final = 6_000
"""How much of a check's output the model sees (its end: where the failures are summed up)."""
MAX_CHECK_SECONDS: Final = 900
SELF_GOAL_NOTE: Final = (
    "This is a change to DESMAN's own source code. {folder}/ in the workspace holds a copy of "
    "DESMAN at commit {commit}: edit the files there (paths like {folder}/src/desman/cli.py). "
    "Find your way with search_code (text in the files and in their paths) and outline; read "
    "code with read_file and start_line; change it with edit_file; create a new file with "
    "write_file. The project's rules (details: search {folder}/AGENTS.md): Python 3.11+, type "
    "hints, mypy --strict; tests in {folder}/tests/ with every change; every human-facing "
    "string through i18n t() with a translation in each catalog of "
    "{folder}/src/desman/locales/; a new CLI command also gets an entry in commands.CATALOG. "
    "Run check_desman (ruff, format, mypy on the changed files, pytest on their tests) until "
    "it passes. Never change protected files (src/desman/protected.toml lists them), "
    "src/desman/policy.toml or an existing migration in db.MIGRATIONS: such a change is "
    "refused. Then hand in a short summary of what you changed and the checks you ran."
)


class SelfCodeError(Exception):
    """The copy cannot be made or compared: the machine's or the checkout's problem."""


# ── The copy ─────────────────────────────────────────────────────────────────


def _git(where: Path, *args: str) -> bytes:
    """git without the person's or the system's configuration, hooks or prompts."""
    env = {
        "PATH": os.environ.get("PATH", SANDBOX_PATH),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
    }
    try:
        done = subprocess.run(
            [
                "git",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(where),
                *args,
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SelfCodeError(f"git {args[0]}: {e}") from e
    # `diff --no-index` answers 1 when the trees differ.
    if done.returncode != 0 and not (args[0] == "diff" and done.returncode == 1):
        detail = done.stderr.decode("utf-8", "replace").strip() or str(done.returncode)
        raise SelfCodeError(f"git {args[0]}: {detail}")
    return done.stdout


def checkout() -> Path:
    """The git checkout DESMAN runs from; SelfCodeError when it does not run from one."""
    package = Path(__file__).resolve().parent
    try:
        root = Path(_git(package, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except SelfCodeError as e:
        raise SelfCodeError(f"DESMAN does not run from a git checkout: {e}") from e
    if (root / "src" / "desman").resolve() != package:
        raise SelfCodeError(f"DESMAN does not run from the checkout at {root}")
    return root


def head(repo: Path) -> str:
    return _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def snapshot(repo: Path, commit: str) -> dict[str, bytes]:
    """The exported files of `commit`, by path: regular files only (no links)."""
    data = _git(repo, "archive", "--format=tar", commit, "--", *_present(repo, commit))
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is not None:
                files[member.name] = extracted.read()
    return files


def _present(repo: Path, commit: str) -> list[str]:
    listed = _git(repo, "ls-tree", "--name-only", commit).decode().split("\n")
    return [name for name in EXPORTED if name in listed]


def export(repo: Path, workspace: Workspace, commit: str) -> int:
    """Write `commit`'s exported files into `repo/` of the workspace; how many. SelfCodeError
    when they cannot be written (what was written is removed)."""
    return write_copy(snapshot(repo, commit), workspace)


def write_copy(files: dict[str, bytes], workspace: Workspace) -> int:
    """Write `files` (by path in the copy) into `repo/` of the workspace, as `export` does."""
    try:
        for path, data in files.items():
            workspace.write(f"{FOLDER}/{path}", data)
    except (OSError, ValueError) as e:
        with contextlib.suppress(OSError):
            shutil.rmtree(workspace.root / FOLDER)
        raise SelfCodeError(f"the copy could not be written: {e}") from e
    return len(files)


SELF_ACCEPTANCE: Final = (
    "The copy of DESMAN in {folder}/ is changed as asked, and only as asked; check_desman "
    "(ruff, format, mypy and pytest on the tests of the changed code) passed on it; the project's "
    "rules in {folder}/AGENTS.md are kept (tests for the change, every human-facing string "
    "translated in all catalogs)."
)


def spec(goal: str, base: str, priority: int | None = None, *, master: bool = False) -> TaskSpec:
    """A self-change task: one subtask on the copy (its work is found in the code, not planned
    from the goal alone); split by the decomposer if it keeps failing, like any subtask."""
    note = SELF_GOAL_NOTE.format(folder=FOLDER, commit=base[:12])
    subtask = SubtaskSpec(
        description=f"{goal}\n\n{note}",
        acceptance_criteria=SELF_ACCEPTANCE.format(folder=FOLDER),
        kind=Kind.CODE,
        master=master,
    )
    level = Priority.NORMAL if priority is None else priority
    return TaskSpec(goal=goal, priority=level, subtasks=[subtask])


# ── What changed ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Change:
    """What a self-change task did to its copy, compared with its commit."""

    base: str
    files: list[str]
    """Changed, added or removed paths (relative to the copy), sorted."""
    refused: list[str]
    """Why the change may not be made, one reason per file (empty: it may)."""
    diff: str
    """The diff, built by git (`a/` and `b/` paths, as `git apply` reads it)."""

    def result(self) -> dict[str, Any]:
        """What code puts into the accepted result (`desman_change`)."""
        return {"base": self.base, "files": self.files, "diff": self.diff}


def current(workspace: Workspace) -> dict[str, bytes]:
    """The copy's files now: caches and compiled files left out."""
    prefix = FOLDER + "/"
    found: dict[str, bytes] = {}
    for path in workspace.files():
        if not path.startswith(prefix):
            continue
        relative = path.removeprefix(prefix)
        parts = PurePosixPath(relative).parts
        if any(part in CACHES for part in parts) or relative.endswith((".pyc", ".pyo")):
            continue
        found[relative] = workspace.read(path)
    return found


def protected(base: dict[str, bytes]) -> frozenset[str]:
    """What the base commit protects, as paths of the copy (with the list itself)."""
    manifest = base.get("src/desman/protected.toml")
    if manifest is None:
        raise SelfCodeError("the copy has no src/desman/protected.toml")
    try:
        data = tomllib.loads(manifest.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SelfCodeError(f"protected.toml of the copy cannot be read: {e}") from e
    package = {f"src/desman/{path}" for path in data.get("package", {})}
    return frozenset(package | set(data.get("checkout", {})) | ALWAYS_REFUSED)


@dataclass(frozen=True)
class Migrations:
    """What `db.MIGRATIONS` is made of in one version of db.py."""

    entries: list[str]
    """The source of each entry, as written (some are f-strings)."""
    names: dict[str, list[str]]
    """For each name the entries use (`{_NOW_SQL}`), the source of the module-level statements
    that bind it: changing those changes the old migrations as surely as editing them."""


def migrations(text: bytes) -> Migrations | None:
    """`db.MIGRATIONS` of a version of db.py, or None when it cannot be told for certain: the
    module does not parse, MIGRATIONS is not one plain tuple, or it is bound or changed more
    than once (a later reassignment would not be compared)."""
    try:
        source = text.decode("utf-8")
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    bindings = [
        node
        for node in ast.walk(module)
        if (isinstance(node, ast.Name) and node.id == "MIGRATIONS")
        or (isinstance(node, ast.Attribute) and node.attr == "MIGRATIONS")
        if not isinstance(node.ctx, ast.Load)
    ]
    if len(bindings) != 1:
        return None
    value: ast.expr | None = None
    for node in module.body:
        if (isinstance(node, ast.AnnAssign) and node.target is bindings[0]) or (
            isinstance(node, ast.Assign) and node.targets == [bindings[0]]
        ):
            value = node.value
    if not isinstance(value, ast.Tuple):
        return None
    entries = [ast.get_source_segment(source, element) for element in value.elts]
    if any(entry is None for entry in entries):
        return None
    used = {
        node.id
        for element in value.elts
        for node in ast.walk(element)
        if isinstance(node, ast.Name)
    }
    names = {
        name: [
            ast.get_source_segment(source, statement) or ""
            for statement in module.body
            if name in _bound(statement)
        ]
        for name in sorted(used)
    }
    return Migrations([e for e in entries if e is not None], names)


def _bound(statement: ast.stmt) -> set[str]:
    """Names a module-level statement binds."""
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {statement.name}
    if isinstance(statement, ast.Import | ast.ImportFrom):
        return {(alias.asname or alias.name).split(".")[0] for alias in statement.names}
    return {
        node.id
        for node in ast.walk(statement)
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)
    }


def _migrations_kept(before: bytes, after: bytes | None) -> bool:
    old = migrations(before)
    if old is None:  # the base itself cannot be told: nothing to hold the change to
        return True
    new = migrations(after) if after is not None else None
    return (
        new is not None
        and new.entries[: len(old.entries)] == old.entries
        and all(new.names.get(name) == sources for name, sources in old.names.items())
    )


def _text(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"\0" not in data


def _refusal(path: str, before: bytes | None, after: bytes | None, never: frozenset[str]) -> str:
    if not path.startswith(AREAS):
        return f"{path}: only files in src/, tests/ and docs/ may change"
    if path in never:
        return f"{path}: protected (src/desman/protected.toml); an agent never changes it"
    if any(data is not None and not _text(data) for data in (before, after)):
        return f"{path}: not a UTF-8 text file; only text files may change"
    if path == MIGRATIONS_FILE and before is not None and not _migrations_kept(before, after):
        return (
            f"{path}: a migration already in db.MIGRATIONS (or a name it uses) changed or went "
            "missing; append a new one instead, and bind MIGRATIONS only once"
        )
    return ""


def change(workspace: Workspace, repo: Path, base: str) -> Change:
    """Compare the copy with `base` (from the checkout `repo`): the files, the refusals, the
    diff. SelfCodeError when the base cannot be read."""
    return compare(snapshot(repo, base), workspace, base)


def compare(before: dict[str, bytes], workspace: Workspace, base: str) -> Change:
    """`change`, against the files the copy started with."""
    after = current(workspace)
    files = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    never = protected(before)
    refused = [
        reason
        for path in files
        if (reason := _refusal(path, before.get(path), after.get(path), never))
    ]
    diff = _diff(files, before, after) if files and not refused else ""
    if len(diff) > MAX_DIFF_CHARS:
        refused.append(
            f"the change is {len(diff)} characters of diff, more than {MAX_DIFF_CHARS}: "
            "keep it smaller"
        )
    return Change(base=base, files=files, refused=refused, diff=diff)


def _diff(files: list[str], before: dict[str, bytes], after: dict[str, bytes]) -> str:
    with tempfile.TemporaryDirectory(prefix="desman-change-") as folder:
        root = Path(folder)
        for side, contents in (("a", before), ("b", after)):
            (root / side).mkdir()
            for path in files:
                data = contents.get(path)
                if data is None:
                    continue
                target = root / side / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        out = _git(root, "diff", "--no-index", "--no-prefix", "--no-renames", "--text", "a", "b")
    return out.decode("utf-8", "replace")


def write_diff(workspace: Workspace, found: Change) -> str:
    """The accepted change beside the copy, for the person to read."""
    return workspace.write(DIFF_FILE, found.diff)


# ── Its checks ───────────────────────────────────────────────────────────────


Check = Literal["ruff", "format", "mypy", "pytest"]


class CheckArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check: Check = Field(
        description="ruff: lint; format: ruff format (rewrites the files given); mypy: type "
        "check (strict); pytest: tests."
    )
    paths: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Relative to the copy (src/desman/cli.py, tests/test_cli.py). Empty: ruff "
        "and format check everything, mypy checks src, pytest needs at least one path (the "
        "whole suite takes too long).",
    )
    timeout: int = Field(default=300, ge=10, le=MAX_CHECK_SECONDS, description="Seconds.")


def _tool_paths(paths: list[str], copy: Path) -> list[str]:
    checked: list[str] = []
    for path in paths:
        test = path.split("::", 1)[0]  # pytest node ids: tests/test_x.py::test_y
        parts = check_path(test)
        if any(part.startswith("-") for part in parts):
            raise ToolError(f"{path!r}: a path, not an option")
        if not (copy.joinpath(*parts)).exists():
            raise ToolError(f"{path!r} is not in the copy")
        checked.append("/".join(parts) + path[len(test) :])
    return checked


def _program(name: str) -> Path | None:
    """A console program installed with DESMAN's Python (ruff)."""
    for folder in (Path(sys.executable).parent, Path(sys.prefix) / "bin"):
        if (folder / name).is_file():
            return folder / name
    return None


def _command(args: CheckArgs, paths: list[str], cache: Path) -> list[str]:
    python = sys.executable
    if args.check in ("ruff", "format"):
        ruff = _program("ruff")
        if ruff is None:
            raise ToolError("ruff is not installed with this DESMAN (it comes with its dev extra)")
        if args.check == "ruff":
            return [str(ruff), "check", "--no-cache", *(paths or ["."])]
        return [str(ruff), "format", "--no-cache", *(paths or ["."])]
    if args.check == "mypy":
        return [python, "-m", "mypy", "--cache-dir", str(cache / "mypy"), *(paths or ["src"])]
    if not paths:
        raise ToolError("pytest needs the tests to run: give their paths")
    return [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-x", *paths]


def _limits(seconds: int) -> Limits:
    return dataclasses.replace(
        Limits(),
        timeout=float(seconds),
        cpu_seconds=seconds * 2,
        tmp_bytes=512 * 2**20,
        memory_bytes=4 * 2**30,
        file_bytes=64 * 2**20,
        processes=64,
        stdout_chars=200_000,
        stderr_chars=20_000,
    )


def check_tool(sandbox: Sandbox) -> Tool[CheckArgs]:
    """`check_desman`: one of DESMAN's checks on the task's copy, under bubblewrap."""
    from desman import evaluation  # its runtime list: the Python DESMAN runs on

    def ready() -> str | None:
        if not sys.platform.startswith("linux"):
            return "DESMAN's checks run only on Linux with bubblewrap"
        return sandbox.unavailable()

    def run(args: CheckArgs, workspace: Workspace) -> dict[str, Any]:
        copy = workspace.root / FOLDER
        if not (copy / "pyproject.toml").is_file():
            raise ToolError(f"there is no copy of DESMAN in {FOLDER}/ of this workspace")
        paths = _tool_paths(args.paths, copy)
        with tempfile.TemporaryDirectory(prefix="desman-check-") as home_dir:
            home = Path(home_dir)
            command = _command(args, paths, home)
            read_only = list(evaluation._runtime())
            ruff = _program("ruff")
            if ruff is not None:
                read_only.append(ruff)
            env = evaluation._python_env(home) | {"PYTHONPATH": str(copy / "src")}
            try:
                done = sandbox.program(
                    command,
                    read_only=read_only,
                    writable=[workspace.root],
                    scratch=[home],
                    env=env,
                    cwd=copy,
                    limits=_limits(args.timeout),
                    watched=workspace.root,  # the workspace quota, as for run_command
                )
            except SandboxUnavailable as e:
                raise ToolError(f"the sandbox cannot run DESMAN's checks: {e}") from e
        output = (done.stdout + ("\n" + done.stderr if done.stderr else "")).strip()
        result: dict[str, Any] = {
            "check": args.check,
            "exit_code": done.exit_code,
            "passed": done.exit_code == 0 and not done.timed_out,
            "output": output[-CHECK_OUTPUT_CHARS:],
        }
        if len(output) > CHECK_OUTPUT_CHARS:
            result["output_cut"] = True
        if done.timed_out:
            result["timed_out"] = True
        if done.stopped:
            result["stopped"] = done.stopped
            result["passed"] = False
        if done.workspace_full:
            result["workspace_full"] = done.workspace_full
            result["passed"] = False
        return result

    return Tool(
        name=SELF_CHECK_TOOL,
        description="Run one of DESMAN's own checks on the copy of DESMAN in repo/ (a "
        "self-change task only): ruff, format, mypy or pytest, in a sandbox without network. "
        "Returns {check, exit_code, passed, output (its end)}.",
        args=CheckArgs,
        permission=Permission.SHELL,
        run=run,
        ready=ready,
        repeatable=True,
    )


def self_changes(
    sandbox: Sandbox,
    repo: Path | None = None,
    start: Callable[[str], dict[str, bytes]] | None = None,
) -> SelfChanges:
    """What the coordinator offers and checks for tasks on DESMAN's own code. `repo`: the
    checkout the copies come from (None: this DESMAN's, looked up when a result comes in).
    `start`: the files a commit's copy started with, when not the commit's own (`self check`
    plants a bug in them)."""

    def check(base: str, workspace: Workspace) -> SelfCheck:
        try:
            found = (
                change(workspace, repo or checkout(), base)
                if start is None
                else compare(start(base), workspace, base)
            )
        except (SelfCodeError, OSError, ValueError) as e:  # ValueError: a name the guard refuses
            return SelfCheck(files=[], refused=[], result={}, problem=str(e))
        if found.diff and not found.refused:
            with contextlib.suppress(OSError):
                write_diff(workspace, found)
        return SelfCheck(files=found.files, refused=found.refused, result=found.result())

    return SelfChanges(Registry([SEARCH_CODE, OUTLINE, check_tool(sandbox)]), check)
