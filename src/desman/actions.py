"""The bodies of DESMAN's task commands, shared by the CLI (`desman.cli`) and the chat's catalog
of commands (`desman.commands`, ADR 0003 §3).

Each step that reads or changes something is a function returning data; what the person sees
is printed by a separate function. Problems are `click.ClickException`s with a message for the
person: the CLI prints them and exits, the chat shows them and tells the interlocutor.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import click
from rich.text import Text

from desman import handover, knowledge, providers, task_files, ui
from desman.bench_self import TOTAL, Latest
from desman.config import ConfigError, open_config
from desman.core import db, operator
from desman.core.audit import AuditEntry, check_history, history
from desman.core.coordinator import REVIEW_TEST_TIMEOUT
from desman.core.models import Subtask
from desman.core.report import (
    InboxItem,
    ModelSuggestion,
    SubtaskReport,
    TaskReport,
    inbox,
    short_description,
    task_report,
    task_summaries,
)
from desman.core.states import Actor, SubtaskStatus, TaskStatus, allowed_targets
from desman.core.stats import Stats
from desman.core.store import StaleStateError, Store
from desman.core.tools import FILE_WRITE_TOOLS
from desman.core.workspace import PathEscapeError, Workspace, workspace_root_for
from desman.i18n import t, tn
from desman.llm import hub
from desman.result_prose import prose_key, unwrap

if TYPE_CHECKING:
    from desman.bench_code import CodeShare


def _newer_database(path: Path) -> click.ClickException:
    return click.ClickException(
        t(
            "The database at {path} was created by a newer DESMAN. "
            "Update DESMAN or set DESMAN_DATA_DIR to another directory.",
            path=path,
        )
    )


def open_user_db(db_path: Path | None = None) -> sqlite3.Connection:
    """Open the user's database and report schema errors at the interface boundary."""
    path = db_path or db.default_db_path()
    try:
        return db.open_db(path)
    except db.SchemaVersionError as e:
        raise _newer_database(path) from e
    except db.SchemaMismatchError as e:
        raise click.ClickException(str(e)) from e


def open_existing(db_path: Path | None) -> Store:
    """The store for commands that read tasks: they never create an empty database."""
    path = db_path or db.default_db_path()
    if not path.exists():
        raise click.ClickException(t("no database at {path} (nothing has run yet?)", path=path))
    return Store(open_user_db(path))


def find_task(store: Store, task: str) -> str:
    try:
        task_id: str = store.find_task(task)["id"]
    except LookupError as e:
        raise click.ClickException(str(e)) from e
    return task_id


def init_database(path: Path) -> int:
    """Create the database at `path` or bring it up to date; how many migrations ran."""
    conn = db.connect(path)
    try:
        applied = db.migrate(conn)
        db.verify_schema(conn)
    except db.SchemaVersionError as e:
        raise _newer_database(path) from e
    except db.SchemaMismatchError as e:
        raise click.ClickException(str(e)) from e
    finally:
        conn.close()
    return applied


def print_init(path: Path, applied: int) -> None:
    click.echo(
        tn(
            applied,
            "{path}: schema v{version} ({n} migration applied)",
            "{path}: schema v{version} ({n} migrations applied)",
            path=path,
            version=db.SCHEMA_VERSION,
        )
    )


# ── status, list ─────────────────────────────────────────────────────────────


def report_output(store: Store, report: TaskReport) -> dict[str, Any]:
    """Extra output only for completed tasks."""
    if report.status != TaskStatus.DONE:
        return {}
    root = workspace_root_for(store.conn)
    return {
        "result": store.final_result(report.id),
        "folder": str(task_files.folder(root, report.id)),
        "files": [
            {"path": f.path, "bytes": f.size}
            for f in task_files.listing(
                root, report.id, without_copy=store.self_base(report.id) is not None
            )
        ],
    }


