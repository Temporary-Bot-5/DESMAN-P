"""`desman tools`: the tools DESMAN made for itself (ROADMAP SC.4, ADR 0025 §4).

Bodies shared by the CLI and the chat's catalog (`commands.py`): list and show read; add,
approve and remove print what they would do and act only with `--yes` (the chat asks in its
window instead).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import click
from rich.text import Text

from desman import actions, extensions, runs, ui
from desman.config_cli import json_option
from desman.core import db
from desman.core.policy import EXT_PREFIX
from desman.core.sandbox import Sandbox, SandboxUnavailable
from desman.core.store import Store
from desman.core.workspace import PathEscapeError
from desman.i18n import t
from desman.protected_cli import db_option


def proposals(store: Store) -> dict[str, list[extensions.Proposed]]:
    """Tools finished tasks proposed that are not installed, by the task's short id."""
    with db.read_snapshot(store.conn):
        tasks = store.conn.execute(
            "SELECT DISTINCT tasks.id FROM tasks JOIN audit_log ON audit_log.task_id = tasks.id "
            "WHERE audit_log.action = ? ORDER BY tasks.created_at DESC, tasks.id",
            (extensions.PROPOSED,),
        ).fetchall()
        found: dict[str, list[extensions.Proposed]] = {}
        for (task_id,) in tasks:
            items = [
                item
                for item in extensions.proposed(store, task_id)
                if not extensions.present(store.conn, item.name)
            ]
            if items:
                found[store.short_id(task_id)] = items
        return found


def list_data(store: Store) -> dict[str, Any]:
    root = extensions.root_for(store.conn)
    with db.read_snapshot(store.conn):
        present = extensions.installed(store.conn)
        unreadable = [
            name
            for (name,) in store.conn.execute("SELECT DISTINCT name FROM extensions ORDER BY name")
            if name not in present and extensions.present(store.conn, name)
        ]
    return {
        "installed": [
            {
                "name": item.name,
                "tool": EXT_PREFIX + item.name,
                "description": item.manifest.description,
                "state": extensions.state(root, item),
                "at": item.at,
            }
            for item in present.values()
        ]
        + [
            # Approved under rules this version cannot read: off; the person may remove it.
            {
                "name": name,
                "tool": EXT_PREFIX + name,
                "description": "",
                "state": "unreadable",
                "at": None,
            }
            for name in unreadable
        ],
        "proposed": {
            ref: [
                {"name": item.name, "reason": item.reason, "several": len(items) > 1}
                for item in items
            ]
            for ref, items in proposals(store).items()
        },
    }


def print_list(data: dict[str, Any], *, chat: bool = False) -> None:
    command = "/tools" if chat else "desman tools"
    if not data["installed"] and not data["proposed"]:
        ui.note(t("No tools are installed or proposed."))
        return
    if data["installed"]:
        ui.section(t("Installed tools"))
        for item in data["installed"]:
            ui.out(
                Text(
                    f"{item['name']}: "
                    + ui.confirmation_text(item["description"])
                    + f" ({extensions.state_text(item['state'])})"
                )
            )
    if data["proposed"]:
        ui.section(t("Proposed by tasks"))
        for ref, items in data["proposed"].items():
            for item in items:
                which = f" --name {item['name']}" if item.get("several") else ""
                ui.out(
                    Text(
                        t(
                            "{name} (task {task}): {command}",
                            name=item["name"],
                            task=ref,
                            command=f"{command} add {ref}{which}",
                        )
                    )
                )


def show_data(store: Store, name: str) -> dict[str, Any]:
    with db.read_snapshot(store.conn):
        item = extensions.installed(store.conn).get(name)
        past = extensions.history(store.conn, name)
        unreadable = item is None and extensions.present(store.conn, name)
    if item is None and not past:
        raise click.ClickException(t("No tool named {name} is installed.", name=name))
    data: dict[str, Any] = {
        "name": name,
        "history": [entry.model_dump() for entry in past],
    }
    if unreadable:
        data.update(tool=EXT_PREFIX + name, state="unreadable")
    if item is not None:
        data.update(
            tool=EXT_PREFIX + name,
            state=extensions.state(extensions.root_for(store.conn), item),
            manifest=item.manifest.model_dump(),
            files=item.files,
            folder=str(extensions.root_for(store.conn) / name),
        )
    return data


def print_show(data: dict[str, Any]) -> None:
    ui.section(data["name"])
    if "manifest" in data:
        manifest = data["manifest"]
        ui.out(
            Text(
                t(
                    "What it does: {description}",
                    description=ui.confirmation_text(manifest["description"]),
                )
            )
        )
        ui.out(Text(t("State: {state}", state=extensions.state_text(data["state"]))))
        ui.out(Text(t("Folder: {path}", path=data["folder"])))
        for path, digest in data["files"].items():
            ui.out(Text(f"  {path} SHA-256 {digest}"))
    elif "state" in data:
        ui.out(Text(t("State: {state}", state=extensions.state_text(data["state"]))))
    else:
        ui.note(t("Not installed now."))
    for entry in data["history"]:
        task = f" ({entry['task_id']})" if entry["task_id"] else ""
        ui.out(Text(f"{entry['at']} {_ACTIONS[entry['action']]()}{task}"))


_ACTIONS: dict[str, Callable[[], str]] = {
    "add": lambda: t("installed"),
    "approve": lambda: t("approved again"),
    "remove": lambda: t("removed"),
}


