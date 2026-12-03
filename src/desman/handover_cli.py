"""List and decide hand-overs through the CLI and the chat."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import click
from rich.text import Text

from desman import actions, handover, runs, ui
from desman.config import ConfigError, ConfigManager
from desman.config_cli import json_option, load_config
from desman.core import db
from desman.core.store import Store
from desman.i18n import t, tn
from desman.protected_cli import db_option

_PLAIN_DATA_TYPES = frozenset(
    {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".png", ".jpg", ".jpeg", ".gif", ".webp"}
)


def permission_hint(ref: str, *, chat: bool = False) -> str:
    return t(
        "The task requested a file or folder handover. Run {grant}, then {apply}.",
        grant=f"{'/permissions' if chat else 'desman permissions'} --grant fs_outside_access",
        apply=f"{'/handover' if chat else 'desman handover'} apply {ref}",
    )


def require_permission(manager: ConfigManager, ref: str, *, chat: bool = False) -> None:
    try:
        allowed = manager.load().permissions.fs_outside_access
    except ConfigError as e:
        raise click.ClickException(str(e)) from e
    if not allowed:
        raise click.ClickException(permission_hint(ref, chat=chat))


def postponed(ref: str) -> str:
    return t("Postponed: {command}", command=f"/handover apply {ref}")


def preview(requests: list[handover.Pending]) -> tuple[list[str], list[str]]:
    lines = []
    warnings = []
    for item in requests:
        if item.last_failure is not None:
            lines.append(actions.handover_status(item))
        path = ui.confirmation_text(item.resolved or item.path)
        if item.op == "make_folder":
            lines.append(t("Create folder {path}", path=path))
        else:
            file = Path(item.resolved or item.path)
            name = ui.confirmation_text(Path(item.source).name if item.source else file.name)
            if item.size is None:
                lines.append(t("Copy file {name} to {path}", name=name, path=path))
            else:
                lines.append(
                    t(
                        "Copy file {name} ({size}, SHA-256 {digest}) to {path}",
                        name=name,
                        size=tn(item.size, "{n} byte", "{n} bytes"),
                        digest=item.sha256,
                        path=path,
                    )
                )
            if file.suffix.lower() not in _PLAIN_DATA_TYPES:
                warnings.append(t("Script or program: {path}", path=path))
        if item.refusal is not None:
            warnings.append(
                t(
                    "Refused handover to {path}: {reason}",
                    path=path,
                    reason=handover.reason_text(item.refusal),
                )
            )
    if lines:
        lines.append(t("Your existing files are kept as they are."))
    return lines, warnings


def decision_lines(results: list[handover.Decision], *, aliases_only: bool = False) -> list[str]:
    lines = []
    for result in results:
        path = ui.confirmation_text(result.path if aliases_only else result.resolved or result.path)
        reason = handover.reason_text(result.reason)
        if result.state == "applied":
            lines.append(t("Applied handover: {path}", path=path))
        elif result.state == "declined":
            line = t("Declined handover: {path}", path=path)
            lines.append(f"{line} ({reason})" if reason else line)
        elif result.state == "refused":
            lines.append(t("Refused handover to {path}: {reason}", path=path, reason=reason))
        else:
            lines.append(t("Failed handover to {path}: {reason}", path=path, reason=reason))
    return lines or [t("No handovers await your decision.")]


def listing(store: Store) -> dict[str, list[handover.Pending]]:
    with db.read_snapshot(store.conn):
        tasks = store.conn.execute(
            "SELECT DISTINCT tasks.id FROM tasks JOIN audit_log ON audit_log.task_id = tasks.id "
            "WHERE audit_log.action = ? ORDER BY tasks.created_at DESC, tasks.id",
            (handover.REQUESTED,),
        )
        return {
            store.short_id(task_id): requests
            for (task_id,) in tasks
            if (requests := handover.pending(store, task_id))
        }


def list_output(store: Store, *, as_json: bool = False) -> dict[str, list[dict[str, object]]]:
    found = {ref: handover.prepare(store, items) for ref, items in listing(store).items()}
    data = {ref: [item.model_dump(mode="json") for item in items] for ref, items in found.items()}
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    elif not found:
        ui.note(t("No handovers await your decision."))
    else:
        for ref, items in found.items():
            ui.section(ref)
            lines, warnings = preview(items)
            for line in lines:
                ui.out(Text(line))
            for warning in warnings:
                ui.warn(warning)
    return data


def settle(
    store: Store,
    requests: list[handover.Pending],
    *,
    apply: bool,
    manager: ConfigManager | None = None,
    session_id: str | None = None,
) -> list[handover.Decision]:
    if not requests:
        return []

    def check_apply() -> bool:
        runs.guard(store)
        config = manager if manager is not None else load_config()
        require_permission(config, store.short_id(requests[0].task_id), chat=manager is not None)
        return True

    if apply:
        check_apply()
    try:
        return handover.decide(
            store, requests, apply=apply, session_id=session_id, allowed=check_apply
        )
    except OSError as e:
        raise click.ClickException(handover.reason_text("io_error")) from e


@click.group("handover", invoke_without_command=True)
@db_option
@json_option
@click.pass_context
def handover_group(ctx: click.Context, db_path: Path | None, as_json: bool) -> None:
    """Review requests to put files or folders on your computer."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(list_command, db_path=db_path, as_json=as_json)
    else:
        defaults = ctx.default_map = dict(ctx.default_map or {})
        values = defaults.setdefault(ctx.invoked_subcommand, {})
        if db_path is not None:
            values["db_path"] = db_path
        if as_json:
            values["as_json"] = True