def plain_math(text: str) -> str:
    """Make simple LaTeX readable, preserving code spans and ordinary dollar prices."""

    def convert(match: re.Match[str]) -> str:
        value = match.group()
        if value.startswith("`"):
            return value
        dollars = value.startswith("$")
        inner = value[2:-2] if value.startswith(("$$", r"\(", r"\[")) else value[1:-1]
        if dollars and not re.search(r"\\[A-Za-z]+|\^", inner):
            return value

        if not dollars and not re.search(
            r"\\(?:text|mathrm|textbf|frac|sqrt|times|cdot|div|approx|le|leq|ge|geq|ne|neq|pm|pi|infty|rightarrow|to|degree|textdegree)(?![A-Za-z])|\^|\d\s*[+*/×÷-]\s*\d",
            inner,
        ):
            return value

        def part(value: str) -> str:
            return "(" + value + ")" if re.search(r"\s|[+−*/×÷-]", value.strip()) else value

        inner = re.sub(r"\^(?:\{\\circ\}|\\circ)(?![A-Za-z])", "°", inner)
        for _ in range(8):
            previous = inner
            inner = re.sub(r"\\(?:text|mathrm|textbf)\{([^{}]*)\}", r"\1", inner)
            inner = re.sub(
                r"\\frac\{([^{}]*)\}\{([^{}]*)\}",
                lambda m: part(m[1]) + "/" + part(m[2]),
                inner,
            )
            inner = re.sub(r"\\sqrt\{([^{}]*)\}", lambda m: "√" + part(m[1]), inner)
            if previous == inner:
                break
        symbols = {
            "times": "×",
            "cdot": "·",
            "div": "÷",
            "approx": "≈",
            "le": "≤",
            "leq": "≤",
            "ge": "≥",
            "geq": "≥",
            "ne": "≠",
            "neq": "≠",
            "pm": "±",
            "pi": "π",
            "infty": "∞",
            "rightarrow": "→",
            "to": "→",
            "degree": "°",
            "textdegree": "°",
        }
        inner = re.sub(r"\\([A-Za-z]+)", lambda m: symbols.get(m[1], m[0]), inner)
        inner = re.sub(r"\\[,; ]", " ", inner).replace(r"\%", "%")
        superscripts = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
        inner = re.sub(
            r"\^(?:\{([0-9])\}|([0-9]))", lambda m: (m[1] or m[2]).translate(superscripts), inner
        )
        return re.sub(r"[ \t]+", " ", inner).strip()

    return re.sub(
        r"```[\s\S]*?```|`[^`\n]*`|\\\((?:(?!\n[ \t]*\n)[\s\S])*?\\\)|\\\[(?:(?!\n[ \t]*\n)[\s\S])*?\\\]|\$\$[^$]*?\$\$|(?<!\$)\$[^$\n]+\$(?!\$)",
        convert,
        text,
    )


def result_text(result: Any) -> str:
    """Render a result for people without changing its stored or JSON representation."""
    return re.sub("°{2,}", "°", plain_math(_result_text(result)))


def _result_extras(result: dict[str, Any], prose_key: str) -> dict[str, Any]:
    prose = result[prose_key]
    return {
        key: value
        for key, value in result.items()
        if key not in {prose_key, "formatted_from"}
        and not (
            key in {"files_written", "written_files", "files"}
            and isinstance(value, list)
            and all(isinstance(path, str) for path in value)
        )
        and not (key == "type" and isinstance(value, str) and len(value) <= 20)
        and not (isinstance(value, str) and len(value) >= 20 and value in prose)
    }


def _result_text(result: Any) -> str:
    """A result as the person reads it: its text when it has one, else indented key/value lines."""
    result = unwrap(result)
    if isinstance(result, dict):
        key = prose_key(result)
        if key is not None:
            rest = _result_extras(result, key)
            return str(result[key]) + ("\n" + _result_lines(rest) if rest else "")
    return _result_lines(result)


def result_file_texts(store: Store, report: TaskReport) -> list[tuple[str, str]]:
    """Small text deliverables omitted from a completed task's result, read through Workspace."""
    if report.status != TaskStatus.DONE:
        return []
    final = store.conn.execute(
        "SELECT id FROM subtasks WHERE task_id = ? AND parent_id IS NULL ORDER BY seq DESC LIMIT 1",
        (report.id,),
    ).fetchone()
    if final is None:
        return []
    written = set()
    for row in store.conn.execute(
        "SELECT details_json FROM audit_log WHERE subtask_id IN "
        "(SELECT id FROM subtasks WHERE id = ? OR parent_id = ?) "
        "AND action IN ('tool_called', 'tool_replayed') ORDER BY seq",
        (final[0], final[0]),
    ):
        detail = json.loads(row[0])
        if detail.get("tool") in FILE_WRITE_TOOLS and detail.get("ok") is True:
            path = detail.get("args", {}).get("path")
            if isinstance(path, str):
                written.add(str(PurePosixPath(path)))
    result = store.final_result(report.id)
    rendered = result_text(result) if result is not None else ""
    serialized = json.dumps(result, ensure_ascii=False)
    root = workspace_root_for(store.conn)
    texts = []
    copy = store.self_base(report.id) is not None
    for file in task_files.listing(root, report.id, without_copy=copy):
        if file.path not in written or file.size > 16000:
            continue
        if file.path not in serialized and len(rendered) >= 800:
            continue
        try:
            text = Workspace(root, report.id).read(file.path).decode("utf-8")
        except (OSError, PathEscapeError, UnicodeDecodeError):
            continue
        if (
            not text.strip()
            or "\0" in text
            or len(text) > 4000
            or len(text.splitlines()) > 40
            or text.strip() in rendered
        ):
            continue
        texts.append((file.path, text))
        if len(texts) == 2:
            break
    return texts


def _result_lines(value: Any, indent: str = "") -> str:
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                lines.append(f"{indent}{key}:\n{_result_lines(item, indent + '  ')}")
            else:
                text = _result_lines(item).replace("\n", "\n" + indent + "  ")
                lines.append(f"{indent}{key}: {text}")
        return "\n".join(lines)
    if isinstance(value, list):
        return "\n".join(
            indent
            + ("" if isinstance(item, str) and re.match(r"(?:\d+[.)]|[-*•]) ", item) else "- ")
            + _result_lines(item).replace("\n", "\n" + indent + "  ")
            for item in value
        )
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return indent + text.replace("\n", "\n" + indent)


