"""Collect, redact and fit full diagnostic reports (ADR 0022)."""

from __future__ import annotations

import json
import platform
import shutil
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

import click

from desman import __version__, net, providers
from desman.config import Config
from desman.core import db, diag
from desman.core.sandbox import find_docker, find_wsl
from desman.core.sessions import Sessions
from desman.core.store import MIN_ID_PREFIX, AmbiguousIdError, NotFoundError, Store
from desman.global_cli import _refuse_secrets, _report_ready, _sign_report, report_commit
from desman.i18n import t
from desman.net import protocol as p
from desman.net.sign import canonical


def _rows(conn: sqlite3.Connection, query: str, *args: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(query, args)]


def _decoded(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for row in rows:
        row["details"] = json.loads(row.pop("details_json"))
    return rows


def _model_calls(
    conn: sqlite3.Connection, ref: str, *, session: bool = False
) -> list[dict[str, Any]]:
    where = "task_id IS NULL AND session_id = ?" if session else "task_id = ?"
    return _rows(
        conn,
        f"""SELECT at, subtask_id, role, provider, model, http_status, error_kind,
           CASE WHEN error_kind IS NULL THEN 'ok' ELSE 'failed' END AS status,
           prompt_tokens, completion_tokens, latency_ms FROM model_calls
           WHERE {where} ORDER BY seq""",
        ref,
    )


def _task(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    task_id = row["id"]
    task = {field: row[field] for field in ("id", "goal", "priority", "tools", "created_at")}
    task["status"] = Store(conn).task_status(task_id).value
    task["subtasks"] = _rows(
        conn,
        """SELECT s.id, s.description, s.kind, s.status, s.attempts_quality, s.attempts_transient,
           coalesce(length(CAST(s.checkpoint_json AS BLOB)), 0) AS checkpoint_size,
           (SELECT content_json FROM artifacts a WHERE a.subtask_id = s.id AND a.kind = 'result'
            AND (s.accepted_attempt IS NULL OR a.attempt = s.accepted_attempt)
            ORDER BY a.attempt DESC LIMIT 1) AS result
           FROM subtasks s WHERE s.task_id = ? ORDER BY s.seq""",
        task_id,
    )
    task["audit_log"] = _decoded(
        _rows(conn, "SELECT * FROM audit_log WHERE task_id = ? ORDER BY seq", task_id)
    )
    task["model_calls"] = _model_calls(conn, task_id)
    task["effects"] = _rows(
        conn,
        """SELECT e.subtask_id, e.execution, e.ordinal, e.tool, e.state, e.result_json AS result,
           e.continuation_json AS continuation, e.started_at, e.finished_at
           FROM effects e JOIN subtasks s ON s.id = e.subtask_id WHERE s.task_id = ?
           ORDER BY e.started_at, e.subtask_id, e.execution, e.ordinal""",
        task_id,
    )
    for sub in task["subtasks"]:
        if sub["result"] is not None:
            sub["result"] = json.loads(sub["result"])
    for effect in task["effects"]:
        continuation = effect.pop("continuation")
        arguments = json.loads(continuation).get("args") if continuation else None
        if isinstance(arguments, str):
            with suppress(ValueError):
                arguments = json.loads(arguments)
        effect["arguments"] = arguments
        if effect["result"] is not None:
            effect["result"] = json.loads(effect["result"])
    task["artifacts"] = _rows(
        conn,
        """SELECT a.id, a.subtask_id, a.kind, coalesce(a.path, a.kind) AS name, a.attempt,
           length(CAST(a.content_json AS BLOB)) AS size
           FROM artifacts a JOIN subtasks s ON s.id = a.subtask_id
           WHERE s.task_id = ? ORDER BY s.seq, a.attempt, a.id""",
        task_id,
    )
    return task


def _config(config: Config) -> dict[str, Any]:
    summary = config.model_dump(
        mode="json",
        include={
            "language",
            "permissions",
            "tuning",
            "personalize",
            "behaviour",
            "diagnostics",
        },
    )
    summary["settings"] = sorted(config.settings)
    summary["providers"] = {
        provider.name: len(keys)
        for provider in providers.PROVIDERS + providers.SERVICES
        if provider.key_env and (keys := config.keys(provider.key_env))
    }
    summary["local_models"] = {
        provider.name: config.settings[provider.model_env]
        for provider in providers.PROVIDERS
        if provider.model_env and config.settings.get(provider.model_env)
    }
    summary["network"] = {"enabled": config.network.enabled, "registry": net.registry(config)}
    return summary


def resolve_session(conn: sqlite3.Connection, ref: str | None) -> dict[str, Any]:
    ref = (ref or "").strip()
    if len(ref) < MIN_ID_PREFIX:
        raise click.ClickException(t("No session matches {id}.", id=ref))
    matches = _rows(
        conn,
        "SELECT id, created_at, title, temporary FROM sessions WHERE deleted_at IS NULL AND substr(id, 1, ?) = ?",
        len(ref),
        ref,
    )
    if not matches:
        raise click.ClickException(t("No session matches {id}.", id=ref))
    if len(matches) > 1:
        raise click.ClickException(t("More than one session matches {id}.", id=ref))
    return matches[0]


def build(
    conn: sqlite3.Connection,
    config: Config,
    scope: p.DiagnosticScope,
    ref: str | None,
    text: str = "",
    *,
    temporary_session: str | None = None,
) -> tuple[p.SignedReport, Path | None]:
    _report_ready(config)
    if len(text) > 4000:
        raise click.ClickException(t("This report cannot be sent: invalid contents."))
    now = datetime.now(UTC)
    session_id = task_id = operator_session_id = None
    with db.read_snapshot(conn):
        temporary = False
        session = None
        if scope == "chat":
            if ref is None:
                latest = Sessions(conn).latest()
                ref = latest.id if latest else None
            session = resolve_session(conn, ref)
            session_id = operator_session_id = session["id"]
            temporary = bool(session.pop("temporary"))
            if temporary and session_id != temporary_session:
                raise click.ClickException(t("Select a non-temporary chat session."))
            start = session["created_at"]
            session["messages"] = _rows(
                conn,
                "SELECT seq, role, kind, text, at, task_id FROM messages WHERE session_id = ? ORDER BY seq",
                session_id,
            )
            session["title"] = session["title"] or (
                session["messages"][0]["text"] if session["messages"] else ""
            )
            session["chat_turns"] = _rows(
                conn,
                """SELECT c.* FROM chat_turns c JOIN messages m ON m.seq = c.user_seq
                   WHERE m.session_id = ? ORDER BY c.user_seq""",
                session_id,
            )
            session["model_calls"] = _model_calls(conn, session_id, session=True)
            task_rows = conn.execute(
                "SELECT * FROM tasks WHERE session_id = ? AND origin != 'network' ORDER BY created_at, id",
                (session_id,),
            ).fetchall()
        else:
            try:
                row = Store(conn).find_task(ref or "")
            except AmbiguousIdError as exc:
                raise click.ClickException(
                    t("More than one item matches. Give more of the ID.")
                ) from exc
            except NotFoundError as exc:
                raise click.ClickException(t("No task matches {id}.", id=ref or "")) from exc
            if (
                row["origin"] == "network"
                or conn.execute(
                    "SELECT 1 FROM sessions WHERE id = ? AND temporary = 1", (row["session_id"],)
                ).fetchone()
            ):
                raise click.ClickException(t("No task matches {id}.", id=ref or ""))
            task_id, start = row["id"], row["created_at"]
            operator_session_id = row["session_id"]
            task_rows = [row]
        since = db.parse_iso(start) - timedelta(minutes=10)
        window = (db.to_iso(since), db.to_iso(now))
        operator_rows = _decoded(
            _rows(
                conn,
                """SELECT * FROM operator_log WHERE ts BETWEEN ? AND ?
                   AND (session_id = ? OR session_id IS NULL) ORDER BY seq""",
                *window,
                operator_session_id,
            )
        )
        for entry in operator_rows:
            if entry["session_id"] is None:
                details = entry["details"]
                entry["details"] = {"command": details["command"]} if "command" in details else {}
            elif entry["action"] == "handover_decided":
                entry["details"].pop("resolved", None)
        data = {
            "meta": {
                "version": __version__,
                "commit": report_commit(),
                "python": platform.python_version(),
                "system": f"{platform.system()} {platform.release()}"[:200],
                "language": config.language,
                "data_schema": db.schema_version(conn),
                "config_schema": config.schema_version,
                "at": db.to_iso(now),
                "text": text,
                "scope": scope,
                "id": str(session_id or task_id)[:8],
            },
            "config": _config(config),
            "environment": {
                "bwrap": shutil.which("bwrap") is not None,
                "wsl": find_wsl() is not None,
                "docker": find_docker() is not None,
                "searxng": bool(config.settings.get("SEARXNG_URL")),
            },
            "session": session,
            "tasks": [_task(conn, row) for row in task_rows],
            "operator_log": operator_rows,
            "network_log": _decoded(
                _rows(
                    conn, "SELECT * FROM network_log WHERE ts BETWEEN ? AND ? ORDER BY seq", *window
                )
            ),
            "journal": (
                diag.read(
                    since, {session_id} if session_id else set(), {r["id"] for r in task_rows}
                )
                if config.diagnostics
                else []
            ),
        }
    try:
        content = p.DiagnosticContent.model_validate(
            diag.redact(data, config, diag.secrets(config))
        )
    except (ValueError, RecursionError):
        raise click.ClickException(t("This report cannot be sent: invalid contents.")) from None
    if content.session is not None and content.session.title is not None:
        content = content.model_copy(
            update={
                "session": content.session.model_copy(
                    update={"title": _preview_label(content.session.title)}
                )
            }
        )
    for task in content.tasks:
        for sub in task.subtasks:
            if sub["result"] is not None:
                sub["result"] = json.dumps(sub["result"], ensure_ascii=False)[:2000]
        for effect in task.effects:
            for name in ("arguments", "result"):
                if effect[name] is not None:
                    text = effect[name]
                    if not isinstance(text, str):
                        text = json.dumps(text, ensure_ascii=False)
                    effect[name] = text[:1000]
    _refuse_secrets(config, content)
    report = _fit(content)
    signed = _sign_report(config, report, None)
    _prune_reports(now - timedelta(days=7))
    if temporary:
        return signed, None
    path = write_private(
        f"report-{report.content_sha256[:12]}.json", canonical(content.model_dump(mode="json"))
    )
    return signed, path


def _prune_reports(cutoff: datetime) -> None:
    folder = db.data_dir() / "reports"
    oldest = cutoff.timestamp()
    with suppress(OSError):
        for path in folder.iterdir():
            if not (path.name.startswith(("report-", "pending-")) and path.suffix == ".json"):
                continue
            with suppress(OSError):
                if path.lstat().st_mtime < oldest:
                    path.unlink()


def write_private(name: str, data: bytes) -> Path:
    from tempfile import NamedTemporaryFile

    folder = db.data_dir() / "reports"
    try:
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.mkdir(exist_ok=True, mode=0o700)
        with NamedTemporaryFile(dir=folder, delete=False) as out:
            temporary = Path(out.name)
            try:
                out.write(data)
                out.close()
                temporary.replace(folder / name)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise click.ClickException(t("This report cannot be saved.")) from exc
    return folder / name


def _fit(content: p.DiagnosticContent) -> p.DiagnosticReport:
    def fits() -> p.DiagnosticReport | None:
        try:
            payload, sha = p.pack(content)
        except ValueError:
            return None
        if len(payload) > p.MAX_BODY:
            return None
        report = p.DiagnosticReport(
            **content.meta.model_dump(
                include={"version", "commit", "python", "system", "language", "scope"}
            ),
            payload=payload,
            content_sha256=sha,
        )
        wire = p.SubmitReport(
            signed=p.SignedReport(report=report, signer="0" * 64, signature="A" * 86 + "==")
        )
        return report if len(wire.model_dump_json().encode()) <= p.MAX_BODY else None

    def trim(name: str, size: int, remove: Callable[[int], None]) -> p.DiagnosticReport | None:
        if not size:
            return None
        floor, ceiling = 1, size
        remove(size)
        content.truncated[name] = size
        best = fits()
        if best is None:
            return None
        while floor < ceiling:
            count = (floor + ceiling) // 2
            remove(count)
            content.truncated[name] = count
            candidate = fits()
            if candidate is None:
                floor = count + 1
            else:
                ceiling, best = count, candidate
        remove(ceiling)
        content.truncated[name] = ceiling
        return best

    effects = [
        (effect, field, effect[field])
        for task in content.tasks
        for effect in task.effects
        for field in ("arguments", "result")
        if effect[field] is not None
    ]
    call_lists = [task.model_calls for task in content.tasks]
    if content.session is not None:
        call_lists.insert(0, content.session.model_calls)
    calls = [(rows, rows[:]) for rows in call_lists]
    messages = content.session.messages if content.session is not None else []

    def remove_effects(count: int) -> None:
        for index, (effect, field, value) in enumerate(effects):
            effect[field] = None if index < count else value

    def remove_calls(count: int) -> None:
        for target, saved in calls:
            target[:] = saved[count:]
            count = max(0, count - len(saved))

    def trim_field(name: str, rows: list[dict[str, Any]], field: str) -> p.DiagnosticReport | None:
        saved = [(row, row[field]) for row in rows if row.get(field) is not None]

        def remove(count: int) -> None:
            for index, (row, value) in enumerate(saved):
                if index < count:
                    row.pop(field, None)
                else:
                    row[field] = value

        return trim(name, len(saved), remove)

    def trim_rows(name: str, rows: list[Any]) -> p.DiagnosticReport | None:
        saved = rows[:]
        return trim(name, len(saved), lambda count: rows.__setitem__(slice(None), saved[count:]))

    report = (
        fits()
        or trim_rows("journal", content.journal)
        or trim("effect_texts", len(effects), remove_effects)
        or trim("model_calls", sum(len(saved) for _, saved in calls), remove_calls)
        or trim_rows("messages", messages)
        or trim_field(
            "audit_details", [row for task in content.tasks for row in task.audit_log], "details"
        )
        or trim_field(
            "subtask_results", [row for task in content.tasks for row in task.subtasks], "result"
        )
        or (content.session and trim_rows("chat_turns", content.session.chat_turns))
        or trim_rows("operator_log", content.operator_log)
        or trim_rows("network_log", content.network_log)
        or (trim_rows("tasks", content.tasks) if content.meta.scope == "chat" else None)
    )
    if report is None:
        raise click.ClickException(t("This report is too large to send."))
    return report


def preview_path(report: p.DiagnosticReport) -> Path:
    return db.data_dir() / "reports" / f"report-{report.content_sha256[:12]}.json"


def preview_details(report: p.DiagnosticReport) -> dict[str, Any]:
    return _preview_details(report, p.unpack(report))


def _preview_details(report: p.DiagnosticReport, content: p.DiagnosticContent) -> dict[str, Any]:
    session = content.session
    return {
        "counts": {
            "messages": len(session.messages) if session is not None else 0,
            "tasks": len(content.tasks),
            "journal": len(content.journal),
            "audit": sum(len(task.audit_log) for task in content.tasks),
            "calls": sum(len(task.model_calls) for task in content.tasks)
            + (len(session.model_calls) if session is not None else 0),
            "effects": sum(len(task.effects) for task in content.tasks),
            "artifacts": sum(len(task.artifacts) for task in content.tasks),
        },
        "sizes": {
            "raw": len(canonical(content.model_dump(mode="json"))),
            "packed": len(report.payload),
        },
        "truncated": content.truncated,
        "path": str(preview_path(report)),
    }


def _preview_label(text: str) -> str:
    visible = (
        char for char in text if unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
    )
    return "".join(islice(visible, 60))


def preview(report: p.DiagnosticReport, *, keep_file: bool = True) -> list[str]:
    content = p.unpack(report)
    session = content.session
    if session is not None:
        title = session.title
        if title is None:
            title = str(session.messages[0].get("text", "")) if session.messages else ""
        subject = t("Chat {id}: {title}", id=content.meta.id, title=_preview_label(title))
    else:
        goal = content.tasks[0].goal if content.tasks else ""
        subject = t("Task {id}: {goal}", id=content.meta.id, goal=_preview_label(goal))
    details = _preview_details(report, content)
    counts = details["counts"]
    lines = [
        subject,
        t(
            "Messages: {messages}. Tasks: {tasks}. Journal entries: {journal}.",
            messages=counts["messages"],
            tasks=counts["tasks"],
            journal=counts["journal"],
        ),
        t(
            "Audit entries: {audit}. Model calls: {calls}. Tool effects: {effects}. Artifacts: {artifacts}.",
            audit=counts["audit"],
            calls=counts["calls"],
            effects=counts["effects"],
            artifacts=counts["artifacts"],
        ),
        t(
            "Report size: {raw} bytes uncompressed, {packed} bytes encoded.",
            **details["sizes"],
        ),
        t("Omitted entries: {counts}.", counts=json.dumps(details["truncated"], sort_keys=True)),
    ]
    if keep_file:
        lines.append(t("Preview file: {path}", path=details["path"]))
    return lines
