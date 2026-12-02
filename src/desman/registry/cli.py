"""`desman-registry`: the registry on the owner's server (ADR 0004; ROADMAP G.4, G.6, G.7b).

`serve` answers nodes; `assign` and `revoke` sign records with the root key; `backup` copies
the database; `nodes` and `log` show what the registry knows and did. The operator's work
(G.6): `job add` signs a job with the operator's key, `jobs`, `job show` and `inbox` show them,
`job settle` decides one that waits for a person, `owner` says whose node is whose (a result is
rechecked by another owner's node). Clusters (ADR 0006, T.4b): `appointer create` makes the key
the registry appoints cluster operators with, `cluster add` signs a goal for a cluster, `clusters`
and `cluster show` say where each is (and why one waits), `cluster settle` decides one in the
inbox. `trust sign` signs the trust list with the root (G.6c):
without one in its term nodes take no work, so sign it again before it ends (a timer). Non-interactive, like every subcommand. It reads no `config.json`: its directory is `--dir` (or
$DESMAN_REGISTRY_DIR), its language $DESMAN_REGISTRY_LANGUAGE.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import click
from pydantic import ValidationError
from rich.text import Text

from desman import i18n, ui
from desman.core import db
from desman.core.models import Kind
from desman.i18n import t, tn
from desman.net import protocol, sign
from desman.registry import admin, checks, clusters, moderation, releases, server, store, work
from desman.registry import operators as activity
from desman.stdio import configure_output

LANGUAGE_ENV: Final = "DESMAN_REGISTRY_LANGUAGE"
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")


class RegistryGroup(click.Group):
    """Switches to $DESMAN_REGISTRY_LANGUAGE before Click reads the arguments."""

    def main(self, *args: Any, **kwargs: Any) -> Any:
        configure_output()
        code = os.environ.get(LANGUAGE_ENV, "en")
        i18n.set_language(code if code in i18n.CATALOGS else "en")
        i18n.translate_commands(self)
        return super().main(*args, **kwargs)

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except sqlite3.Error as e:
            # e.g. a read during an update's recovery, on a schema this code does not know
            raise click.ClickException(
                t("The registry database reported an error: {error}", error=str(e))
            ) from e


def _now() -> datetime:
    return datetime.now(UTC)


def _dir(ctx: click.Context) -> Path:
    found: Path = ctx.obj
    return found


def _fail(e: admin.AdminError) -> click.ClickException:
    return click.ClickException(str(e))


@click.group(cls=RegistryGroup)
@click.option(
    "--dir",
    "directory",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="The registry's directory: database and keys (default: $DESMAN_REGISTRY_DIR or ~/.local/share/desman-registry).",
)
@click.pass_context
def cli(ctx: click.Context, directory: Path | None) -> None:
    """desman-registry: the registry of desman-global, run on the owner's server."""
    ctx.obj = store.default_dir() if directory is None else directory


@cli.command()
@click.option(
    "--host",
    default=server.DEFAULT_HOST,
    show_default=True,
    help="Address to listen on; keep 127.0.0.1 behind the reverse proxy that gives TLS.",
)
@click.option(
    "--port",
    default=server.DEFAULT_PORT,
    show_default=True,
    type=click.IntRange(0, 65535),
    help="Port to listen on.",
)
@click.pass_context
def serve(ctx: click.Context, host: str, port: int) -> None:
    """Answer nodes until stopped (plain HTTP: TLS is the reverse proxy's)."""
    path = _dir(ctx) / store.DB_NAME
    _open_registry(path).close()
    httpd = server.make_server(server.Registry(path), host, port)
    address = f"http://{host}:{httpd.server_port}"
    ui.ok(t("desman-registry listens on {address} (Ctrl+C stops it).", address=address))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


@cli.command()
@click.argument("dest", type=click.Path(dir_okay=False, path_type=Path))
@click.pass_context
def backup(ctx: click.Context, dest: Path) -> None:
    """Copy the database to DEST while the server runs."""
    try:
        admin.backup(_dir(ctx) / store.DB_NAME, dest)
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(t("Backup written: {path}", path=str(dest)))


def _root_option(command: Any) -> Any:
    return click.option(
        "--root-key",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="The root's private key (default: root.key in the registry's directory).",
    )(command)


def _open(ctx: click.Context, root_key: Path | None) -> tuple[Any, sign.NodeKey]:
    directory = _dir(ctx)
    root = admin.load_root_key(directory / store.ROOT_KEY if root_key is None else root_key)
    return _open_db(ctx), root


@cli.command()
@click.argument("public_key", required=False, type=str)
@click.option(
    "--scope",
    "scopes",
    multiple=True,
    type=click.Choice([s.value for s in sign.Scope]),
    help="What the operator may sign; repeat for several (default: tasks and moderation).",
)
@click.option(
    "--days",
    default=admin.ASSIGNMENT_DAYS,
    show_default=True,
    type=click.IntRange(min=1),
    help="How long the assignment lasts.",
)
@_root_option
@click.pass_context
def assign(
    ctx: click.Context,
    public_key: str | None,
    scopes: tuple[str, ...],
    days: int,
    root_key: Path | None,
) -> None:
    """Assign an operator, signed by the root: the key in PUBLIC_KEY (a PEM file or base64 text), or the
    registry's own operator key (created on first use)."""
    try:
        conn, root = _open(ctx, root_key)
        try:
            operator = (
                admin.operator_key(_dir(ctx) / store.OPERATOR_KEY)
                if public_key is None
                else admin.assignment_key(public_key)
            )
            wanted = {sign.Scope(s) for s in scopes} or set(sign.DEFAULT_SCOPES)
            done = admin.assign(conn, root, operator, wanted, days=days, now=_now())
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(
        t(
            "Operator {fingerprint} assigned ({scopes}) until {date}.",
            fingerprint=done.operator,
            scopes=", ".join(done.scopes),
            date=done.expires_at.date().isoformat(),
        )
    )


@cli.command()
@click.argument("fingerprint")
@click.option("--reason", default="", help="Why, kept in the record (at most 500 characters).")
@click.option("--keep-work", is_flag=True, help="Keep the operator’s open work.")
@_root_option
@click.pass_context
def revoke(
    ctx: click.Context, fingerprint: str, reason: str, root_key: Path | None, keep_work: bool
) -> None:
    """Revoke a key (a node's or an operator's), signed by the root."""
    if not _FINGERPRINT.match(fingerprint):
        raise click.BadParameter(
            t("Not a key's fingerprint (64 hex digits): {key}", key=fingerprint),
            param_hint="FINGERPRINT",
        )
    if len(reason) > 500:
        raise click.BadParameter(
            t("The reason is longer than 500 characters."), param_hint="--reason"
        )
    try:
        conn, root = _open(ctx, root_key)
        try:
            done = admin.revoke_with_counts(
                conn, root, fingerprint, reason, now=_now(), keep_work=keep_work
            )
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(
        t("Revoked {fingerprint}: nodes refuse it from their next poll.", fingerprint=fingerprint)
    )

    if done.jobs:
        ui.note(tn(done.jobs, "Dropped {n} job.", "Dropped {n} jobs."))
    if done.cluster_tasks:
        ui.note(tn(done.cluster_tasks, "Dropped {n} cluster task.", "Dropped {n} cluster tasks."))


def _json_option(command: Any) -> Any:
    return click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")(command)