def print_report(report: TaskReport, store: Store | None = None, *, chat: bool = False) -> None:
    click.echo(
        t(
            "Task {id}  {status}  ({done}/{total} done)",
            id=report.id,
            status=report.status,
            done=report.done,
            total=report.total,
        )
    )
    click.echo(t("Goal: {goal}", goal=one_line(report.goal, 200)))
    for sub in report.subtasks:
        line = f"  [{sub.seq}] {sub.status:<11}  {short_description(sub.description)}"
        notes = []
        if sub.part_of is not None:
            notes.append(t("part of {seq}", seq=sub.part_of))
        if sub.depends_on:
            notes.append(t("after {deps}", deps=", ".join(str(d) for d in sub.depends_on)))
        if sub.attempts.quality or sub.attempts.transient:
            notes.append(
                t(
                    "attempts q{quality}/t{transient}",
                    quality=sub.attempts.quality,
                    transient=sub.attempts.transient,
                )
            )
        if sub.lease_owner:
            notes.append(
                t("held by {owner} until {until}", owner=sub.lease_owner, until=sub.lease_until)
            )
        if sub.paused_until:
            notes.append(t("paused until {until}", until=sub.paused_until))
        if sub.reason and sub.status.value not in ("done", "running", "pending"):
            notes.append(one_line(ui.display_task_reason(sub.reason), 100))
        click.echo(line + (f"  ({'; '.join(notes)})" if notes else ""))
        review_tests = sub.review_tests
        if review_tests:
            if not review_tests.ran:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) did not run.",
                    attempt=review_tests.attempt,
                )
                if review_tests.missing_packages:
                    reasons = "; ".join(
                        t("needs package {name}, not installed in the sandbox", name=name)
                        for name in review_tests.missing_packages
                    )
                    test_line += " " + one_line(reasons, 1_000)
                elif review_tests.reason_not_run == "document parts work without tools":
                    test_line += " " + t("document parts work without tools")
                elif review_tests.reason_not_run:
                    test_line += " " + one_line(review_tests.reason_not_run, 1_000)
            elif review_tests.timed_out:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) timed out.",
                    attempt=review_tests.attempt,
                )
                if review_tests.hang:
                    test_line += " " + one_line(review_tests.hang, 250)
                else:
                    test_line += " " + t(
                        "The reviewer was asked for fewer or faster tests within the {seconds} s total limit.",
                        seconds=REVIEW_TEST_TIMEOUT,
                    )
            elif review_tests.stopped:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) stopped: {reason}",
                    attempt=review_tests.attempt,
                    reason=one_line(review_tests.stopped, 250),
                )
            elif review_tests.report_missing:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) produced no report.",
                    attempt=review_tests.attempt,
                )
            elif review_tests.report_unverified:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) could not be verified.",
                    attempt=review_tests.attempt,
                )
            elif review_tests.executor_setup_error:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}): the produced code failed to import: {reason}",
                    attempt=review_tests.attempt,
                    reason=one_line(review_tests.executor_setup_error, 250),
                )
            elif review_tests.collection_setup_error:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) could not collect or set up: {reason}",
                    attempt=review_tests.attempt,
                    reason=one_line(review_tests.collection_setup_error, 250),
                )
            elif review_tests.exit_code and review_tests.failed == review_tests.errors == 0:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) — pytest exited {exit_code}",
                    attempt=review_tests.attempt,
                    exit_code=review_tests.exit_code,
                )
            else:
                test_line = t(
                    "Reviewer's tests (attempt {attempt}) — passed: {passed}, failed: {failed}, errors: {errors}",
                    attempt=review_tests.attempt,
                    passed=review_tests.passed,
                    failed=review_tests.failed,
                    errors=review_tests.errors,
                )
            click.echo("      " + test_line)
        if hint := search_setup_hint(sub):
            click.echo("      " + hint)
        if sub.knowledge:
            click.echo("      " + t("knowledge: {paths}", paths=", ".join(sub.knowledge)))
    if store is not None and report.status == TaskStatus.DONE:
        output = report_output(store, report)
        result = output["result"]
        lines = [] if result is None else result_text(result).splitlines()
        if lines:
            click.echo("\n".join(lines))
        for path, text in result_file_texts(store, report):
            click.echo(t("{path}:", path=path))
            click.echo(text)
        if output["files"]:
            click.echo(t("Files in {folder}:", folder=output["folder"]))
            for file in output["files"]:
                click.echo(f"  {file['path']}")
    for item in report.handovers:
        click.echo(handover_status(item))
    if report.handovers and store is not None:
        command = "/handover" if chat else "desman handover"
        click.echo(
            t(
                "Review pending handovers with {command}.",
                command=f"{command} apply {store.short_id(report.id)}",
            )
        )
    for text in suggestion_lines(report.suggestions):
        click.echo(text)


