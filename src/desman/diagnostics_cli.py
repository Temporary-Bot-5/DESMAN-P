"""Local diagnostic journal controls."""

import json
import sqlite3

import click

from desman import ui
from desman.config import ConfigManager
from desman.config_cli import load_config
from desman.core import diag, operator
from desman.global_cli import journal
from desman.i18n import t


def perform(manager: ConfigManager, conn: sqlite3.Connection | None, action: str) -> bool:
    if action == "status":
        return manager.load().diagnostics
    with journal(conn) as opened:
        if action == "clear":
            diag.clear()
            on = manager.load().diagnostics
        else:
            with manager.edit() as config:
                config.diagnostics = action == "on"
            on = config.diagnostics
            diag.configure(on, config)
        operator.record(opened, "operator_diagnostics", {"action": action, "on": on})
        return on


def show(on: bool) -> None:
    ui.out(t("Diagnostics are on.") if on else t("Diagnostics are off."))


@click.command()
@click.argument("action", type=click.Choice(["status", "on", "off", "clear"]), default="status")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def diagnostics(action: str, as_json: bool) -> None:
    """Show, switch or clear the diagnostic journal."""
    on = perform(load_config(), None, action)
    if as_json:
        click.echo(json.dumps({"on": on}))
    else:
        show(on)
