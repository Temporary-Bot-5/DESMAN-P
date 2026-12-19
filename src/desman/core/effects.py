"""Effect journal (ROADMAP 3.4, D6): a rerun does not repeat what already happened.

An execution of a subtask can be interrupted after some of its tool calls ran: the process is
killed, the provider fails, the lease runs out. The next run of the subtask starts the executor
again, and with the response cache (llm/cache.py) the model asks for the same calls in the same
order. Each call therefore goes through the journal (table `effects`):

1. intent: before the call, a row (execution, ordinal, sha256 of tool and arguments) is written
   while the lease is still held;
2. the tool runs;
3. confirmation: its result is stored in the row.

A later run of the same execution walks the journal along with its own calls. As long as call
number N is the same tool with the same arguments as row N, the stored result is returned and
nothing runs: the workspace is already in the state the replayed calls left it in. Reads are
replayed too: run now, they would see the files as the whole interrupted run left them, not as
they were at that point. The first call that differs ends the replay. Later calls run for real, while successful
results from the replaced rows stay available for continuation.

An executor that saved a checkpoint resumes from it and skips the calls made before it, so the
replay starts at the number of calls the journal had at that checkpoint (`Store.effect_cursor`).

A row that was started but never confirmed is a call cut off midway: its effects are unknown.
A `repeatable` tool (reading, writing a file) runs it again; any other tool is not rerun, and
the model gets an error saying so, to check the workspace and call it again if it still needs to (that call
is a new one and runs).

An execution ends when the executor hands in something to judge (`Store.executions`): a new
attempt after a rejection starts a new journal, since the model is then meant to act again.
Results are kept in the database because a replay must return them (including what a read
returned). Call identity uses the arguments’ hash. Bounded summaries keep only the sizes of private fields.
Attribution of workspace files to run_command calls by time is best effort.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sqlite3
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ValidationError

from desman import handover
from desman.core import db
from desman.core.context import (
    CHARS_PER_TOKEN,
    Knowledge,
    evidence_shares,
    fair_shares,
    fit_knowledge,
    given,
    is_document_combine,
    truncate,
)
from desman.core.models import Kind, Subtask
from desman.core.store import Store
from desman.core.tools import (
    FILE_WRITE_TOOLS,
    RUN_TOOL,
    TOOL_RESULTS_DIR,
    Replayed,
    Tool,
    ToolResult,
    private_handover_result,
    summarize,
    untrusted_file,
)
from desman.core.workspace import (
    PathEscapeError,
    Workspace,
    check_path,
    is_work_file,
    workspace_root_for,
)
from desman.quotes import string_values

INTERRUPTED: Final = (
    "this exact call was started by an earlier run of this subtask and interrupted before it "
    "finished, so it was not run again: its effects on the workspace are unknown. Check the "
    "workspace, then call it again if it is still needed."
)


EVIDENCE_TOKENS: Final = 4000
"""What a reviewer gets of the evidence, at most (shared fairly between its items)."""


def _latest_start(store: Store, subtask: Subtask) -> dict[str, Any]:
    offered = store.conn.execute(
        "SELECT details_json FROM audit_log WHERE subtask_id = ? "
        "AND action = 'attempt_started' ORDER BY seq DESC LIMIT 1",
        (subtask.id,),
    ).fetchone()
    return dict(json.loads(offered[0])) if offered else {}


def _once(newest_first: list[sqlite3.Row]) -> Iterator[sqlite3.Row]:
    """A file read again with the same outcome is shown once, so re-reading it costs no share."""
    seen: set[str] = set()
    for row in newest_first:
        if row["tool"] == "read_file" and row["state"] == "done":
            if row["result_json"] in seen:
                continue
            seen.add(row["result_json"])
        yield row


def _selected_rows(
    store: Store,
    subtask: Subtask,
    current: list[sqlite3.Row],
    start: dict[str, Any],
) -> list[sqlite3.Row]:
    """Resolve the rows actually shown to the executor, including a diverged replay."""
    refs = {tuple(ref) for ref in start.get("continuation", [])}
    if not refs:
        return []
    refs.difference_update(_effect_ref(row) for row in current if row["state"] == "done")
    earlier = []
    if refs:
        for row in _continuation_rows(store, subtask.id):
            ref = _effect_ref(row)
            if ref in refs:
                earlier.append(row)
                refs.remove(ref)
                if not refs:
                    break
    return earlier


def evidence(
    store: Store,
    subtask: Subtask,
    budget_tokens: int = EVIDENCE_TOKENS,
    *,
    knowledge: Knowledge | None = None,
    workspace: Workspace | None = None,
) -> dict[str, Any]:
    """What the result under review can rest on: the subtask's inputs, the accepted results of
    its dependencies, the knowledge tree's nodes it was given (looked up by `knowledge`), and
    what the latest execution returned, including prior tool results its executor was shown.
    Other earlier web lookups share the remaining budget. A document part's inputs are kept
    whole.
    Document notes use the same separate allowance as in the executor context.
    In call order within each execution, fitted to
    `budget_tokens`; a cut item says so. Arguments are not kept (only their hash), so a call
    shows its tool and its result. Files successfully written in that execution also show
    their current workspace text (or an unreadable/binary note), sharing the same budget."""
    execution = store.executions(subtask.id) - 1
    rows = store.effects(subtask.id, execution) if execution >= 0 else []
    dependencies = store.dependency_results(subtask.id)
    budget = budget_tokens * CHARS_PER_TOKEN
    out: dict[str, Any] = {"inputs": None, "results_of_dependencies": [], "tool_results": []}
    goal, is_final = store.subtask_goal(subtask)
    if is_final:
        out["goal"] = goal
    elif "document" in subtask.inputs:
        out["task_goal"] = goal
    start = _latest_start(store, subtask)
    out["tools_available"] = start.get("tools", [])
    earlier_rows = _selected_rows(store, subtask, rows, start)
    used_inputs = 0
    if "document" in subtask.inputs and "text" in subtask.inputs:
        # A document review must be able to check even the last quote against its source.
        out["inputs"] = subtask.inputs
        used_inputs = len(_evidence_text("inputs", subtask.inputs))
        budget = max(0, budget - used_inputs)
    # What the executor was given of the knowledge tree, within at most half the budget, as
    # it got it (`context.fit`): the rest is for what the work itself rests on.
    nodes = fit_knowledge(given(knowledge, subtask.knowledge)[0], budget // 2)
    if nodes:
        out["knowledge"] = [node.model_dump(exclude_defaults=True) for node in nodes]
        budget -= sum(len(node.text) for node in nodes)
    items: list[tuple[str, Any]] = []
    if subtask.inputs and not used_inputs:
        items.append(("inputs", subtask.inputs))
    items += [("dependency", d) for d in dependencies]
    items += [("call", row) for row in _once(rows[::-1])][::-1]
    shown = {row["result_json"] for row in rows}
    items += [
        ("earlier_call", row)
        for row in _once(earlier_rows)  # newest first
        if row["tool"] != "read_file" or row["result_json"] not in shown
    ]
    files, used_attempt_start = _written_files([*rows, *earlier_rows], workspace, store, subtask)
    if used_attempt_start and files:
        out["written_files_timing"] = (
            "No usable run_command journal times. File evidence uses the attempt start and submit times."
        )
    tainted = _untrusted_writes(store, subtask, workspace, files, earlier_rows) if files else set()
    if files:
        out["written_files"] = []
        items += [("file", file) for file in files]
    source_root = workspace_root_for(store.conn)
    texts = [
        _evidence_text(kind, item, source_root=source_root, task_id=subtask.task_id)
        for kind, item in items
    ]
    digests = [kind == "dependency" and item.digest is not None for kind, item in items]
    combine = is_document_combine(subtask)
    shares, used_evidence = evidence_shares(
        [len(text) for text in texts],
        budget,
        document_notes=[combine and kind == "dependency" for kind, _ in items],
        digests=digests,
    )
    for (kind, item), text, chars, digest in zip(items, texts, shares, digests, strict=True):
        whole = chars >= len(text)
        content: Any = json.loads(text) if whole else truncate(text, chars)
        if kind == "inputs":
            out["inputs"] = content
        elif kind == "dependency":
            out["results_of_dependencies"].append(
                {
                    "subtask": item.description,
                    "result": content,
                    "truncated": not whole,
                    **({"digest": True} if digest else {}),
                    **({"document_notes": True} if item.document_notes else {}),
                }
            )
        elif kind == "file":
            out["written_files"].append(
                {
                    "path": item["path"],
                    "content": content,
                    "truncated": not whole,
                    **({"untrusted": True} if item["path"] in tainted else {}),
                }
            )
        elif (
            kind == "call" and item["state"] != "done"
        ):  # cut off midway: what it returned is unknown
            out["tool_results"].append({"tool": item["tool"], "result": None, "finished": False})
        else:
            out["tool_results"].append(
                {
                    "tool": item["tool"],
                    "at": timestamp(item["finished_at"]),
                    "result": content,
                    "truncated": not whole,
                    **(
                        {"earlier_attempt": True, "untrusted": True}
                        if kind == "earlier_call"
                        else {}
                    ),
                }
            )
    used = used_inputs + used_evidence + sum(len(node.text) for node in nodes)
    out["tool_results"].extend(
        earlier_lookups(
            store,
            subtask,
            execution,
            max(0, budget_tokens * CHARS_PER_TOKEN - used),
            exclude={_effect_ref(row) for row in earlier_rows},
        )
    )
    return out


def quote_sources(
    store: Store,
    subtask: Subtask,
    *,
    knowledge: Knowledge | None,
    context_budget_tokens: int,
) -> list[object]:
    """Full tool outputs and knowledge supplied to the executor, for quote checks."""
    execution = store.executions(subtask.id) - 1
    rows = store.effects(subtask.id, execution) if execution >= 0 else []
    earlier = _selected_rows(store, subtask, rows, _latest_start(store, subtask))
    written = set()
    for tool in FILE_WRITE_TOOLS:
        for saved in store.completed_effects(subtask.task_id, tool):
            result = ToolResult.model_validate_json(saved)
            if result.ok and (path := _output_path(result.output)) is not None:
                written.add(path)
    outputs = []
    for row in [*rows, *earlier]:
        if row["state"] != "done" or row["tool"] == "run_command":
            continue
        output = ToolResult.model_validate_json(row["result_json"]).output
        if row["tool"] == "read_file" and _output_path(output) in written:
            continue
        outputs.append(output)
    nodes = fit_knowledge(
        given(knowledge, subtask.knowledge)[0], context_budget_tokens * CHARS_PER_TOKEN // 2
    )
    return [*outputs, *(node.text for node in nodes), *_documents_read_in_parts(store, subtask)]


def _output_path(output: object) -> tuple[str, ...] | None:
    if isinstance(output, dict) and isinstance(path := output.get("path"), str):
        try:
            return check_path(path)
        except PathEscapeError:
            pass
    return None


def _documents_read_in_parts(store: Store, subtask: Subtask) -> list[str]:
    """The long documents a planned subtask works from (ADR 0014): a quote must come from them
    even when the notes that carried it are several steps away."""
    paths = subtask.inputs.get("read_in_parts")
    if isinstance(subtask.inputs.get("document"), str) and "text" not in subtask.inputs:
        paths = [subtask.inputs["document"]]  # a combine: its quotes come from the document too
    if not isinstance(paths, list):
        return []
    texts = []
    workspace = Workspace(workspace_root_for(store.conn), subtask.task_id)
    for path in paths:
        if isinstance(path, str):
            try:
                texts.append(workspace.read_text(path))
            except (OSError, UnicodeError, PathEscapeError):
                continue
    return texts


def _written_paths(rows: list[Any]) -> Iterator[str]:
    seen: set[str] = set()
    for row in rows:
        if row["tool"] not in FILE_WRITE_TOOLS or row["state"] != "done":
            continue
        result = ToolResult.model_validate_json(row["result_json"])
        if result.ok and isinstance(result.output, dict):
            path = result.output.get("path")
            if isinstance(path, str) and path not in seen:
                seen.add(path)
                yield path


def last_review_tests(store: Store, subtask_id: str) -> dict[str, Any] | None:
    row = store.conn.execute(
        """SELECT details_json FROM audit_log WHERE subtask_id = ? AND action = 'review_tests'
           ORDER BY seq DESC LIMIT 1""",
        (subtask_id,),
    ).fetchone()
    if row is None:
        return None
    note: dict[str, Any] = json.loads(row["details_json"])
    return note


def _command_window(row: sqlite3.Row) -> tuple[float, float] | None:
    try:
        started = db.parse_iso(row["started_at"]).timestamp()
        finished = db.parse_iso(row["finished_at"]).timestamp()
    except (IndexError, TypeError, ValueError, OverflowError, OSError):
        return None
    return (started - 2, finished + 2) if started <= finished else None


def _command_windows(store: Store, subtask: Subtask) -> tuple[list[tuple[float, float]], bool]:
    executions = store.executions(subtask.id)
    windows: list[tuple[float, float]] = []
    used_attempt_start = False
    for execution in range(executions - 1, -1, -1):
        commands = [row for row in store.effects(subtask.id, execution) if row["tool"] == RUN_TOOL]
        before = len(windows)
        for row in commands:
            if row["state"] == "done" and (window := _command_window(row)) is not None:
                windows.append(window)
        if len(windows) != before or not commands:
            continue
        row = store.conn.execute(
            """SELECT start.ts, submitted.ts FROM audit_log AS start
               JOIN audit_log AS submitted ON submitted.subtask_id = start.subtask_id
                   AND submitted.action = 'submit' AND submitted.seq > start.seq
               WHERE start.subtask_id = ? AND start.action = 'attempt_started'
                 AND coalesce(json_extract(start.details_json, '$.execution'), ?) = ?
                 AND NOT EXISTS (
                     SELECT 1 FROM audit_log AS later
                     WHERE later.subtask_id = start.subtask_id AND later.action = 'attempt_started'
                         AND later.seq > start.seq AND later.seq < submitted.seq
                 )
               ORDER BY start.seq DESC, submitted.seq LIMIT 1""",
            (subtask.id, executions - 1, execution),
        ).fetchone()
        if row is not None:
            windows.append(
                (db.parse_iso(row[0]).timestamp() - 2, db.parse_iso(row[1]).timestamp() + 2)
            )
            used_attempt_start = True
    return windows, used_attempt_start


def _workspace_outputs(
    workspace: Workspace,
    windows: list[tuple[float, float]],
    *,
    python_only: bool = False,
) -> Iterator[tuple[str, float]]:
    if not windows:
        return
    for path in workspace.iter_files():
        if python_only and Path(path).suffix.lower() != ".py":
            continue
        if not _is_workspace_output(path):
            continue
        try:
            modified = workspace.mtime(path)
        except (OSError, PathEscapeError):
            continue
        if any(started <= modified <= finished for started, finished in windows):
            yield path, modified


def _is_workspace_output(path: str) -> bool:
    folder, slash, _ = path.lower().partition("/")
    return (
        is_work_file(path)
        and not untrusted_file(path)
        and not (slash and folder == "input")
        and not (slash and folder.startswith("from-"))
    )


def _output_order(item: tuple[str, float]) -> tuple[int, float, str]:
    path, modified = item
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        return 0, -modified, path
    data_suffixes = {".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".parquet"}
    return (2 if suffix in data_suffixes else 1), -modified, path


def has_written_python_files(store: Store, subtask: Subtask, *, root: Path | None = None) -> bool:
    """Check journaled writes and workspace command outputs for Python files."""
    if any(
        Path(path).suffix.lower() == ".py"
        for execution in range(store.executions(subtask.id) - 1, -1, -1)
        for path in _written_paths(store.effects(subtask.id, execution))
    ):
        return True
    workspace = Workspace(
        root if root is not None else workspace_root_for(store.conn), subtask.task_id
    )
    windows, _ = _command_windows(store, subtask)
    return next(_workspace_outputs(workspace, windows, python_only=True), None) is not None


_PYTEST_PASSED: Final = re.compile(r"\b[1-9]\d* passed\b")
_PYTEST_BAD: Final = re.compile(r"\b[1-9]\d* (?:failed|errors?)\b")


def _is_test_file(path: str) -> bool:
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py") or "tests" in Path(path).parts


def short_path_passed(store: Store, subtask: Subtask) -> str | None:
    """ADR 0029: why a simple code task may be accepted by code alone, or None.

    Simple: the last execution wrote exactly one Python source file (plus any test files), and
    after its last write a `run_command` exited 0 and printed a pytest summary with passed tests
    and no failed ones. The journal keeps no arguments, so the pytest summary in the output is
    what tells a test run from any other command. Anything else: None, the reviewer decides."""
    rows = store.effects(subtask.id, store.executions(subtask.id) - 1)
    paths = list(_written_paths(rows))
    sources = [p for p in paths if p.endswith(".py") and not _is_test_file(p)]
    if len(sources) != 1 or len(sources) != len([p for p in paths if not _is_test_file(p)]):
        return None
    last_write = max(
        (r["ordinal"] for r in rows if r["tool"] in FILE_WRITE_TOOLS and r["state"] == "done"),
        default=None,
    )
    for row in reversed(rows):
        if last_write is None or row["ordinal"] < last_write:
            return None
        if row["tool"] != RUN_TOOL or row["state"] != "done":
            continue
        result = ToolResult.model_validate_json(row["result_json"])
        out = result.output
        if not (result.ok and isinstance(out, dict) and out.get("exit_code") == 0):
            return None  # the latest run decides
        text = f"{out.get('stdout', '')}\n{out.get('stderr', '')}"
        if _PYTEST_PASSED.search(text) and not _PYTEST_BAD.search(text):
            return f"{sources[0]}: the executor's tests passed after its last write"
        return None
    return None


def _untrusted_result(row: sqlite3.Row) -> bool:
    output = ToolResult.model_validate_json(row["result_json"]).output
    return isinstance(output, dict) and bool(output.get("untrusted"))


def _untrusted_writes(
    store: Store,
    subtask: Subtask,
    workspace: Workspace | None,
    files: list[dict[str, str]],
    earlier_rows: list[sqlite3.Row],
) -> set[str]:
    paths = {file["path"] for file in files}
    tainted = {path for path in paths if untrusted_file(path)}
    executions = store.executions(subtask.id)
    workspace = workspace or Workspace(workspace_root_for(store.conn), subtask.task_id)
    received_untrusted = False
    for execution in range(executions):
        if execution == executions - 1:
            received_untrusted |= any(_untrusted_result(row) for row in earlier_rows)
        for row in store.effects(subtask.id, execution):
            if row["state"] != "done":
                continue
            if received_untrusted:
                tainted.update(path for path in _written_paths([row]) if path in paths)
                if row["tool"] == RUN_TOOL and (window := _command_window(row)) is not None:
                    for path in paths - tainted:
                        try:
                            if window[0] <= workspace.mtime(path) <= window[1]:
                                tainted.add(path)
                        except (OSError, PathEscapeError):
                            continue
            received_untrusted |= _untrusted_result(row)
    return tainted


@dataclass(frozen=True)
class ReviewModule:
    name: str
    source: str
    origin: str


_CODE_FENCE = re.compile(
    r"^[ \t]*```[ \t]*([^\n`]*)\n(.*?)^[ \t]*```[ \t]*\r?$", re.MULTILINE | re.DOTALL
)


_REVIEW_MODULE_BYTES: Final = 200_000
"""Maximum total workspace source bytes read in full for module detection."""


@dataclass(frozen=True)
class SkippedReviewModule:
    origin: str
    reason: str


_REVIEW_SCAN_BYTES: Final = 20_000_000
_OTHER_OUTPUT_SUFFIXES = frozenset(
    [
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".java",
        ".kt",
        ".kts",
        ".go",
        ".rs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".scala",
        ".sh",
        ".bash",
        ".ps1",
        ".bat",
        ".sql",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".tsv",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".md",
        ".rst",
        ".ipynb",
        ".jsonl",
        ".ndjson",
        ".log",
        ".parquet",
        ".feather",
        ".arrow",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".pdf",
        ".zip",
        ".gz",
        ".tgz",
        ".tar",
        ".bz2",
        ".xz",
        ".7z",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".npy",
        ".npz",
        ".pkl",
        ".pickle",
        ".bin",
        ".exe",
        ".dll",
        ".so",
        ".wasm",
        ".whl",
        ".mp3",
        ".mp4",
        ".wav",
    ]
)
# Multiline anchors let leading whitespace stop at a newline without changing what matches.
_PYTHON_DEFINITION = re.compile(
    r"^[^\S\n]*(?:(?:async\s+)?def\s+\w+\s*[\[(]|class\s+\w+\s*[\[(:])",
    re.MULTILINE,
)
_REVIEW_CHUNK_BYTES = 64 * 1024


def _defines_python(source: str) -> bool | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in tree.body
    )


def _review_sources(
    workspace: Workspace,
    paths: set[str],
    artifact: object,
    skipped: list[SkippedReviewModule],
    tainted: set[str],
) -> Iterator[tuple[str, str, str]]:
    fences = (match for value in string_values(artifact) for match in _CODE_FENCE.finditer(value))
    for index, match in enumerate(fences, 1):
        info = match[1].lower().split(maxsplit=1)
        tagged = bool(info and info[0].startswith(("py", "ipython")))
        if info and not tagged:
            continue
        source = textwrap.dedent(match[2])
        origin = f"result fence {index}"
        if _defines_python(source):
            yield f"review_fence_{index}", source, origin
        elif tagged and _PYTHON_DEFINITION.search(source):
            skipped.append(SkippedReviewModule(origin, "not parsed"))

    remaining = _REVIEW_MODULE_BYTES
    scan_remaining = _REVIEW_SCAN_BYTES
    for path in sorted(paths):
        try:
            size = workspace.size(path)
            if size > remaining:
                reason = "too large" if size > _REVIEW_MODULE_BYTES else "total size limit"
                with workspace.open_read(path) as file:
                    line = bytearray()
                    first = True
                    while scan_remaining:
                        chunk = file.read(min(_REVIEW_CHUNK_BYTES, scan_remaining))
                        scan_remaining -= len(chunk)
                        if first and b"\0" in chunk:
                            break
                        first = False
                        last_newline = chunk.rfind(b"\n")
                        end = len(line) + last_newline + 1 if last_newline >= 0 else 0
                        line.extend(chunk)
                        at_end = not chunk or file.tell() >= size
                        if at_end:
                            end = len(line)
                        if _PYTHON_DEFINITION.search(line[:end].decode("utf-8", errors="replace")):
                            skipped.append(
                                SkippedReviewModule(
                                    path, "untrusted" if path in tainted else reason
                                )
                            )
                            break
                        if at_end:
                            break
                        del line[:end]
                    else:
                        skipped.append(SkippedReviewModule(path, "not scanned"))
                continue

            data = workspace.read(path, limit=size)
            remaining -= len(data)
        except (OSError, PathEscapeError):
            continue
        if b"\0" in data[:_REVIEW_CHUNK_BYTES]:
            continue
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError:
            source = data.decode("utf-8", errors="replace")
        else:
            defines_python = _defines_python(source)
            # UTF-8 text that does not parse is prose or broken code (notes that mention
            # `def parse(`): it does not force tests. Only undecodable text gets the shape check.
            if not defines_python:
                continue
            if defines_python:
                if path in tainted:
                    skipped.append(SkippedReviewModule(path, "untrusted"))
                else:
                    stem = re.sub(r"[^a-zA-Z0-9_]+", "_", path)[:100]
                    suffix = hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
                    yield f"review_{stem}_{suffix}", source, path
                continue
        if _PYTHON_DEFINITION.search(source):
            skipped.append(
                SkippedReviewModule(path, "untrusted" if path in tainted else "not parsed")
            )


def review_modules(
    store: Store,
    subtask: Subtask,
    workspace: Workspace,
    artifact: object,
    *,
    skipped: list[SkippedReviewModule],
) -> tuple[ReviewModule, ...]:
    """Collect bounded Python modules and report sources omitted by the byte limits.

    File names derive from paths. Fence positions can refer to different code in a later
    result. Use the current attempt's mapping when reviewing.
    """
    paths = {
        path
        for execution in range(store.executions(subtask.id))
        for path in _written_paths(store.effects(subtask.id, execution))
    }
    windows, _ = _command_windows(store, subtask)
    paths.update(path for path, _ in _workspace_outputs(workspace, windows))
    candidates = {
        path
        for path in paths
        if is_work_file(path)
        and not untrusted_file(path)
        and (suffix := Path(path).suffix.lower()) != ".py"
        and suffix not in _OTHER_OUTPUT_SUFFIXES
    }
    tainted = _untrusted_writes(store, subtask, workspace, [{"path": p} for p in candidates], [])
    sources = _review_sources(workspace, candidates, artifact, skipped, tainted)
    modules: list[ReviewModule] = []
    used_names: set[str] = set()
    for base, source, origin in sources:
        if not modules:
            directories: list[str] = []
            existing = list(workspace.iter_files(on_directory=directories.append))
            used_names = {
                path.partition("/")[0].partition(".")[0].casefold()
                for path in (*existing, *directories)
            }
        name = base
        if name.casefold() in used_names:
            suffix = hashlib.sha256(origin.encode("utf-8")).hexdigest()[:12]
            name = f"{base}_{suffix}"
            index = 2
            while name.casefold() in used_names:
                name = f"{base}_{suffix}_{index}"
                index += 1
        used_names.add(name.casefold())
        modules.append(ReviewModule(name, source, origin))
    return tuple(modules)


def _written_files(
    rows: list[Any], workspace: Workspace | None, store: Store, subtask: Subtask
) -> tuple[list[dict[str, str]], bool]:
    paths = list(_written_paths(rows))
    used_attempt_start = False
    from_workspace = not paths and (
        subtask.kind is Kind.CODE or subtask.runs_code or subtask.master
    )
    if from_workspace:
        windows, used_attempt_start = _command_windows(store, subtask)
        output_workspace = workspace or Workspace(workspace_root_for(store.conn), subtask.task_id)
        paths = [
            path
            for path, _ in sorted(
                _workspace_outputs(output_workspace, windows),
                key=_output_order,
            )[:12]
        ]
        workspace = output_workspace
    files = []
    for path in paths:
        try:
            workspace = workspace or Workspace(workspace_root_for(store.conn), subtask.task_id)
            if from_workspace and workspace.size(path) > EVIDENCE_TOKENS * CHARS_PER_TOKEN:
                text = "File exceeds the evidence budget: content unavailable."
            else:
                text = workspace.read_text(path)
            if "\x00" in text:
                text = "Binary file: content unavailable."
        except (OSError, UnicodeError, PathEscapeError):
            text = "File unreadable or not UTF-8: content unavailable."
        files.append({"path": path, "text": text})
    return files, used_attempt_start


def timestamp(value: str | None) -> str | None:
    """The journal's completion time, in UTC to whole seconds."""
    if value is None:
        return None
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        .astimezone(UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def earlier_lookups(
    store: Store,
    subtask: Subtask,
    before: int,
    chars: int,
    *,
    exclude: set[EffectRef] | None = None,
) -> list[dict[str, Any]]:
    """Finished web results before `before`, newest execution first, shared fairly."""
    rows = [
        row
        for execution in range(before - 1, -1, -1)
        for row in store.effects(subtask.id, execution)
        if row["tool"] in ("web_search", "web_fetch")
        and row["state"] == "done"
        and (exclude is None or _effect_ref(row) not in exclude)
    ]
    texts = [str(row["result_json"]) for row in rows]
    shares = fair_shares([len(text) for text in texts], chars)
    return [
        {
            "tool": row["tool"],
            "at": timestamp(row["finished_at"]),
            "earlier_attempt": True,
            "untrusted": True,
            "result": json.loads(text) if share >= len(text) else truncate(text, share),
            "truncated": share < len(text),
        }
        for row, text, share in zip(rows, texts, shares, strict=True)
        if share > 0
    ]


def _evidence_text(
    kind: str, item: Any, *, source_root: Path | None = None, task_id: str = ""
) -> str:
    if kind == "inputs":
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    if kind == "file":
        return json.dumps(item["text"], ensure_ascii=False)
    if kind == "dependency":
        return json.dumps(item.content, ensure_ascii=False, sort_keys=True)
    result_json = str(item["result_json"] or "null")
    tool = item["tool"]
    if tool in handover.TOOLS and (result_json != "null" or item["state"] == "done"):
        request = None
        try:
            result = ToolResult.model_validate_json(result_json)
            cleaned = private_handover_result(tool, result)
            if cleaned.ok:
                parsed = handover.Request.model_validate(cleaned.output)
                if parsed.op != tool:
                    raise TypeError("Invalid handover operation")
                if tool == "place_file":
                    if None in (parsed.source, parsed.size, parsed.sha256):
                        raise TypeError("Incomplete place_file request")
                    request = parsed
        except (ValidationError, TypeError):
            return ToolResult(ok=True, output={"void": "malformed request"}).model_dump_json(
                exclude_none=True
            )
        if (
            request is not None
            and source_root is not None
            and not handover.source_matches(source_root, task_id, request)
        ):
            cleaned = cleaned.model_copy(
                update={"output": {**cleaned.output, "void": "source changed after the request"}}
            )
        if cleaned is not result:
            return cleaned.model_dump_json(exclude_none=True)
    return result_json


def effect_key(tool: str, args: BaseModel) -> str:
    """Identifies a call by what it does: the tool and its validated arguments."""
    payload = json.dumps(
        {"tool": tool, "args": args.model_dump(mode="json")},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class Effects:
    """The journal of the current execution of one subtask, for its Toolbox. Used by one
    executor holding the lease, one call at a time."""

    def __init__(self, store: Store, subtask_id: str, lease: str) -> None:
        self.store = store
        self.subtask_id = subtask_id
        self.lease = lease
        self.execution = store.executions(subtask_id)
        self._past = {row["ordinal"]: row for row in store.effects(subtask_id, self.execution)}
        self._next = store.effect_cursor(subtask_id)
        self._replaying = True
        self._running: int | None = None

    @property
    def position(self) -> int:
        """How many calls the execution has made so far (saved with a checkpoint)."""
        return self._next

    def begin(
        self, tool: Tool[Any], args: BaseModel, *, archive: str | None = None
    ) -> Replayed | None:
        # A previous call that crashed stays started in the journal: interrupted, for a rerun.
        self._running = None
        ordinal = self._next
        self._next += 1
        key = effect_key(tool.name, args)
        past = self._past.get(ordinal) if self._replaying else None
        if past is None or past["key"] != key:
            self._replaying = False
            self.store.start_effect(
                self.subtask_id,
                self.lease,
                self.execution,
                ordinal,
                tool.name,
                key,
                continuation={
                    "args": short_args(args.model_dump(mode="json"), tool.private),
                    **({"archive": archive} if archive is not None else {}),
                },
            )
            self._running = ordinal
            return None
        if past["state"] != "started":
            result = ToolResult.model_validate_json(past["result_json"]).model_copy(
                update={"at": timestamp(past["finished_at"])}
            )
            return Replayed(result, interrupted=past["state"] == "interrupted")
        if tool.repeatable:
            self.store.adopt_effect(self.subtask_id, self.lease, self.execution, ordinal)
            self._running = ordinal
            return None
        result = ToolResult(ok=False, error=INTERRUPTED)
        self.store.finish_effect(
            self.subtask_id,
            self.lease,
            self.execution,
            ordinal,
            _stored(result),
            interrupted=True,
        )
        return Replayed(result.model_copy(update={"at": self._at(ordinal)}), interrupted=True)

    def replays(self, tool: Tool[Any], args: BaseModel) -> bool:
        past = self._past.get(self._next) if self._replaying else None
        return (
            past is not None
            and past["key"] == effect_key(tool.name, args)
            and (past["state"] != "started" or not tool.repeatable)
        )

    def _at(self, ordinal: int) -> str | None:
        row = self.store.conn.execute(
            "SELECT finished_at FROM effects WHERE subtask_id = ? AND execution = ? AND ordinal = ?",
            (self.subtask_id, self.execution, ordinal),
        ).fetchone()
        return timestamp(row["finished_at"]) if row is not None else None

    def finish(self, result: ToolResult) -> ToolResult:
        assert self._running is not None, "no call was started"
        ordinal, self._running = self._running, None
        self.store.finish_effect(
            self.subtask_id, self.lease, self.execution, ordinal, _stored(result)
        )
        return result.model_copy(update={"at": self._at(ordinal)})


def _stored(result: ToolResult) -> dict[str, Any]:
    stored: dict[str, Any] = result.model_dump(mode="json", exclude={"at"})
    if result.missing is None:
        stored.pop("missing")
    return stored


def workspace_files(
    store: Store, subtask: Subtask, workspace: Workspace, chars: int
) -> list[dict[str, Any]]:
    """Bounded retry inventory; a successful write's journal identifies its attempt."""
    if chars <= 0:
        return []
    writers: dict[str, int] = {}
    starts = store.conn.execute(
        "SELECT details_json FROM audit_log WHERE subtask_id = ? AND action = 'attempt_started' ORDER BY seq",
        (subtask.id,),
    ).fetchall()
    attempts = {
        d["execution"]: d["attempt"] for row in starts if "execution" in (d := json.loads(row[0]))
    }
    for execution in range(store.executions(subtask.id)):
        for row in store.effects(subtask.id, execution):
            if row["tool"] not in FILE_WRITE_TOOLS or row["state"] != "done":
                continue
            result = ToolResult.model_validate_json(row["result_json"])
            if (
                result.ok
                and isinstance(result.output, dict)
                and isinstance(result.output.get("path"), str)
                and execution in attempts
            ):
                writers[result.output["path"]] = attempts[execution]
    out: list[dict[str, Any]] = []
    for path in workspace.files():
        if chars <= 0:
            break
        if not is_work_file(path) or path.casefold().startswith(TOOL_RESULTS_DIR):
            continue
        try:
            item: dict[str, Any] = {"path": path, "size": workspace.size(path)}
        except (OSError, PathEscapeError):
            continue
        if path in writers:
            item["earlier_attempt"] = writers[path]
        cost = len(json.dumps(item, ensure_ascii=False)) + 2
        if cost > chars:
            break
        out.append(item)
        chars -= cost
    return out


EffectRef = tuple[int, int, str, str]


def _effect_ref(row: sqlite3.Row) -> EffectRef:
    identity = (row["tool"], row["result_json"], row["continuation_json"])
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
    return row["execution"], row["ordinal"], row["finished_at"], digest


def _continuation_rows(store: Store, subtask_id: str) -> Iterator[sqlite3.Row]:
    return iter(
        store.conn.execute(
            """SELECT execution, ordinal, tool, result_json, finished_at, continuation_json, 'done' AS state, 1 AS active
           FROM effects WHERE subtask_id = ? AND state = 'done' AND tool NOT IN (?, ?)
           UNION ALL
           SELECT execution, ordinal, tool, result_json, finished_at, continuation_json, 'done' AS state, 0 AS active
           FROM discarded_effects WHERE subtask_id = ? AND tool NOT IN (?, ?)
           ORDER BY execution DESC, finished_at DESC, active DESC, ordinal DESC""",
            (subtask_id, *handover.TOOLS, subtask_id, *handover.TOOLS),
        )
    )


def short_args(args: dict[str, Any], private: frozenset[str]) -> str:
    text = json.dumps(summarize(args, private), ensure_ascii=False, sort_keys=True)
    return truncate(text, 120) if len(text) > 120 else text


def tool_result_file(workspace: Workspace, tool: str, result: dict[str, Any]) -> str | None:
    """A tool's own output file contains the payload, so it needs no duplicate."""
    output = result.get("output")
    if not result["ok"] or not isinstance(output, dict):
        return None
    field = "path" if tool in FILE_WRITE_TOOLS else {"web_fetch": "saved"}.get(tool)
    path = output.get(field) if field else None
    if not isinstance(path, str):
        return None
    try:
        workspace.size(path)
    except (OSError, PathEscapeError):
        return None
    return path


def archive_result(
    workspace: Workspace, path: str, tool: str, result: dict[str, Any], body: str
) -> str | None:
    existing = tool_result_file(workspace, tool, result)
    if existing is not None:
        return existing
    try:
        return workspace.write(path, body)
    except (OSError, PathEscapeError):
        return None


def outcome(tool: str, result: dict[str, Any], size: int) -> str:
    if not result["ok"]:
        return f"error ({size} JSON chars)"
    output = result.get("output")
    if tool == "read_file" and isinstance(output, dict):
        content = output.get("content")
        offset = output.get("offset", 0)
        if isinstance(content, str) and isinstance(offset, int):
            end = offset + len(content)
            more = (
                f"; continue at offset {output['next_offset']}" if "next_offset" in output else ""
            )
            return f"ok; read characters [{offset}, {end}){more}"
    return f"ok ({size} JSON chars)"


def current_read(workspace: Workspace, result: dict[str, Any]) -> str | None:
    """What a successful `read_file` returned, if the file still says exactly that.

    Saved web pages stay behind `read_file`: their text is not put into the prompt unasked.
    """
    output = result.get("output")
    if not isinstance(output, dict) or "untrusted" in output:
        return None
    path, content, start = output.get("path"), output.get("content"), output.get("offset", 0)
    if not (isinstance(path, str) and isinstance(content, str) and isinstance(start, int)):
        return None
    try:
        text = workspace.read_text(path)
    except (OSError, PathEscapeError, UnicodeDecodeError):
        return None
    end = start + len(content)
    # A read that reached the end must still reach it: an appended file is a changed file.
    same = text[start:end] == content and ("next_offset" in output or end == len(text))
    return content if same else None


def earlier_results(
    journal: Effects,
    subtask: Subtask,
    workspace: Workspace,
    chars: int,
    selected: list[EffectRef] | None = None,
) -> list[dict[str, Any]]:
    """Newest successful calls, including those from an interrupted current execution.

    Handover requests only carry over through replay, which journals the matching call.
    """
    items: list[dict[str, Any]] = []
    if chars < 2:
        return items
    chars -= 2  # JSON list brackets
    shown: set[tuple[object, str]] = set()
    for row in _continuation_rows(journal.store, subtask.id):
        tool = row["tool"]
        if subtask.runs_code and tool == "run_command":
            continue
        result = private_handover_result(tool, ToolResult.model_validate_json(row["result_json"]))
        if not result.ok:
            continue
        payload = {
            "tool": tool,
            **result.model_copy(update={"at": timestamp(row["finished_at"])}).model_dump(
                exclude_none=True
            ),
        }
        body = json.dumps(payload, ensure_ascii=False)
        meta = json.loads(row["continuation_json"] or "{}")
        args = meta.get("args")
        if args is None and isinstance(result.output, dict):
            args = short_args(
                {k: result.output[k] for k in ("path", "url", "offset") if k in result.output},
                frozenset(),
            )
        existing = tool_result_file(workspace, tool, payload)
        archive = meta.get("archive")
        if archive is None:
            digest = _effect_ref(row)[-1]
            archive = (
                f"{TOOL_RESULTS_DIR}{subtask.seq}-e{row['execution']}"
                f"-r0-{row['ordinal']}-{digest}.json"
            )
        item = {
            "tool": tool,
            "args": args,
            "outcome": outcome(tool, payload, len(body)),
            "file": existing or archive,
            **({"untrusted": True} if untrusted_file(existing or archive) else {}),
        }
        content = current_read(workspace, payload) if tool == "read_file" else None
        key = (result.output["path"], content) if content is not None else None
        if key is not None and key not in shown:
            full = {**item, "content": content}
            # Half of what is left at most, so one long file does not push the other calls out.
            if len(json.dumps(full, ensure_ascii=False)) + 2 <= chars // 2:
                item = full
                shown.add(key)
        cost = len(json.dumps(item, ensure_ascii=False)) + 2
        if cost > chars:
            continue
        if existing is None and archive_result(workspace, archive, tool, payload, body) != archive:
            continue
        items.append(item)
        if selected is not None:
            selected.append(_effect_ref(row))
        chars -= cost
        if len(items) == 20:
            break
    return items