def handover_status(item: handover.Pending) -> str:
    path = ui.confirmation_text(item.path)
    if item.last_failure is not None:
        return t(
            "Handover to {path} (last attempt failed: {reason})",
            path=path,
            reason=handover.reason_text(item.last_failure),
        )
    return t("Waiting for handover confirmation: {path}", path=path)


def suggestion_lines(suggestions: list[ModelSuggestion]) -> list[str]:
    """Models an executor suggested (ROADMAP 4.5b), with the command that adds one: nothing is
    downloaded until the person runs it (or says "yes" in the chat's window)."""
    if not suggestions:
        return []
    lines = [t("Suggested models (nothing is downloaded until you add one):")]
    for s in suggestions:
        lines.append(
            "  "
            + t(
                "[{seq}] {model} for {server}, {size}: {reason}",
                seq=s.seq,
                model=s.model,
                server=providers.find(s.server).name,
                size=hub.size_text(s.size),
                reason=one_line(s.reason, 200),
            )
        )
        if s.fits is False:
            lines.append(
                "    "
                + t("It does not fit in the free memory: it would run very slowly, or not at all.")
            )
        if s.gated:
            page = hub.Ref(s.model.split(":", 1)[0]).page
            lines.append(
                "    "
                + t(
                    "{model} is gated: accept its license at {url}, then add a Hugging Face "
                    "token with `desman keys add huggingface`.",
                    model=s.model,
                    url=page,
                )
            )
        command = f"desman models add {s.model} --server {s.server}"
        if ui.in_chat_output():
            command = f"`{command}`"
        lines.append("    " + t("To use it: {command}", command=command))
    return lines


def list_tasks(
    store: Store,
    *,
    status: TaskStatus | None,
    limit: int,
    subtasks: bool = False,
    all: bool = False,
) -> list[TaskReport]:
    """A consistent task list, with full subtask data only when requested."""
    with db.read_snapshot(store.conn):
        summaries = task_summaries(store, status=status, limit=limit, all=all)
        return [task_report(store, summary.id) for summary in summaries] if subtasks else summaries


def print_summaries(summaries: list[TaskReport], subtasks: bool = False) -> None:
    for summary in summaries:
        click.echo(
            f"{summary.id}  {summary.status:<11}  {summary.done:>3}/{summary.total:<3}  "
            f"{summary.created_at}  {one_line(summary.goal, 60)}"
            + ("  " + t("Pinned") if summary.pinned else "")
            + ("  " + t("paused") if summary.paused_at else "")
        )
        if subtasks:
            for sub in summary.subtasks:
                click.echo(f"  [{sub.seq}] {sub.status}  {short_description(sub.description)}")


def one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# ── audit ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TaskHistory:
    task_id: str
    goal: str
    status: TaskStatus
    entries: list[AuditEntry]
    problems: list[str]
    labels: dict[str, str]

    def as_json(self) -> dict[str, Any]:
        return {
            "task": {"id": self.task_id, "goal": self.goal, "status": self.status.value},
            "entries": [e.model_dump(mode="json") for e in self.entries],
            "problems": self.problems,
        }


def task_history(store: Store, task: str) -> TaskHistory:
    try:
        row = store.find_task(task)
    except LookupError as e:
        raise click.ClickException(str(e)) from e
    task_id = row["id"]
    with db.read_snapshot(store.conn):  # a worker may be committing meanwhile
        entries = [_redacted(e) for e in history(store.conn, task_id)]
        problems = check_history(store.conn, task_id)
        status = store.task_status(task_id)
        labels = {s.id: f"[{s.seq}] {s.description}" for s in store.list_subtasks(task_id)}
    return TaskHistory(task_id, row["goal"], status, entries, problems, labels)


def print_history(found: TaskHistory) -> None:
    click.echo(t("Task {id}  {status}", id=found.task_id, status=found.status.value))
    click.echo(t("Goal: {goal}", goal=found.goal))
    for entry in found.entries:
        click.echo(_format_entry(entry, found.labels))
    if found.problems:
        click.echo(t("History is incomplete:"), err=True)
        for problem in found.problems:
            click.echo(f"  {problem}", err=True)


def _redacted(entry: AuditEntry) -> AuditEntry:
    """Lease tokens let their holder act as the executor: show only enough to tell them apart."""
    lease = entry.details.get("lease")
    if not isinstance(lease, str):
        return entry
    return entry.model_copy(update={"details": {**entry.details, "lease": lease[:8] + "…"}})


def _format_entry(entry: AuditEntry, labels: dict[str, str]) -> str:
    label = labels.get(entry.subtask_id, entry.subtask_id) if entry.subtask_id else "task"
    label = " ".join(label.split())  # descriptions come from a planner and may span lines
    change = ""
    if entry.to_status is not None:
        change = f"{entry.from_status} -> {entry.to_status}"
    details = "  ".join(
        f"{key}={_short(value)}" for key, value in entry.details.items() if value not in ("", None)
    )
    return (
        f"{entry.seq:>5}  {entry.ts}  {label[:28]:<28}  {entry.actor:<9}  "
        f"{entry.action:<16}  {change:<22}  {details}".rstrip()
    )