def change_preview(plan: extensions.Plan | None, name: str) -> tuple[list[str], list[str]]:
    if plan is not None:
        return extensions.preview(plan)
    return [t("Remove the tool {name}: its files are deleted, its history kept.", name=name)], []


def plan_for(
    store: Store, action: str, target: str, name: str | None = None
) -> extensions.Plan | None:
    """The checked plan of an add or approve (None for a removal). Raises ClickException."""
    try:
        if action == "add":
            return extensions.plan_add(store, actions.find_task(store, target), name)
        if action == "approve":
            return extensions.plan_approve(store, target)
        if not extensions.present(store.conn, target):
            raise extensions.Refused(t("No tool named {name} is installed.", name=target))
        return None
    except extensions.Refused as e:
        raise click.ClickException(str(e)) from e


def carry_out(
    store: Store,
    plan: extensions.Plan | None,
    name: str,
    *,
    session_id: str | None = None,
    sandbox: Sandbox | None = None,
) -> str:
    """Do it; the line that says what was done. Raises ClickException."""
    try:
        if plan is None:
            extensions.remove(store, name, session_id=session_id)
            return t("Removed the tool {name}.", name=name)
        runs.guard(store)  # the tests run code: not while protected files are unapproved
        tests = extensions.run_tests(store, plan, sandbox if sandbox is not None else Sandbox())
        if not tests.passed:
            raise extensions.Refused(
                t("The tool's tests failed; nothing was installed.")
                # pytest's output of code a model wrote: no terminal control characters.
                + "\n"
                + ui.confirmation_text(tests.output, multiline=True)
            )
        extensions.carry_out(store, plan, tests, session_id=session_id)
    except extensions.Refused as e:
        raise click.ClickException(str(e)) from e
    except (SandboxUnavailable, OSError, PathEscapeError, sqlite3.Error) as e:
        raise click.ClickException(
            t("The tool could not be installed: {error}", error=str(e)[:500])
        ) from e
    if plan.action == "add":
        return t(
            "Installed the tool {name}. Tasks use it while the extensions permission is on.",
            name=plan.name,
        )
    return t("Approved the tool {name} as it is now.", name=plan.name)


# ── The CLI ──────────────────────────────────────────────────────────────────


@click.group("tools", invoke_without_command=True)
@db_option
@json_option
@click.pass_context
def tools_group(ctx: click.Context, db_path: Path | None, as_json: bool) -> None:
    """Tools DESMAN made for itself: list, install, approve, remove."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(list_command, db_path=db_path, as_json=as_json)
    else:
        defaults = ctx.default_map = dict(ctx.default_map or {})
        values = defaults.setdefault(ctx.invoked_subcommand, {})
        if db_path is not None:
            values["db_path"] = db_path
        if as_json:
            values["as_json"] = True


@tools_group.command("list")
@db_option
@json_option
def list_command(db_path: Path | None, as_json: bool) -> None:
    """List installed tools and the tools tasks proposed."""
    store = actions.open_existing(db_path)
    with closing(store.conn):
        data = list_data(store)
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print_list(data)


@tools_group.command("show")
@click.argument("name")
@db_option
@json_option
def show_command(name: str, db_path: Path | None, as_json: bool) -> None:
    """Show an installed tool: what it does, its files and its history."""
    store = actions.open_existing(db_path)
    with closing(store.conn):
        data = show_data(store, name)
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print_show(data)


def _change(
    action: str,
    target: str,
    db_path: Path | None,
    as_json: bool,
    yes: bool,
    name: str | None = None,
) -> None:
    store = actions.open_existing(db_path)
    with closing(store.conn):
        plan = plan_for(store, action, target, name)
        tool = plan.name if plan is not None else target
        lines, warnings = change_preview(plan, tool)
        echo: Callable[[str], None] = (
            (lambda line: click.echo(line, err=True))
            if as_json
            else (lambda line: ui.out(Text(line)))
        )
        for line in lines:
            echo(line)
        for warning in warnings:
            if as_json:
                click.echo(warning, err=True)
            else:
                ui.warn(warning)
        if not yes:
            message = t("Add --yes to do it.")
            if as_json:
                click.echo(message, err=True)
                click.echo(
                    json.dumps(
                        {"name": tool, "action": action, "done": False, "preview": lines},
                        ensure_ascii=False,
                    )
                )
            else:
                ui.note(message)
            return
        done = carry_out(store, plan, tool)
    if as_json:
        click.echo(json.dumps({"name": tool, "action": action, "done": True}))
    else:
        ui.ok(done)


@tools_group.command("add")
@click.argument("task")
@click.option("--name", default=None, help="Which tool, when the task proposed several.")
@click.option("--yes", is_flag=True, help="Install after showing what it is.")
@db_option
@json_option
def add_command(
    task: str, name: str | None, yes: bool, db_path: Path | None, as_json: bool
) -> None:
    """Install the tool TASK proposed, after its tests pass in the sandbox."""
    _change("add", task, db_path, as_json, yes, name)


@tools_group.command("approve")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Approve after showing what changed.")
@db_option
@json_option
def approve_command(name: str, yes: bool, db_path: Path | None, as_json: bool) -> None:
    """Approve an installed tool's files as they are now (after they changed)."""
    _change("approve", name, db_path, as_json, yes)


@tools_group.command("remove")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Remove after showing what goes.")
@db_option
@json_option
def remove_command(name: str, yes: bool, db_path: Path | None, as_json: bool) -> None:
    """Remove an installed tool; its history is kept."""
    _change("remove", name, db_path, as_json, yes)