def _operator_table(rows: tuple[activity.Summary, ...], *, full: bool = False) -> None:
    table = (
        ui.table(t("Details"), "")
        if full
        else ui.table(t("Fingerprint"), t("Status"), t("Details"), t("Last request"))
    )
    for column in table.columns:
        column.overflow = "fold"
    if not full:
        table.columns[0].min_width = 16
    states = {
        "active": t("active"),
        "expired": t("expired"),
        "revoked": t("revoked"),
        "not_yet": t("not yet in term"),
        "invalid": t("invalid assignment"),
    }
    for row in rows:
        marks = []
        if row.registry_key:
            marks.append(t("Registry key"))
        if row.appointer:
            marks.append(t("Appointer"))
        last = row.last_request
        request = "" if last is None else f"{last.ts}\n{last.action}"
        fields = (
            (t("Scopes"), ", ".join(row.scopes)),
            (t("Jobs"), str(row.jobs)),
            (t("Cluster tasks"), str(row.cluster_tasks)),
            (t("Writes"), str(row.writes)),
            (t("Refusals"), str(row.refusals)),
            (t("Complaint reads"), str(row.complaint_reads)),
        )
        if full:
            for label, value in (
                (t("Fingerprint"), row.fingerprint),
                (t("Status"), states[row.state]),
                (t("Role"), ", ".join(marks)),
                (t("Issued"), row.issued_at),
                (t("Expires"), row.expires_at),
                (t("Last request"), request),
                *fields,
            ):
                table.add_row(label, Text(value))
        else:
            fingerprint = "\n".join((row.fingerprint[:16], *marks))
            term = f"{states[row.state]}\n{t('Issued')} {row.issued_at}\n{t('Expires')} {row.expires_at}"
            details = "\n".join(f"{label}: {value}" for label, value in fields)
            table.add_row(Text(fingerprint), Text(term), Text(details), Text(request))
    ui.out(table)


def _own_operator(ctx: click.Context) -> str | None:
    path = _dir(ctx) / store.OPERATOR_KEY
    return admin.load_operator_key(path).fingerprint if path.exists() else None


@cli.group(invoke_without_command=True)
@_json_option
@click.pass_context
def operators(ctx: click.Context, as_json: bool) -> None:
    """List operator keys and their activity."""
    if ctx.invoked_subcommand is not None:
        return
    try:
        with closing(_read_db(ctx)) as conn:
            rows = activity.summaries(conn, _root(), _now(), _own_operator(ctx))
    except admin.AdminError as e:
        raise _fail(e) from e
    if as_json:
        click.echo(json.dumps([asdict(row) for row in rows], ensure_ascii=False))
    elif rows:
        _operator_table(rows)
    else:
        ui.note(t("No operator keys have been assigned."))


def _operator_usage(rows: tuple[activity.Usage, ...], *, cluster: bool = False) -> None:
    table = ui.table(
        t("Status"),
        t("Cluster tasks") if cluster else t("Jobs"),
        t("Leases"),
        t("Results"),
        t("Verdicts"),
        t("Cluster results"),
        t("Nodes"),
    )
    for column in table.columns:
        column.overflow = "fold"
    for row in rows:
        nodes = "\n".join(
            f"{node.fingerprint[:16]} ({node.owner or '—'}): {node.leases}" for node in row.nodes
        )
        status = _cluster_status_name(row.status) if cluster else _job_status_name(row.status)
        table.add_row(
            status,
            str(row.count),
            str(row.leases),
            str(row.results),
            str(row.verdicts),
            str(row.cluster_results),
            Text(nodes),
        )
    ui.out(table)


@operators.command("show")
@click.argument("fingerprint")
@click.option(
    "--limit", type=click.IntRange(min=0), default=50, help="How many journal entries to show."
)
@_json_option
@click.pass_context
def operators_show(ctx: click.Context, fingerprint: str, limit: int, as_json: bool) -> None:
    """Show an operator’s assignments, work and journal."""
    try:
        with closing(_read_db(ctx)) as conn:
            report = activity.detail(conn, _root(), _now(), _own_operator(ctx), fingerprint, limit)
    except admin.AdminError as e:
        raise _fail(e) from e
    if as_json:
        click.echo(json.dumps(asdict(report), ensure_ascii=False))
        return
    _operator_table((report.summary,), full=True)
    table = ui.table(t("Record"), t("Action"), t("Issued"), t("Expires"), t("Scopes"), t("Reason"))
    for column in table.columns:
        column.overflow = "fold"
    for row in report.records:
        table.add_row(
            row.id,
            t("assignment") if row.kind == "assignment" else t("revocation"),
            row.issued_at,
            row.expires_at,
            ", ".join(row.scopes),
            Text(row.reason or ""),
        )
    ui.out(table)
    _operator_usage(report.jobs)
    _operator_usage(report.cluster_tasks, cluster=True)
    ui.note(t("The registry does not receive model call or token counts for this work."))
    table = ui.table(t("Time"), t("Action"), t("Details"))
    for column in table.columns:
        column.overflow = "fold"
    for entry in report.journal:
        table.add_row(entry.ts, entry.action, Text(json.dumps(entry.details, ensure_ascii=False)))
    ui.out(table)


def _status(found: store.Node) -> str:
    if found.revoked:
        return t("revoked")
    return t("taking part") if found.status == "active" else t("has left")


@cli.command()
@_json_option
@click.pass_context
def nodes(ctx: click.Context, as_json: bool) -> None:
    """The nodes that registered: status, what they lend, when seen last."""
    conn = _read_db(ctx)
    try:
        found = store.nodes(conn)
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([n.as_json() for n in found], ensure_ascii=False, indent=2))
        return
    if not found:
        ui.note(t("No node has registered yet."))
        return
    table = ui.table(t("Node"), t("Owner"), t("Status"), t("Lends"), t("Last seen"))
    for n in found:
        lends = ", ".join(
            c.provider if c.model is None else f"{c.provider}/{c.model}" for c in n.capabilities
        )
        table.add_row(n.fingerprint[:16], n.owner or "—", _status(n), lends or "—", n.last_seen)
    ui.out(table)