def _short(value: Any, limit: int = 80) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())  # one line per entry, whatever the content
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ── inbox, operator decisions ────────────────────────────────────────────────


def search_setup_hint(item: SubtaskReport | InboxItem) -> str | None:
    """Explain the structured missing-engine escalation in the configured language."""
    if item.action == "tool_unavailable" and item.details.get("missing") == "search_engine":
        return t(
            "Set up a search engine for the whole web: `desman search setup` (SearXNG, on this computer) or a Tavily key in `desman config`."
        )
    return None


def print_inbox(items: list[InboxItem], hint: bool = True) -> None:
    if not items:
        click.echo(t("Nothing is waiting for you."))
        return
    for item in items:
        click.echo(
            f"{item.ref:<12} {item.status:<11}  {one_line(item.description, 50)}"
            f"  [{one_line(item.goal, 40)}]"
        )
        if item.reason:
            click.echo(f"{'':<12} {one_line(ui.display_task_reason(item.reason), 110)}")
        if setup := search_setup_hint(item):
            click.echo(" " * 12 + ui.chat_hint(setup))
    if hint:
        if ui.in_chat_output():
            click.echo(
                t(
                    "Decide here: /retry, /accept or /fail <ref> [--note TEXT], "
                    "the task continues after /retry or /accept.",
                )
            )
        else:
            click.echo(t("Decide with: desman retry|accept|fail <ref> [--note TEXT]"))


def choose_inbox(store: Store, session_id: str | None = None) -> dict[str, Any]:
    """Code-owned decision window, with optimistic versions from the displayed list."""
    waited = inbox(store)
    decisions: list[dict[str, Any]] = []
    try:
        while True:
            items = inbox(store)
            print_inbox(items, hint=False)
            if not items:
                break
            chosen = ui.select(
                t("Choose a subtask"),
                [
                    ui.Choice(
                        label=f"{i.ref}  {i.status}  {i.description}  [{i.goal}]",
                        value=i,
                        hint=ui.display_task_reason(i.reason or ""),
                    )
                    for i in items
                ]
                + [ui.Choice(label=t("Leave it for now"), value=None)],
            )
            if chosen is None:
                break
            action = ui.select(
                t("Choose a decision"),
                [
                    ui.Choice(label=t("Retry"), value="retry"),
                    ui.Choice(label=t("Accept"), value="accept"),
                    ui.Choice(label=t("Fail"), value="fail"),
                    ui.Choice(label=t("Back"), value=None),
                ],
            )
            if action is None:
                continue
            note = ""
            if action == "retry":
                note = ui.text(t("Optional guidance for the next attempt"))
            elif action == "fail":
                note = ui.text(t("Why did it fail?"))
            try:
                config = open_config().load()
            except ConfigError:
                config = None
            note = providers.redact_keys(note, config)[0]
            target = {
                "retry": SubtaskStatus.READY,
                "accept": SubtaskStatus.DONE,
                "fail": SubtaskStatus.FAILED,
            }[action]
            try:
                pending = prepare_decision(store, chosen.ref, target, chosen.version)
                decision = apply_decision(
                    store,
                    pending,
                    note.strip()
                    or (
                        "failed by operator"
                        if action == "fail"
                        else f"{action} requested by operator"
                    ),
                    f"operator_{action}",
                )
            except click.ClickException as e:
                ui.error(e.format_message())
                continue
            print_decision(decision)
            data = decision.as_json()
            decisions.append(data)
            operator.record(
                store.conn,
                "operator_command",
                {"command": action, "args": {"subtask": chosen.ref}, "args_private": ["note"]},
                session_id=session_id,
            )
    except (ui.Cancelled, click.Abort):
        pass  # Decisions already applied remain in the returned result.
    return {"waiting": [i.model_dump(mode="json") for i in waited], "decisions": decisions}


def print_waiting(items: list[InboxItem], hint: str) -> None:
    """Subtasks that came to wait for the operator while they were not asking (ROADMAP 5.1):
    a worker's terminal and the chat show them as they arrive. `hint`: how to decide there."""
    if not items:
        return
    ui.warn(
        tn(
            len(items),
            "{n} subtask waits for your decision:",
            "{n} subtasks wait for your decision:",
        )
    )
    for item in items:
        ui.out(
            Text(f"  {item.ref}  ", style="key")
            + Text(f"{item.status}  {one_line(item.description, 50)}  [{one_line(item.goal, 40)}]")
        )
        if item.reason:
            ui.note(f"    {one_line(ui.display_task_reason(item.reason), 110)}")
        if setup := search_setup_hint(item):
            ui.note(setup)
    ui.note(hint)


@dataclass(frozen=True)
class Pending:
    """A decision on a subtask, checked but not made: the subtask as the operator saw it."""

    sub: Subtask
    version: int
    target: SubtaskStatus