@handover_group.command("list")
@db_option
@json_option
def list_command(db_path: Path | None, as_json: bool) -> None:
    """List file and folder requests awaiting your decision."""
    store = actions.open_existing(db_path)
    with closing(store.conn):
        list_output(store, as_json=as_json)


def _decide(
    task: str, db_path: Path | None, *, apply: bool, as_json: bool, yes: bool = False
) -> None:
    store = actions.open_existing(db_path)
    with closing(store.conn):
        requests = handover.pending(store, actions.find_task(store, task))
        if apply:
            requests = handover.prepare(store, requests)
            lines, warnings = preview(requests)
            message = (
                t("Add --yes to apply these handovers.")
                if requests
                else t("No handovers await your decision.")
            )
            if as_json:
                for line in [*lines, *warnings]:
                    click.echo(line, err=True)
                if not yes:
                    click.echo(message, err=True)
                    click.echo(json.dumps([item.model_dump(mode="json") for item in requests]))
            else:
                with ui.chat_output(False):
                    for line in lines:
                        ui.out(Text(line))
                    for warning in warnings:
                        ui.warn(warning)
                    if not yes:
                        ui.note(message)
            if not yes:
                return
        results = settle(store, requests, apply=apply)
        if as_json:
            click.echo(json.dumps([handover.decision_details(item) for item in results]))
        else:
            with ui.chat_output(False):
                for line in decision_lines(results):
                    ui.out(Text(line))
        if apply and yes and any(item.state in {"failed", "refused"} for item in results):
            raise click.exceptions.Exit(1)


@handover_group.command("apply")
@click.argument("task")
@db_option
@json_option
@click.option("--yes", is_flag=True, help="Apply after showing the preview.")
def apply_command(task: str, db_path: Path | None, as_json: bool, yes: bool) -> None:
    """Apply the pending handovers for TASK."""
    _decide(task, db_path, apply=True, as_json=as_json, yes=yes)


@handover_group.command("decline")
@click.argument("task")
@db_option
@json_option
def decline_command(task: str, db_path: Path | None, as_json: bool) -> None:
    """Decline the pending handovers for TASK."""
    _decide(task, db_path, apply=False, as_json=as_json)