@cli.command("log")
@click.option(
    "--limit",
    default=50,
    show_default=True,
    type=click.IntRange(min=1),
    help="How many of the latest entries.",
)
@_json_option
@click.pass_context
def log_command(ctx: click.Context, limit: int, as_json: bool) -> None:
    """The registry's journal: registrations, departures, assignments, revocations, refusals."""
    conn = _read_db(ctx)
    try:
        found = store.entries(conn, limit)
    finally:
        conn.close()
    if as_json:
        click.echo(
            json.dumps(
                [
                    {"seq": e.seq, "ts": e.ts, "action": e.action, "node": e.node, **e.details}
                    for e in found
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if not found:
        ui.note(t("The journal is empty."))
        return
    table = ui.table(t("Time"), t("Action"), t("Node"), t("Details"))
    for e in found:
        details = json.dumps(e.details, ensure_ascii=False, sort_keys=True)
        table.add_row(e.ts, e.action, (e.node or "—")[:16], details)
    ui.out(table)


# ── Work (G.6) ───────────────────────────────────────────────────────────────


def _job_status(found: work.JobRow) -> str:
    return _job_status_name(found.status)


def _job_status_name(status: str) -> str:
    names = {
        "execute": t("to do"),
        "recheck": t("to recheck"),
        "accepted": t("accepted"),
        "operator": t("waits for the operator"),
        "dropped": t("dropped"),
        "expired": t("expired"),
    }
    return names.get(status, status)


def _job_reason(found: work.JobRow) -> str:
    names = {
        "disputed": t("the recheck rejected the result"),
        "failed": t("nodes could not do it"),
        "leases_lost": t("nodes took it and fell silent"),
        "operator_revoked": t("its operator's key was revoked"),
    }
    return "" if found.reason is None else names.get(found.reason, found.reason)


def _open_registry(path: Path) -> sqlite3.Connection:
    """store.open_registry with its schema errors told in the person's language."""
    try:
        return store.open_registry(path)
    except db.SchemaVersionError as e:
        raise click.ClickException(admin.schema_error(path)) from e
    except db.SchemaMismatchError as e:
        raise click.ClickException(str(e)) from e


def _read_db(ctx: click.Context) -> sqlite3.Connection:
    """The database for a command that only reads, opened read only: it never writes.

    A database that still needs a migration, or that a read-only connection cannot open (a
    WAL left by a killed server needs a writer to recover), goes through _open_db (the update
    lock); during an update or its recovery it is read as it is. Commands that sweep expired
    leases or tick clusters write: they use _open_db.
    """
    directory = _dir(ctx)
    path = directory / store.DB_NAME
    if not path.is_file():
        return _open_db(ctx)  # a fresh registry: create it the usual way
    recovery = (directory / store.UPDATE_MARKER).exists()
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        if recovery:
            raise  # RegistryGroup.invoke tells it
        return _open_db(ctx)
    try:
        conn.row_factory = sqlite3.Row
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if recovery:
            return conn  # read what is there
        if version == len(store.MIGRATIONS):
            db.verify_schema(conn, store.MIGRATIONS, fresh=store.FRESH)
            return conn
    except db.SchemaMismatchError as e:
        conn.close()
        raise click.ClickException(str(e)) from e
    except sqlite3.Error:
        conn.close()
        if recovery:
            raise
        return _open_db(ctx)
    except BaseException:
        conn.close()
        raise
    conn.close()
    if version > len(store.MIGRATIONS):
        raise click.ClickException(admin.schema_error(path))
    return _open_db(ctx)


def _open_db(ctx: click.Context) -> sqlite3.Connection:
    """The database for one command, never during an update (admin.outside_update)."""
    root = ctx.find_root()
    if not root.meta.get("desman.outside_update"):
        try:
            root.with_resource(admin.outside_update(_dir(ctx)))
        except admin.AdminError as e:
            raise _fail(e) from e
        root.meta["desman.outside_update"] = True  # one lock per command: flock is per file
    return _open_registry(_dir(ctx) / store.DB_NAME)


@cli.group()
def job() -> None:
    """The operator's jobs: add, show, settle."""


@job.command("add")
@click.option("--description", required=True, help="What to do (at most 4000 characters).")
@click.option(
    "--acceptance",
    required=True,
    help="How the result is judged (at most 2000 characters).",
)
@click.option(
    "--kind",
    type=click.Choice([k.value for k in Kind]),
    default=Kind.TEXT.value,
    show_default=True,
    help="What sort of work it is.",
)
@click.option("--runs-code", is_flag=True, help="Done only by running code in the sandbox.")
@click.option(
    "--input",
    "inputs",
    multiple=True,
    metavar="NAME=TEXT",
    help="Material the job works on; repeat for several.",
)
@click.option(
    "--days",
    default=admin.JOB_DAYS,
    show_default=True,
    type=click.IntRange(1, admin.MAX_JOB_DAYS),
    help="How long nodes may take it.",
)
@click.option(
    "--operator-key",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="The operator's private key (default: operator.key in the registry's directory).",
)
@click.pass_context
def job_add(
    ctx: click.Context,
    description: str,
    acceptance: str,
    kind: str,
    runs_code: bool,
    inputs: tuple[str, ...],
    days: int,
    operator_key: Path | None,
) -> None:
    """Sign a job with the operator's key and offer it to nodes."""
    given: dict[str, str] = {}
    for item in inputs:
        name, sep, text = item.partition("=")
        if not sep or name in given:
            raise click.BadParameter(
                t("Expected NAME=TEXT, each name once: {value}", value=item[:80]),
                param_hint="--input",
            )
        given[name] = text
    try:
        spec = protocol.Job(
            description=description,
            acceptance_criteria=acceptance,
            inputs=given,
            kind=Kind(kind),
            runs_code=runs_code,
        )
    except ValidationError as e:
        raise click.ClickException(
            t("The job is not valid: {error}", error=f"{e.error_count()} problem(s)")
        ) from e
    directory = _dir(ctx)
    try:
        key = admin.load_operator_key(
            directory / store.OPERATOR_KEY if operator_key is None else operator_key
        )
        conn = _open_db(ctx)
        try:
            added = admin.add_job(conn, key, spec, days=days, now=_now())
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(
        t(
            "Job {id} offered to nodes until {date}.",
            id=added.id,
            date=added.signed.record.expires_at.date().isoformat(),
        )
    )


def _jobs_table(found: list[work.JobRow]) -> None:
    table = ui.table(t("Job"), t("Status"), t("Kind"), t("Description"), t("Added"))
    for j in found:
        status = _job_status(j)
        if j.reason:
            status += f" ({_job_reason(j)})"
        spec = j.job
        table.add_row(j.id[:8], status, spec.kind.value, Text(spec.description[:60]), j.created_at)
    ui.out(table)


@cli.command()
@click.option(
    "--status",
    type=click.Choice(["execute", "recheck", "accepted", "operator", "dropped", "expired"]),
    default=None,
    help="Only jobs in this state.",
)
@_json_option
@click.pass_context
def jobs(ctx: click.Context, status: str | None, as_json: bool) -> None:
    """The operator's jobs and where each one is."""
    conn = _open_db(ctx)
    try:
        work.expire(conn, _now())  # leases nodes left to lapse, even with no node calling
        found = work.jobs(conn, status)
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([j.as_json() for j in found], ensure_ascii=False, indent=2))
        return
    if not found:
        ui.note(t("No jobs."))
        return
    _jobs_table(found)


@cli.group()
def proposal() -> None:
    """The Improvement Analyst's proposals submitted by network nodes."""


@proposal.command("list")
@click.option(
    "--status",
    type=click.Choice(["submitted", "reviewing", "reviewed", "accepted", "rejected"]),
    default=None,
    help="Only proposals in this state.",
)
@_json_option
@click.pass_context
def proposal_list(ctx: click.Context, status: str | None, as_json: bool) -> None:
    """List proposal submissions for operator review."""
    conn = _open_db(ctx)
    try:
        work.expire(conn, _now())
        found = store.proposals(conn, status)
    finally:
        conn.close()
    if as_json:
        click.echo(
            json.dumps(
                [
                    {
                        "id": item.id,
                        "node": item.node,
                        "proposal": item.submission.proposal,
                        "evaluation": item.submission.evaluation,
                        "status": item.status,
                        "created_at": item.created_at,
                        "summary": item.submission.summary,
                        "verdict": item.submission.verdict,
                    }
                    for item in found
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if not found:
        ui.note(t("No proposals have been submitted."))
        return
    table = ui.table(t("ID"), t("Proposal"), t("Node"), t("Status"), t("Benchmark"))
    for item in found:
        table.add_row(
            item.id[:12],
            str(item.submission.proposal),
            item.node[:16],
            item.status,
            f"{item.submission.mode}: {item.submission.verdict}",
        )
    ui.out(table)
    ui.note(t("Inspect one with: desman-registry proposal show ID"))


@proposal.command("show")
@click.argument("proposal_id", metavar="ID")
@_json_option
@click.pass_context
def proposal_show(ctx: click.Context, proposal_id: str, as_json: bool) -> None:
    """Show a submitted proposal, its diff and both local benchmark results."""
    conn = _open_db(ctx)
    try:
        matches = store.find_proposal(conn, proposal_id)
        if len(matches) != 1:
            raise click.ClickException(t("No unique proposal matches {id}.", id=proposal_id))
        work.expire(conn, _now())
        found = store.proposal(conn, matches[0])
        checked = checks.results(conn, matches[0])
        released = conn.execute(
            "SELECT number FROM releases WHERE proposal = ?", (matches[0],)
        ).fetchone()
    finally:
        conn.close()
    assert found is not None
    data = {
        "id": found.id,
        "node": found.node,
        "status": found.status,
        "created_at": found.created_at,
        "submission": found.submission.model_dump(mode="json"),
        "reason": found.reason,
        "checks": checked,
        "release": None if released is None else released["number"],
    }
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return
    item = found.submission
    for line in (
        f"{t('Proposal submission')} {found.id}",
        f"{t('Node')}: {found.node}",
        f"{t('Status')}: {found.status}",
        f"{t('Base commit')}: {item.base_commit}",
        f"{t('Benchmark')}: {item.mode} ({item.verdict})",
    ):
        ui.out(Text(line))
    if released is not None:
        ui.out(Text(f"{t('Release')}: {released['number']}"))
    _show_snapshots(item.base, item.candidate)
    if found.reason:
        ui.out(Text(f"{t('Reason')}: {found.reason}"))
    for check in checked:
        ui.out(Text(f"{t('Node')}: {check['node']}"))
        ui.out(Text(f"{t('Outcome')}: {check['outcome']}"))
        ui.out(Text(f"{t('Verdict')}: {check['verdict']}"))
        ui.out(Text(f"{t('Matches submission')}: {check['matches_submission']}"))
        if check["reason"]:
            ui.out(Text(f"{t('Reason')}: {check['reason']}"))
        _show_snapshots(
            None
            if check["base"] is None
            else protocol.BenchmarkSnapshot.model_validate(check["base"]),
            None
            if check["candidate"] is None
            else protocol.BenchmarkSnapshot.model_validate(check["candidate"]),
        )
    ui.out(Text(item.summary))
    if item.diff:
        ui.out(Text(item.diff))


@cli.command()
@_json_option
@click.pass_context
def inbox(ctx: click.Context, as_json: bool) -> None:
    """Jobs waiting for the operator's word (`job settle`)."""
    conn = _open_db(ctx)
    try:
        now = _now()
        clusters.tick(conn, _appointer(ctx), _root(), now, clusters.ONLINE)
        # (a job that lost its last lease belongs here already: the tick swept the leases)
        found = work.jobs(conn, "operator", cluster=None)  # a cluster's go to its operator
        waiting = [_ClusterView.of(conn, c) for c in clusters.cluster_tasks(conn, "operator")]
    finally:
        conn.close()
    if as_json:  # jobs only, as before; cluster tasks: `clusters --status operator --json`
        click.echo(json.dumps([j.as_json() for j in found], ensure_ascii=False, indent=2))
        return
    if not found and not waiting:
        ui.note(t("Nothing waits for the operator."))
        return
    if found:
        _jobs_table(found)
        ui.note(t("Decide each with: desman-registry job settle JOB accept|again|drop"))
    if waiting:
        _clusters_table(waiting)
        ui.note(t("Decide each with: desman-registry cluster settle TASK accept|again|drop"))


@job.command("show")
@click.argument("job_id", metavar="JOB")
@_json_option
@click.pass_context
def job_show(ctx: click.Context, job_id: str, as_json: bool) -> None:
    """A job, and every result and verdict nodes handed in for it."""
    conn = _open_db(ctx)
    try:
        work.expire(conn, _now())
        try:
            found = work.job(conn, admin.find_job(conn, job_id))
        except admin.AdminError as e:
            raise _fail(e) from e
        assert found is not None
        handed = work.handed_in(conn, found.id)
    finally:
        conn.close()
    if as_json:
        click.echo(
            json.dumps(
                found.as_json() | {"handed_in": [h.as_json() for h in handed]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    spec = found.job
    status = _job_status(found) + (f" ({_job_reason(found)})" if found.reason else "")
    kind = spec.kind.value + (f", {t('runs code')}" if spec.runs_code else "")
    # Text, never markup: what nodes (and the operator) wrote is shown as it is.
    lines = [
        f"{t('Job')} {found.id}",
        f"{t('Status')}: {status}",
        f"{t('Kind')}: {kind}",
        f"{t('Description')}: {spec.description}",
        f"{t('Acceptance criteria')}: {spec.acceptance_criteria}",
        *(f"{t('Input')} {name}: {text[:200]}" for name, text in spec.inputs.items()),
    ]
    for line in lines:
        ui.out(Text(line))
    if not handed:
        ui.note(t("Nothing handed in yet."))
    for h in handed:
        body = h.signed.record.body
        ui.out("")
        ui.out(Text(f"{h.received_at}  {h.kind}  {h.outcome}  {t('node')} {h.node[:16]}"))
        said = str(body.get("output") or body.get("reason") or "")
        if said:
            ui.out(Text(said))
        for f in body.get("files") or []:
            size = len(str(f.get("text", "")))
            ui.out(Text(f"— {f.get('path')} ({t('characters')}: {size})"))


@job.command("settle")
@click.argument("job_id", metavar="JOB")
@click.argument("decision", type=click.Choice(["accept", "again", "drop"]))
@click.pass_context
def job_settle(ctx: click.Context, job_id: str, decision: str) -> None:
    """Decide a job: accept its result, lend it again from the start, or drop it."""
    chosen: work.Decision = (
        "accept" if decision == "accept" else "again" if decision == "again" else "drop"
    )
    conn = _open_db(ctx)
    try:
        settled = admin.settle(conn, job_id, chosen, now=_now())
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    ui.ok(t("Job {id} is now: {status}", id=settled.id, status=_job_status(settled)))


@cli.command()
@click.argument("node_key", metavar="NODE")
@click.argument("name", required=False)
@click.option("--clear", is_flag=True, help="The node is its own owner again.")
@click.pass_context
def owner(ctx: click.Context, node_key: str, name: str | None, clear: bool) -> None:
    """Say whose node NODE is: nodes of one owner never recheck each other's work."""
    if (name is None) == (not clear):
        raise click.UsageError(t("Give a NAME or --clear, not both."))
    if name is not None and not 1 <= len(name) <= 64:
        raise click.BadParameter(t("At most 64 characters."), param_hint="NAME")
    conn = _open_db(ctx)
    try:
        fingerprint = admin.set_owner(conn, node_key, None if clear else name)
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    if clear:
        ui.ok(t("Node {key} is its own owner.", key=fingerprint[:16]))
    else:
        ui.ok(t("Node {key} belongs to {owner}.", key=fingerprint[:16], owner=str(name)))


class _CatalogSign(click.Command):
    """Bind an optional note to the entry immediately preceding it."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        cleaned: list[str] = []
        notes: dict[int, str] = {}
        entry = -1
        index = 0
        while index < len(args):
            option = args[index]
            name, equals, value = option.partition("=")
            if name == "--entry":
                width = 2 if equals else 3
                entry += 1
            elif name == "--note":
                if entry < 0 or entry in notes or (not equals and index + 1 >= len(args)):
                    raise click.UsageError(t("Give at most one --note after each --entry."), ctx)
                notes[entry] = value if equals else args[index + 1]
                index += 1 if equals else 2
                continue
            elif option == "--":
                cleaned.extend(args[index:])
                break
            else:
                width = 2 if not equals and name in {"--days", "--out", "--root-key"} else 1
            cleaned.extend(args[index : index + width])
            index += width
        ctx.meta["catalog_notes"] = notes
        return super().parse_args(ctx, cleaned)


@cli.group("catalog")
def catalog_group() -> None:
    """Sign or verify the registry catalog."""


@catalog_group.command("sign", cls=_CatalogSign)
@click.option("--entry", type=(str, str), multiple=True, required=True, metavar="URL NAME")
@click.option(
    "--note",
    multiple=True,
    expose_value=False,
    metavar="TEXT",
    help="Note for the preceding entry.",
)
@click.option("--days", default=180, show_default=True, type=click.IntRange(min=1))
@click.option("--out", required=True, type=click.Path(dir_okay=False, path_type=Path))
@_root_option
@click.pass_context
def catalog_sign(
    ctx: click.Context,
    entry: tuple[tuple[str, str], ...],
    days: int,
    out: Path,
    root_key: Path | None,
) -> None:
    """Sign the registry catalog with the root key."""
    notes = ctx.meta["catalog_notes"]
    entries = [
        {"url": url, "name": name, "note": notes.get(i)} for i, (url, name) in enumerate(entry)
    ]
    try:
        admin.sign_catalog(
            entries,
            days=days,
            now=_now(),
            root_key=_dir(ctx) / store.ROOT_KEY if root_key is None else root_key,
            out=out,
        )
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(t("Signed registry catalog written to {path}.", path=out))


@catalog_group.command("show")
@click.argument("file", type=click.Path(dir_okay=False, path_type=Path))
def catalog_show(file: Path) -> None:
    """Verify and show a root-signed registry catalog."""
    try:
        found, expires = admin.show_catalog(file, _now())
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(t("Registry catalog verified."))
    ui.note(t("Signed until {date}: sign it again before then.", date=expires.date().isoformat()))
    for item in found.registries:
        ui.note(f"{item.name} · {item.url}")
        if item.note:
            ui.note(item.note)


@cli.group()
def trust() -> None:
    """The trust list: signed by the root, without a fresh one nodes take no work."""


@trust.command("sign")
@click.option(
    "--days",
    default=admin.TRUST_DAYS,
    show_default=True,
    type=click.IntRange(1, admin.MAX_TRUST_DAYS),
    help="How long the list lasts; sign the next one before it ends.",
)
@_root_option
@click.pass_context
def trust_sign(ctx: click.Context, days: int, root_key: Path | None) -> None:
    """Sign a new trust list naming every assignment and revocation in effect."""
    try:
        conn, root = _open(ctx, root_key)
        try:
            done = admin.sign_trust_list(conn, root, days=days, now=_now())
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(
        t(
            "Trust list signed until {date} (records named: {count}).",
            count=done.records,
            date=done.expires_at.isoformat(),
        )
    )


@trust.command("show")
@_json_option
@click.pass_context
def trust_show(ctx: click.Context, as_json: bool) -> None:
    """The trust list handed out now."""
    conn = _read_db(ctx)
    try:
        found = admin.trust_list(conn, _now())
    finally:
        conn.close()
    if as_json:
        click.echo(
            json.dumps(
                None
                if found is None
                else {
                    "id": found.id,
                    "records": found.records,
                    "issued_at": found.issued_at.isoformat(),
                    "expires_at": found.expires_at.isoformat(),
                },
                indent=2,
            )
        )
        return
    if found is None:
        ui.warn(
            t(
                "No trust list in its term: nodes take no work. Sign one with: desman-registry trust sign"
            )
        )
        return
    if _now() >= found.issued_at + sign.TRUST_LIST_MAX_AGE:
        ui.warn(t("The trust list is more than 2 days old: nodes take no work. Sign a new list."))
    ui.ok(
        t(
            "Trust list {id}: signed {issued}, until {date}; records named: {count}.",
            id=found.id[:16],
            count=found.records,
            issued=found.issued_at.isoformat(),
            date=found.expires_at.isoformat(),
        )
    )


def _show_snapshots(
    base: protocol.BenchmarkSnapshot | None, candidate: protocol.BenchmarkSnapshot | None
) -> None:
    """Both local and independent benchmark snapshots (G.7b)."""
    for label, snapshot in (
        (t("Current version"), base),
        (t("Proposed version"), candidate),
    ):
        if snapshot is None:
            continue
        ui.out(Text(label))
        for case in snapshot.cases:
            ui.out(
                Text(
                    t(
                        "{id}: {status} (subtasks {n})",
                        id=case.id,
                        status=case.status,
                        n=case.subtasks,
                    )
                )
            )
        roles = snapshot.stats.get("roles")
        if isinstance(roles, list):
            for key, label in (
                ("calls", t("Calls")),
                ("prompt_tokens", t("Prompt tokens")),
                ("completion_tokens", t("Completion tokens")),
            ):
                values = [
                    row[key]
                    for row in roles
                    if isinstance(row, dict) and isinstance(row.get(key), int)
                ]
                if values:
                    ui.out(Text(f"{label}: {sum(values)}"))


@proposal.command("accept")
@click.argument("proposal_id", metavar="ID")
@click.option(
    "--repo",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="The owner's checkout to release into.",
)
@click.option("--confirm", help="Confirm the exact release preview hash.")
@_root_option
@_json_option
@click.pass_context
def proposal_accept(
    ctx: click.Context,
    proposal_id: str,
    repo: Path,
    confirm: str | None,
    root_key: Path | None,
    as_json: bool,
) -> None:
    """Preview or confirm a root-signed release of a checked submission."""
    conn = _open_db(ctx)
    try:
        if confirm is None:
            result = releases.plan(conn, proposal_id, repo)
        else:
            result = releases.accept(
                conn, proposal_id, repo, confirm, directory=_dir(ctx), root_key=root_key, now=_now()
            )
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if confirm is None:
        for label, value in (
            (t("Release"), result["number"]),
            (t("Proposal submission"), result["proposal"]),
            (t("Node"), result["node"]),
            (t("Summary"), result["summary"]),
            (t("Repository"), result["repo"]),
            (t("Branch"), result["branch"]),
            (t("Base commit"), result["base_commit"]),
            ("HEAD", result["head"]),
            (t("Files"), ", ".join(result["files"])),
        ):
            ui.out(Text(f"{label}: {value}"))
        for check in result["check_results"]:
            ui.out(
                Text(
                    f"{t('Node')}: {check['node']}  {t('Verdict')}: {check['verdict']}  {t('Matches submission')}: {check['matches_submission']}"
                )
            )
        ui.out(Text(result["diff"]))
        ui.note(t("Nothing was done. Repeat with --confirm {hash}.", hash=result["confirmation"]))
    else:
        ui.ok(
            t(
                "Release {number}: {commit} on {branch}.",
                number=result["number"],
                commit=result["commit"],
                branch=result["branch"],
            )
        )
        ui.note(
            t(
                "Push it yourself: {command}",
                command=f"git -C {shlex.quote(str(repo.resolve()))} push origin {shlex.quote(result['branch'])}",
            )
        )


@proposal.command("reject")
@click.argument("proposal_id", metavar="ID")
@click.option(
    "--reason", required=True, help="Why the submission is rejected (1 to 1000 characters)."
)
@click.pass_context
def proposal_reject(ctx: click.Context, proposal_id: str, reason: str) -> None:
    """Reject a submission with a recorded reason."""
    conn = _open_db(ctx)
    try:
        pid = releases.reject(conn, proposal_id, reason)
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    ui.ok(t("Proposal {id} rejected.", id=pid))


@cli.group()
def release() -> None:
    """Root-signed releases accepted by the operator."""


@release.command("list")
@_json_option
@click.pass_context
def release_list(ctx: click.Context, as_json: bool) -> None:
    """List the registry's releases."""
    conn = _read_db(ctx)
    try:
        found = releases.listing(conn)
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps(found, ensure_ascii=False, indent=2))
        return
    for row in found:
        ui.out(
            Text(
                f"{row['number']}  {row['commit'][:12]}  {row['branch']}  {row['proposal'][:12]}  {row['created_at']}"
            )
        )


@release.command("show")
@click.argument("number", type=click.IntRange(min=1))
@_json_option
@click.pass_context
def release_show(ctx: click.Context, number: int, as_json: bool) -> None:
    """Show a release and its root-signed record."""
    conn = _read_db(ctx)
    try:
        found = releases.show(conn, number)
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps(found, ensure_ascii=False, indent=2))
    else:
        ui.out(
            Text(
                t(
                    "Release {number}: {commit} on {branch}.",
                    number=number,
                    commit=found["commit"],
                    branch=found["branch"],
                )
            )
        )
        ui.out(Text(json.dumps(found, ensure_ascii=False, indent=2)))


@cli.command("reports")
@click.option(
    "--kind", type=click.Choice(["bug", "memory", "diagnostic"]), help="Only reports of this kind."
)
@_json_option
@click.pass_context
def reports(ctx: click.Context, kind: str | None, as_json: bool) -> None:
    """List bug reports and shared memory."""
    conn = _read_db(ctx)
    try:
        rows = conn.execute(
            "SELECT id, node, kind, created_at FROM reports WHERE (? IS NULL OR kind = ?) "
            "ORDER BY created_at DESC, id",
            (kind, kind),
        ).fetchall()
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([dict(row) for row in rows]))
    else:
        for row in rows:
            ui.out(f"{row['id']}  {row['kind']}  {row['node']}  {row['created_at']}")


@cli.group("report")
def report_group() -> None:
    """Inspect reports submitted by network nodes."""


@report_group.command("show")
@click.argument("id")
@click.option(
    "--save",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Save the report JSON to a file.",
)
@_json_option
@click.pass_context
def report_show(ctx: click.Context, id: str, as_json: bool, save: Path | None) -> None:
    """Show the exact submitted report."""
    conn = _read_db(ctx)
    try:
        row = conn.execute("SELECT * FROM reports WHERE id = ?", (id,)).fetchone()
        if row is None:
            raise click.ClickException(t("No report matches {id}.", id=id))
        body = dict(row)
        stored = json.loads(body.pop("report_json"))
        body["report"] = stored
        if row["kind"] == "diagnostic":
            try:
                payload = protocol.DiagnosticReport.model_validate(stored["report"])
                body["content"] = protocol.unpack(payload).model_dump(mode="json")
            except (KeyError, TypeError, ValueError) as exc:
                raise click.ClickException(
                    t("The stored diagnostic report could not be unpacked.")
                ) from exc
            stored["report"].pop("payload")
    finally:
        conn.close()
    exact = json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True)
    if save is not None:
        try:
            fd = os.open(save, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(exact + "\n")
        except OSError as exc:
            raise click.ClickException(t("This report cannot be saved.")) from exc
    elif as_json:
        click.echo(exact)
    else:
        ui.out(Text(exact))


@cli.command("complaints")
@click.option("--all", "include_settled", is_flag=True, help="Include settled complaints.")
@_json_option
@click.pass_context
def complaints_command(ctx: click.Context, include_settled: bool, as_json: bool) -> None:
    """List messenger complaints."""
    conn = _read_db(ctx)
    try:
        rows = moderation.complaints(conn, all=include_settled)
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([row.model_dump() for row in rows], ensure_ascii=False))
    else:
        table = ui.table(t("ID"), t("Created"), t("From"), t("About"), t("Count"), t("Status"))
        for row in rows:
            table.add_row(
                Text(row.id[:12]),
                Text(row.created_at),
                Text(row.from_name or row.from_node[:12]),
                Text(f"{row.about_name or ''} ({row.about_node[:12]})"),
                str(row.count),
                Text(row.status),
            )
        ui.out(table)


@cli.group("complaint")
def complaint_group() -> None:
    """Inspect and settle messenger complaints."""


@complaint_group.command("show")
@click.argument("id")
@_json_option
@click.pass_context
def complaint_show(ctx: click.Context, id: str, as_json: bool) -> None:
    """Show a complaint and its quoted message."""
    conn = _read_db(ctx)
    try:
        found = moderation.complaint(conn, id)
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    if as_json:
        click.echo(found.model_dump_json(indent=2))
    else:
        ui.out(
            Text(
                json.dumps(
                    found.model_dump(exclude={"text", "message_text"}), ensure_ascii=False, indent=2
                )
            )
        )
        ui.out(Text(t("Quoted complaint:") + "\n" + ui.clean(found.text)))
        if found.message_text is not None:
            ui.out(Text(t("Quoted message:") + "\n" + ui.clean(found.message_text)))


@complaint_group.command("dismiss")
@click.argument("id")
@click.option("--note", default=None)
@click.pass_context
def complaint_dismiss(ctx: click.Context, id: str, note: str | None) -> None:
    """Dismiss an open complaint."""
    conn = _open_db(ctx)
    try:
        moderation.dismiss(conn, id, note, _now())
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    ui.ok(t("Complaint dismissed."))


@cli.group("moderation")
def moderation_group() -> None:
    """Suspend messaging or lift a suspension."""


def _operator_option(command: Any) -> Any:
    return click.option(
        "--operator-key",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="The operator's private key (default: operator.key in the registry's directory).",
    )(command)


@moderation_group.command("suspend")
@click.argument("node")
@click.option("--reason", required=True)
@click.option(
    "--days",
    default=protocol.MODERATION_DAYS,
    show_default=True,
    type=click.IntRange(1, protocol.MAX_MODERATION_DAYS),
)
@click.option("--complaint", "complaints", multiple=True)
@_operator_option
@click.pass_context
def moderation_suspend(
    ctx: click.Context,
    node: str,
    reason: str,
    days: int,
    complaints: tuple[str, ...],
    operator_key: Path | None,
) -> None:
    """Sign a suspension of a node's messaging."""
    _moderate(ctx, "suspend", node, reason, operator_key, days, list(complaints))


@moderation_group.command("lift")
@click.argument("ref")
@click.option("--reason", required=True)
@_operator_option
@click.pass_context
def moderation_lift(ctx: click.Context, ref: str, reason: str, operator_key: Path | None) -> None:
    """Sign the lifting of a messaging suspension."""
    _moderate(ctx, "lift", ref, reason, operator_key)


def _moderate(
    ctx: click.Context,
    action: str,
    ref: str,
    reason: str,
    path: Path | None,
    days: int = protocol.MODERATION_DAYS,
    complaints: list[str] | None = None,
) -> None:
    directory = _dir(ctx)
    try:
        key = admin.load_operator_key(directory / store.OPERATOR_KEY if path is None else path)
        conn = _open_db(ctx)
        try:
            if action == "suspend":
                row = moderation.suspend(
                    conn, key, ref, reason, days=days, complaints=complaints or [], now=_now()
                )
            else:
                row = moderation.lift(conn, key, ref, reason, now=_now())
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(t("Moderation recorded as {id}.", id=row.id))


@moderation_group.command("list")
@_json_option
@click.pass_context
def moderation_list(ctx: click.Context, as_json: bool) -> None:
    """List signed moderation records."""
    conn = _read_db(ctx)
    try:
        rows = moderation.moderations(conn, now=_now())
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([row.model_dump() for row in rows]))
    else:
        table = ui.table(t("ID"), t("Action"), t("Node"), t("Until"), t("Lifted"))
        for row in rows:
            table.add_row(
                Text(row.id[:12]),
                Text(row.action),
                Text(row.node[:12]),
                Text(row.expires_at),
                Text(t("yes") if row.lifted else t("no")),
            )
        ui.out(table)


# ── Clusters (ADR 0006, T.4b) ────────────────────────────────────────────────


def _root() -> Any:
    return sign.load_root(sign.ROOT_PUB)


def _appointer(ctx: click.Context) -> sign.NodeKey | None:
    try:
        return admin.load_appointer(_dir(ctx) / store.APPOINTER_KEY)
    except admin.AdminError as e:
        raise _fail(e) from e


@cli.group()
def appointer() -> None:
    """The key the registry appoints cluster operators with, by itself (ADR 0006)."""


@appointer.command("create")
@click.pass_context
def appointer_create(ctx: click.Context) -> None:
    """Make the appointer key (once), then assign it with the root: --scope appoint."""
    directory = _dir(ctx)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        made = admin.appointer_create(directory / store.APPOINTER_KEY)
    except admin.AdminError as e:
        raise _fail(e) from e
    if made.created:
        ui.ok(t("Appointer key made: {key}", key=made.fingerprint[:16]))
    else:
        ui.note(t("The appointer key exists already: {key}", key=made.fingerprint[:16]))
    ui.out(Text(made.public_key))
    ui.note(
        t(
            "Assign it with the root so the registry may appoint: desman-registry assign {key}"
            " --scope appoint",
            key=made.public_key,
        )
    )


_CLUSTER_STATUS: Final = ("waiting", "running", "operator", "accepted", "dropped", "expired")


def _cluster_status(found: clusters.ClusterTaskRow) -> str:
    return _cluster_status_name(found.status)


def _cluster_status_name(status: str) -> str:
    return {
        "waiting": t("waits for a cluster"),
        "running": t("a cluster works on it"),
        "operator": t("waits for the operator"),
        "accepted": t("accepted"),
        "dropped": t("dropped"),
        "expired": t("expired"),
    }[status]


def _cluster_reason(reason: str) -> str:
    return {
        "result": t("its result came"),
        "job_given_up": t("a job gave up"),
        "operators_lost": t("its operators were lost"),
        "operator_revoked": t("its operator's key was revoked"),
    }.get(reason, reason)


class _Shared:
    """What `why_waiting` needs, computed once for every row shown."""

    def __init__(self, pool: list[store.Node] | None, believed: sign.Trust | None) -> None:
        self.pool = pool
        self.believed = believed

    @classmethod
    def of(
        cls, conn: Any, rows: list[clusters.ClusterTaskRow], root: Any, now: datetime
    ) -> _Shared:
        if not any(r.status == "waiting" for r in rows):
            return cls(None, None)
        return cls(clusters.free_nodes(conn, now, clusters.ONLINE), store.trust(conn, root, now))


class _ClusterView:
    """A cluster task with what `clusters` shows about it."""

    def __init__(
        self,
        row: clusters.ClusterTaskRow,
        operator: str | None,
        members: int,
        version: int,
        accepted: int,
        jobs: int,
        why: str,
    ) -> None:
        self.row = row
        self.operator = operator
        self.members = members
        self.version = version
        self.accepted = accepted
        self.jobs = jobs
        self.why = why

    @classmethod
    def of(
        cls,
        conn: Any,
        row: clusters.ClusterTaskRow,
        appointer: sign.NodeKey | None = None,
        root: Any = None,
        now: datetime | None = None,
        shared: _Shared | None = None,
    ) -> _ClusterView:
        current = clusters.newest(conn, row.cluster)
        plan = clusters.latest_plan(conn, row.cluster)
        jobs = work.jobs(conn, cluster=row.id)
        why = ""
        if row.status == "operator" and row.reason:
            why = _cluster_reason(row.reason)
        elif row.status == "waiting" and root is not None and now is not None:
            code, free = clusters.why_waiting(
                conn,
                appointer,
                root,
                now,
                clusters.ONLINE,
                row,
                pool=None if shared is None else shared.pool,
                believed=None if shared is None else shared.believed,
            )
            why = {
                "no_appointer": t("no appointer key (appointer create)"),
                "appointer_not_assigned": t("the appointer is not assigned the scope appoint"),
                "trust_list": t("no fresh trust list (trust sign)"),
                "no_leader": t("no free node may lead"),
                "too_few_owners": t("fewer than two other owners are free"),
                "unnamed_owners": t("some online nodes have no owner (desman-registry owner)"),
                "free": t(
                    "{free} of {needed} free nodes", free=str(free), needed=str(clusters.NEEDED)
                ),
            }[code]
        return cls(
            row,
            None if current is None else current.operator,
            0 if current is None else len(current.members),
            0 if plan is None else plan.body.version,
            sum(1 for j in jobs if j.status == "accepted"),
            len(jobs),
            why,
        )

    def as_json(self) -> dict[str, Any]:
        return self.row.as_json() | {
            "operator": self.operator,
            "members": self.members,
            "plan_version": self.version,
            "jobs": self.jobs,
            "accepted": self.accepted,
            "why": self.why,
        }


def _clusters_table(found: list[_ClusterView]) -> None:
    table = ui.table(
        t("Task"), t("Status"), t("Operator"), t("Members"), t("Plan"), t("Jobs"), t("Goal")
    )
    for v in found:
        status = _cluster_status(v.row) + (f" ({v.why})" if v.why else "")
        table.add_row(
            v.row.id[:8],
            status,
            "—" if v.operator is None else v.operator[:16],
            str(v.members),
            str(v.version) if v.version else "—",
            f"{v.accepted}/{v.jobs}",
            Text(v.row.task.goal[:60]),
        )
    ui.out(table)


@cli.command("clusters")
@click.option("--status", type=click.Choice(_CLUSTER_STATUS), default=None, help="Only these.")
@_json_option
@click.pass_context
def clusters_command(ctx: click.Context, status: str | None, as_json: bool) -> None:
    """Cluster tasks: which cluster works on each, and why one still waits."""
    appointed_by = _appointer(ctx)
    root = _root()
    conn = _open_db(ctx)
    try:
        now = _now()
        clusters.tick(conn, appointed_by, root, now, clusters.ONLINE)
        rows = clusters.cluster_tasks(conn, status)
        shared = _Shared.of(conn, rows, root, now)
        found = [_ClusterView.of(conn, c, appointed_by, root, now, shared) for c in rows]
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps([v.as_json() for v in found], ensure_ascii=False, indent=2))
        return
    if not found:
        ui.note(t("No cluster tasks."))
        return
    _clusters_table(found)


@cli.group()
def cluster() -> None:
    """A goal for a cluster of nodes: DESMAN appoints its operator (ADR 0006)."""


@cluster.command("add")
@click.option("--goal", required=True, help="What the cluster is to do (at most 4000 characters).")
@click.option(
    "--acceptance",
    required=True,
    help="How the result is judged (at most 2000 characters).",
)
@click.option(
    "--input",
    "inputs",
    multiple=True,
    metavar="NAME=TEXT",
    help="Material the cluster works on; repeat for several.",
)
@click.option(
    "--days",
    default=admin.JOB_DAYS,
    show_default=True,
    type=click.IntRange(1, admin.CLUSTER_DAYS),
    help="How long the cluster may take.",
)
@click.option(
    "--operator-key",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="The operator's private key (default: operator.key in the registry's directory).",
)
@click.option("--code", is_flag=True, help="Allow code to run in the cluster.")
@click.pass_context
def cluster_add(
    ctx: click.Context,
    goal: str,
    acceptance: str,
    inputs: tuple[str, ...],
    days: int,
    code: bool,
    operator_key: Path | None,
) -> None:
    """Sign a goal with the operator's key; a cluster is formed when enough nodes are free."""
    given: dict[str, str] = {}
    for item in inputs:
        name, sep, text = item.partition("=")
        if not sep or name in given:
            raise click.BadParameter(
                t("Expected NAME=TEXT, each name once: {value}", value=item[:80]),
                param_hint="--input",
            )
        given[name] = text
    try:
        spec = protocol.ClusterTask(
            goal=goal, acceptance_criteria=acceptance, inputs=given, code=code
        )
    except ValidationError as e:
        raise click.ClickException(
            t("The cluster task is not valid: {error}", error=f"{e.error_count()} problem(s)")
        ) from e
    directory = _dir(ctx)
    try:
        key = admin.load_operator_key(
            directory / store.OPERATOR_KEY if operator_key is None else operator_key
        )
        conn = _open_db(ctx)
        try:
            added = admin.add_cluster_task(conn, key, spec, days=days, now=_now())
        finally:
            conn.close()
    except admin.AdminError as e:
        raise _fail(e) from e
    ui.ok(
        t(
            "Cluster task {id} added; it waits for free nodes until {date}.",
            id=added.id[:8],
            date=added.signed.record.expires_at.date().isoformat(),
        )
    )


@cluster.command("show")
@click.argument("task_id", metavar="TASK")
@_json_option
@click.pass_context
def cluster_show(ctx: click.Context, task_id: str, as_json: bool) -> None:
    """A cluster task: its cluster, its plan, its jobs and where each is."""
    appointed_by = _appointer(ctx)
    root = _root()
    conn = _open_db(ctx)
    try:
        now = _now()
        clusters.tick(conn, appointed_by, root, now, clusters.ONLINE)
        try:
            found = clusters.cluster_task(conn, admin.find_cluster(conn, task_id))
        except admin.AdminError as e:
            raise _fail(e) from e
        assert found is not None
        view = _ClusterView.of(
            conn, found, appointed_by, root, now, _Shared.of(conn, [found], root, now)
        )
        plan = clusters.latest_plan(conn, found.cluster)
        jobs = work.jobs(conn, cluster=found.id)
        current = clusters.newest(conn, found.cluster)
    finally:
        conn.close()
    if as_json:
        click.echo(
            json.dumps(
                view.as_json()
                | {
                    "members_list": [] if current is None else current.members,
                    "plan": None if plan is None else plan.body.model_dump(mode="json"),
                    "job_list": [j.as_json() for j in jobs],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    spec = found.task
    status = _cluster_status(found) + (f" ({view.why})" if view.why else "")
    # Text, never markup: what nodes (and the operator) wrote is shown as it is.
    lines = [
        f"{t('Cluster task')} {found.id}",
        f"{t('Cluster')}: {found.cluster}",
        f"{t('Status')}: {status}",
        f"{t('Goal')}: {spec.goal}",
        f"{t('Acceptance criteria')}: {spec.acceptance_criteria}",
        *(f"{t('Input')} {name}: {text[:200]}" for name, text in spec.inputs.items()),
    ]
    if current is not None:
        lines.append(f"{t('Operator')}: {current.operator[:16]}")
        lines.append(f"{t('Members')}: {', '.join(m[:16] for m in current.members)}")
    if found.note:
        lines.append(f"{t('Note')}: {found.note}")
    for line in lines:
        ui.out(Text(line))
    if plan is None:
        ui.note(t("No plan yet."))
        return
    ui.out(Text(f"{t('Plan')} {plan.body.version}:"))
    for index, node in enumerate(plan.body.nodes):
        after = f" ← {', '.join(str(d) for d in node.depends_on)}" if node.depends_on else ""
        ui.out(Text(f"  {index}. {node.description[:100]}{after}"))
    if jobs:
        _jobs_table(jobs)


@cluster.command("settle")
@click.argument("task_id", metavar="TASK")
@click.argument("decision", type=click.Choice(["accept", "again", "drop"]))
@click.option("--note", default="", help="What to tell the cluster (with again).")
@click.pass_context
def cluster_settle(ctx: click.Context, task_id: str, decision: str, note: str) -> None:
    """Decide a cluster task: accept its result, send it back, or drop it."""
    chosen: clusters.Decision = (
        "accept" if decision == "accept" else "again" if decision == "again" else "drop"
    )
    appointed_by = _appointer(ctx)
    conn = _open_db(ctx)
    try:
        settled = admin.settle_cluster(
            conn,
            task_id,
            chosen,
            note=note,
            now=_now(),
            appointer=appointed_by,
            online=clusters.ONLINE,
        )
    except admin.AdminError as e:
        raise _fail(e) from e
    finally:
        conn.close()
    ui.ok(
        t(
            "Cluster task {id} is now: {status}",
            id=settled.id[:8],
            status=_cluster_status(settled),
        )
    )


@cli.command()
@click.option(
    "--days",
    default=admin.TRUST_DAYS,
    type=click.IntRange(1, admin.MAX_TRUST_DAYS),
    help="How long the trust list lasts.",
)
@click.option(
    "--keep", default=14, type=click.IntRange(1, 365), help="How many daily backups to keep."
)
@_root_option
@click.pass_context
def daily(ctx: click.Context, days: int, keep: int, root_key: Path | None) -> None:
    """Sign the trust list, back up the database and rotate daily backups."""
    try:
        done = admin.daily(_dir(ctx), days=days, keep=keep, root_key=root_key, now=_now())
    except (admin.AdminError, OSError, sqlite3.Error) as e:
        raise click.ClickException(str(e)) from e
    if done.trust is not None:
        ui.ok(t("Trust list signed."))
    else:
        ui.note(t("Trust list signing failed: {error}", error=done.error))
    ui.ok(t("Backup written: {path}", path=str(done.backup)))
    ui.ok(t("Daily backups removed: {count}", count=done.pruned))
    if done.error is not None:
        raise click.ClickException(done.error)


@cli.command()
@_json_option
@click.option(
    "--url", default="http://127.0.0.1:8470", help="Server URL; empty skips the HTTP check."
)
@click.pass_context
def health(ctx: click.Context, as_json: bool, url: str) -> None:
    """Check registry health without changing the database."""
    found = admin.health(_dir(ctx), now=_now(), url=url, root_pub=sign.ROOT_PUB)
    ok = all(c.level != "fail" for c in found)
    if as_json:
        click.echo(json.dumps({"ok": ok, "checks": [asdict(c) for c in found]}))
    else:
        table = ui.table(t("Check"), t("Status"), t("Message"))
        names = {
            "database": t("Database"),
            "trust_list": t("Trust list"),
            "backup": t("Backup"),
            "assignments": t("Assignments"),
            "inbox": t("Inbox"),
            "disk": t("Disk"),
            "server": t("Server"),
            "update": t("Update"),
        }
        messages = {
            "operator missing": t("Operator key missing."),
            "operator unassigned or expired": t("Operator key unassigned or expired."),
            "appointer missing: clusters will not form": t(
                "Appointer key missing: clusters will not form."
            ),
            "appointer unassigned or expired": t("Appointer key unassigned or expired."),
            "operator current": t("Operator key current."),
            "appointer current": t("Appointer key current."),
            "backup dated in the future": t("Backup dated in the future."),
            "missing or stale": t("Missing or stale."),
            "current": t("Current."),
            "ready": t("Ready."),
            "refresh soon": t("Refresh soon."),
            "renew or assign keys": t("Renew or assign keys; check appointer.key."),
            "not checked": t("Not checked."),
            "unavailable": t("Unavailable."),
            "upgrade desman-registry": t("Upgrade desman-registry."),
            "run the new version once / restart the service": t(
                "Run the new version once / restart the service."
            ),
            "quick_check failed": t("Database integrity check failed."),
        }
        for c in found:
            level = {"ok": t("OK"), "warn": t("Warning"), "fail": t("Failed")}[c.level]
            message = messages.get(c.message)
            for role in ("operator", "appointer"):
                if c.message.startswith(role + " expires in "):
                    days = c.message.split()[-2]
                    message = (
                        t("Operator key expires in {days} days.", days=days)
                        if role == "operator"
                        else t("Appointer key expires in {days} days.", days=days)
                    )
            if c.name == "update":
                from desman.registry.update import health_message

                message = health_message(c.message)
            elif c.name == "inbox":
                message = t("Waiting: {count}", count=c.message)
            elif c.name == "disk" and c.message.isdigit():
                message = t("Free bytes: {count}", count=c.message)
            if message is None:
                message = t("Check failed: {error}", error=c.message)
            table.add_row(names[c.name], level, message)
        ui.out(table)
    if not ok:
        ctx.exit(1)


@cli.command("update")
@click.option(
    "--app",
    type=click.Path(file_okay=False, path_type=Path),
    help="The registry git checkout (default: installed source).",
)
@click.option("--check", is_flag=True, help="Check the release without applying or journaling it.")
@click.option(
    "--allow-schema",
    is_flag=True,
    help="Allow a release that changes the registry database schema.",
)
@click.option("--to", "tag", help="Choose a release tag on origin/master.")
@click.pass_context
def update_command(
    ctx: click.Context, app: Path | None, check: bool, allow_schema: bool, tag: str | None
) -> None:
    """Update the registry to the newest release tag, with rollback on failure."""
    from desman.registry import update

    try:
        message, ok = update.update(
            _dir(ctx), app=app, check=check, allow_schema=allow_schema, to=tag
        )
    except (admin.AdminError, OSError) as e:
        raise click.ClickException(str(e)) from e
    ui.note(message)
    if not ok:
        ctx.exit(1)