@dataclass(frozen=True)
class Decision:
    sub: Subtask
    to: SubtaskStatus
    task_status: TaskStatus
    short: str

    def as_json(self) -> dict[str, Any]:
        return {
            "subtask_id": self.sub.id,
            "task_id": self.sub.task_id,
            "from": self.sub.status.value,
            "to": self.to.value,
            "task_status": self.task_status.value,
        }


def prepare_decision(
    store: Store, ref: str, target: SubtaskStatus, if_version: int | None = None
) -> Pending:
    try:
        with db.read_snapshot(store.conn):  # the status and its version, read together
            sub = store.find_subtask(ref)
            version = store.status_version(sub.id)
    except LookupError as e:
        raise click.ClickException(str(e)) from e
    if if_version is not None and if_version != version:
        raise click.ClickException(
            t(
                "[{seq}] changed since version {seen} (now {version}, {status}): "
                "look again with `desman inbox`",
                seq=sub.seq,
                seen=if_version,
                version=version,
                status=sub.status,
            )
        )
    if target not in allowed_targets(sub.status, Actor.HUMAN):
        options = sorted(s.value for s in allowed_targets(sub.status, Actor.HUMAN))
        raise click.ClickException(
            t(
                "[{seq}] is {status}: the operator can move it to {options}, not {target}",
                seq=sub.seq,
                status=sub.status,
                options=", ".join(options) if options else t("nothing"),
                target=target,
            )
        )
    return Pending(sub, version, target)


def apply_decision(store: Store, pending: Pending, note: str, action: str) -> Decision:
    if action == "operator_fail":
        note = note.strip() or "failed by operator"
    sub = pending.sub
    try:
        # Not just "still in that status": unchanged since we looked (a retry that
        # re-escalated meanwhile is a newer situation the operator has not seen).
        moved = store.transition(
            sub.id,
            sub.status,
            pending.target,
            Actor.HUMAN,
            reason=note,
            action=action,
            expected_version=pending.version,
        )
    except StaleStateError as e:
        raise click.ClickException(t("it changed meanwhile, look again: {error}", error=e)) from e
    return Decision(sub, moved.status, store.task_status(sub.task_id), store.short_id(sub.task_id))


def print_decision(decision: Decision, *, resume_hint: bool = True) -> None:
    sub = decision.sub
    click.echo(f"[{sub.seq}] {short_description(sub.description)}: {sub.status} -> {decision.to}")
    if decision.task_status is TaskStatus.ACTIVE:
        if not resume_hint:
            return
        click.echo(
            ui.chat_hint(
                t("Task is active again. Continue with: desman resume {ref}", ref=decision.short)
            )
        )
    else:
        click.echo(t("Task is {status}.", status=decision.task_status))


# ── cancel ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Cancelled:
    task_id: str
    status: TaskStatus
    cancelled: list[str]

    def as_json(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "status": self.status.value, "cancelled": self.cancelled}


def cancel_task(store: Store, task_id: str, note: str) -> Cancelled:
    try:
        cancelled = store.cancel_task(task_id, reason=note)
    except StaleStateError as e:  # a run changed it meanwhile: nothing was cancelled
        raise click.ClickException(t("it changed meanwhile, try again: {error}", error=e)) from e
    return Cancelled(task_id, store.task_status(task_id), [s.id for s in cancelled])


def print_cancelled(result: Cancelled) -> None:
    click.echo(
        tn(
            len(result.cancelled),
            "Task {id}: {n} subtask cancelled, task is {status}",
            "Task {id}: {n} subtasks cancelled, task is {status}",
            id=result.task_id,
            status=result.status,
        )
    )


# ── stats ────────────────────────────────────────────────────────────────────


def stats_json(stats: Stats, code: list[CodeShare], checks: list[Latest]) -> dict[str, Any]:
    """`desman stats --json`: the stats of the window and, for all time, the code tasks'
    share solved by model (`desman bench code`)."""
    return stats.as_json() | {
        "code_bench": [asdict(share) for share in code],
        "self_checks": [asdict(check) for check in checks],
    }


def print_self_checks(checks: list[Latest]) -> None:
    table = ui.table(t("Model"), t("Latest check"), title=t("Checks on changing DESMAN’s own code"))
    verdicts = {
        "passed": t("Passed"),
        "failed": t("Did not pass"),
        "unfinished": t("Unfinished"),
    }
    for check in checks:
        table.add_row(
            Text(check.model),
            f"{verdicts[check.outcome]} · {check.solved}/{TOTAL} · {check.checked_at} · v{check.version}",
        )
    ui.out("")
    ui.out(table)


def print_code_shares(code: list[CodeShare]) -> None:
    table = ui.table(
        t("model"),
        t("solved"),
        t("tasks"),
        "%",
        t("runs"),
        title=t("Code tasks with hidden tests (newest set, all runs)"),
    )
    for share in code:
        table.add_row(
            Text(f"{share.provider}/{share.model}"),
            str(share.solved),
            str(share.cases),
            _share(share.solved, share.cases),
            str(share.runs),
        )
    ui.out("")
    ui.out(table)


def print_stats(
    stats: Stats,
    since: str,
    code: list[CodeShare] | None = None,
    checks: list[Latest] | None = None,
) -> None:
    """`desman stats` for the person (ROADMAP 5.2); `since` as they gave it (e.g. 7d, all).
    `code`: the code tasks' share solved by model, for all time (ROADMAP L.7)."""
    everything = since == "all"
    ui.out(
        Text(
            t("Stats (all time)") if everything else t("Stats (last {since})", since=since),
            style="bold accent",
        )
    )
    if stats.empty:
        ui.note(t("Nothing has run yet.") if everything else t("Nothing ran in that time."))
        if code:
            print_code_shares(code)
        if checks:
            print_self_checks(checks)
        return
    if stats.tasks:
        ui.out(
            tn(
                sum(stats.tasks.values()),
                "{n} task: {statuses}.",
                "{n} tasks: {statuses}.",
                statuses=_counts(stats.tasks),
            )
        )
    if (master := stats.modes.get("master")) is not None and master.tasks:
        table = ui.table(
            "",
            t("tasks"),
            t("done"),
            t("escalated"),
            t("calls per task"),
            t("tokens per task"),
            t("strong tokens per task"),
            title=t("Master vs cluster"),
        )
        for label, mode in ((t("Master module"), master), (t("Cluster"), stats.modes["cluster"])):
            table.add_row(
                label,
                str(mode.tasks),
                _share(mode.done, mode.tasks),
                str(mode.escalated),
                f"{mode.calls / mode.tasks:.1f}" if mode.tasks else "—",
                f"{(mode.prompt_tokens + mode.completion_tokens) / mode.tasks:.1f}"
                if mode.tasks
                else "—",
                f"{(mode.strong_prompt_tokens + mode.strong_completion_tokens) / mode.tasks:.1f}"
                if mode.tasks
                else "—",
            )
        ui.out(table)
    sub = stats.subtasks
    if sub.total:
        ui.out(
            t(
                "Subtasks: {total}. Done: {done}, on the first try: {first} ({share}).",
                total=sub.total,
                done=sub.done,
                first=sub.first_try,
                share=_share(sub.first_try, sub.done),
            )
        )
        ui.out(
            t(
                "Retried: {retried}, escalated to you: {escalated}, split into parts: {split}.",
                retried=sub.retried,
                escalated=sub.escalated,
                split=sub.split,
            )
        )
        if sub.delegated:
            ui.out(t("Master subtasks that delegated to the cluster: {n}.", n=sub.delegated))
    if stats.reviews:
        ui.out(t("Reviews: {verdicts}.", verdicts=_counts(stats.reviews)))
    if stats.failures:
        ui.out(t("Failures by kind: {kinds}.", kinds=_counts(stats.failures)))
    if stats.strategies:
        table = ui.table(t("strategy"), t("attempts"), t("accepted"), "%", title=t("Attempts"))
        for use in stats.strategies:
            table.add_row(
                use.strategy, str(use.started), str(use.accepted), _share(use.accepted, use.started)
            )
        ui.out("")
        ui.out(table)
    if stats.roles:
        table = ui.table(
            t("role"),
            t("calls"),
            t("failed"),
            t("tokens in"),
            t("tokens out"),
            title=t("Model calls by role"),
        )
        for role in stats.roles:
            table.add_row(
                role.role,
                str(role.calls),
                Text(str(role.failed), style="bad" if role.failed else "muted"),
                f"{role.prompt_tokens:,}",
                f"{role.completion_tokens:,}",
            )
        ui.out("")
        ui.out(table)
        table = ui.table(
            t("provider"),
            t("model"),
            t("calls"),
            t("failed"),
            t("limited"),
            t("tokens in"),
            t("tokens out"),
            t("average time"),
            title=t("Model calls by model"),
        )
        for m in stats.models:
            table.add_row(
                m.provider,
                m.model,
                str(m.calls),
                Text(str(m.failed), style="bad" if m.failed else "muted"),
                Text(str(m.limited), style="warn" if m.limited else "muted"),
                f"{m.prompt_tokens:,}",
                f"{m.completion_tokens:,}",
                f"{m.latency_ms / 1000:.1f} s",
            )
        ui.out("")
        ui.out(table)
    if code:
        print_code_shares(code)
    if checks:
        print_self_checks(checks)


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {n}" for name, n in counts.items())


def _share(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "-"


def task_change(
    store: Store, operation: str, task: str | None = None, *, targets: list[str] | None = None
) -> dict[str, Any]:
    """Shared operator task controls; bulk operations recheck pins at application time."""
    try:
        if (
            operation not in {"pin", "unpin", "pause", "hide"}
            or task is None
            and operation in {"pin", "unpin"}
        ):
            raise ValueError("unknown task operation")
        if task is None:
            only = set(targets) if targets is not None else None
            count = (
                store.hide_finished(only=only)
                if operation == "hide"
                else store.pause_unfinished(only=only)
            )
            return {"operation": operation, "count": count}
        task_id = find_task(store, task)
        if operation == "pin":
            changed = store.pin_task(task_id)
        elif operation == "unpin":
            changed = store.pin_task(task_id, False)
        elif operation == "hide":
            changed = store.hide_task(task_id)
        elif operation == "pause":
            changed = store.pause_task(task_id)
        else:
            raise ValueError("unknown task operation")
    except ValueError as e:
        raise click.ClickException(t("Cannot change this task: {error}", error=str(e))) from e
    return {"task": task_id, "operation": operation, "changed": changed}


# ── Continuing a task (ADR 0010) ─────────────────────────────────────────────


@dataclass(frozen=True)
class Continuation:
    """What `task extend` / `task redo` will do, checked before the person is asked."""

    task_id: str
    ask: str
    redo: Subtask | None = None


def prepare_continuation(
    store: Store, task: str | None, ask: str, redo: str | None
) -> Continuation:
    """The task to continue and how; problems are the person's to read (ClickException)."""
    ask = " ".join(ask.split())
    if not ask:
        raise click.ClickException(t("Say what to add or why the step is redone."))
    sub = None
    if redo is not None:
        try:
            sub = store.find_subtask(redo)
        except LookupError as e:
            raise click.ClickException(str(e)) from e
        if sub.status is not SubtaskStatus.DONE or sub.parent_id is not None:
            raise click.ClickException(
                t("Only a done step is redone; {ref} is {status}.", ref=redo, status=sub.status)
            )
        task_id = sub.task_id
    else:
        task_id = find_task(store, task or "")
    row = store.find_task(task_id)
    if row["origin"] != "local":
        raise click.ClickException(t("A job lent by desman-global is not continued here."))
    if store.task_status(task_id) is TaskStatus.CANCELLED:
        raise click.ClickException(t("A cancelled task is not continued."))
    if store.self_base(task_id) is not None:  # its proposal holds the diff it had (SC.2)
        made = store.conn.execute(
            "SELECT id FROM proposals WHERE task_id = ?", (task_id,)
        ).fetchone()
        if made is not None:
            raise click.ClickException(
                t(
                    "Task {ref} already became proposal {id}: start a new change with "
                    "desman run --self.",
                    ref=store.short_id(task_id),
                    id=made[0],
                )
            )
    last = [s for s in store.list_subtasks(task_id) if s.parent_id is None][-1]
    if last.status is not SubtaskStatus.DONE:  # new work starts from the result
        raise click.ClickException(
            t(
                "Task {ref} is continued once its result is done; decide what waits for you "
                "first (retry, accept or fail).",
                ref=store.short_id(task_id),
            )
        )
    return Continuation(task_id, ask, sub)


def show_master(provider: str, model: str) -> None:
    ui.note(t("Master module: {provider} · {model}", provider=provider, model=model))


def continue_task(
    store: Store,
    llm: Any,
    pending: Continuation,
    *,
    limit: int | None,
    by: str,
    tree: tuple[knowledge.Node, ...] | None = None,
    master_ready: bool = False,
    no_master: str | None = None,
) -> tuple[list[str], str | None]:
    """Plan the new subtasks with the model (the template if it fails) and add them to the
    task. `by`: who asked ("person" or "proposal"). Returns the new ids and why the model's
    plan was not used, if it was not."""
    from desman.planner import Planned, continuation, master_plan, must_run

    task = store.find_task(pending.task_id)
    subtasks = [s for s in store.list_subtasks(pending.task_id) if s.parent_id is None]
    was_master = any(s.master for s in subtasks)
    if was_master and master_ready:
        redo = pending.redo
        goal = f"Redo step {redo.seq} ({redo.description}): {pending.ask}" if redo else pending.ask
        planned = Planned(master_plan(goal, task["priority"]), "master")
    else:
        if was_master:
            ui.warn(
                t(
                    "No model is ready for a master module, so the continuation is planned for "
                    "the cluster: {why}",
                    why=no_master or t("No model ready for a master module."),
                )
            )
        planned = continuation(
            llm,
            task["goal"],
            [(s.seq, s.description, s.status.value) for s in subtasks],
            pending.ask,
            redo=pending.redo.seq if pending.redo else None,
            priority=task["priority"],
            limit=limit,
            tree=knowledge.task_tree() if tree is None else tree,
            clock=store.clock,
        )
    last = subtasks[-1].id
    basis = [last] + ([pending.redo.id] if pending.redo and pending.redo.id != last else [])
    # A result that had to rest on a real run still has to (`planner.must_run`).
    spec = must_run(planned.spec) if subtasks[-1].runs_code else planned.spec
    try:
        ids = store.extend(
            pending.task_id,
            spec.subtasks,
            basis,
            details={
                **planned.details(),
                "by": by,
                ("redo" if pending.redo else "add"): pending.redo.id
                if pending.redo
                else pending.ask,
                **({"why": pending.ask} if pending.redo else {}),
            },
        )
    except (ValueError, LookupError) as e:  # cancelled or changed while it was planned
        raise click.ClickException(
            t("Task {ref} was not continued: {error}", ref=store.short_id(pending.task_id), error=e)
        ) from e
    return ids, planned.error
