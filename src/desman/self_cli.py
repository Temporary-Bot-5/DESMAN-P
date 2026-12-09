"""`desman self check` (ROADMAP SC.4c-1, ADR 0027): one model on bugs planted in DESMAN's code
(`desman.bench_self`), kept in `self_checks`."""

from __future__ import annotations

import json
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

import click
from rich.text import Text

from desman import bench_cli, bench_self, runs, selfcode, ui
from desman.config import Config
from desman.config_cli import json_option, load_config
from desman.core import db, protected
from desman.core.policy import PolicyError
from desman.core.sandbox import Sandbox
from desman.core.store import Store
from desman.core.workspace import workspace_root_for
from desman.i18n import t
from desman.llm import router
from desman.master_cli import valid_label
from desman.protected_cli import connect, db_option

_PREFIX = "desman-selfcheck-"


def check_notice(model: str) -> str:
    return t(
        "Check whether {model} can change DESMAN’s code: it fixes bugs planted in copies of it, "
        "and code runs hidden tests. This spends its provider’s quota.",
        model=model,
    )


def sandbox_ready(config: Config) -> Sandbox:
    sandbox = bench_cli.sandbox_ready(config)
    if (problem := selfcode.check_tool(sandbox).ready()) is not None:
        raise click.ClickException(
            t(
                "There is no sandbox to run code in ({reason}). Set it up with `desman sandbox "
                "setup`.",
                reason=problem,
            )
        )
    return sandbox


def run_check(
    store: Store, config: Config, model: str, *, as_json: bool = False, warn: bool = True
) -> dict[str, Any]:
    """Run the cases on a database of their own next to the person's, and keep the check in
    theirs. `warn`: say first that it spends quota (the chat has said so in its window)."""
    label = valid_label(model, config)
    provider, model_id = label.split("/", 1)
    runs.guard(store)
    sandbox = sandbox_ready(config)
    if warn:
        ui.warn(check_notice(label), stderr=as_json)
    home = workspace_root_for(store.conn).parent
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    bench_cli._sweep(home, _PREFIX)
    try:
        with (
            tempfile.TemporaryDirectory(
                prefix=_PREFIX, dir=home, ignore_cleanup_errors=True
            ) as folder,
            closing(db.open_db(Path(folder) / "desman.db")) as conn,
        ):
            # Checked against the person's approval of the protected files, not the shipped one.
            protected.carry(store.conn, conn)
            result = bench_self.run(
                Store(conn),
                config,
                provider,
                model_id,
                sandbox,
                calls_conn=store.conn,
                load_config=lambda: load_config().load(),
                on_case=lambda case: ui.warn(t("Case {case}…", case=case), stderr=as_json),
                on_pause=lambda seconds: ui.provider_wait(seconds, as_json),
                on_sandbox_pause=lambda seconds, reason: ui.sandbox_wait(seconds, reason, as_json),
            )
    except selfcode.SelfCodeError as e:
        raise click.ClickException(
            t("DESMAN's own code cannot be changed from here: {error}", error=e)
        ) from e
    except router.NoProvider as e:
        raise click.ClickException(str(e)) from e
    except PolicyError as e:
        raise click.ClickException(t("Cannot use the tool policy: {error}", error=e)) from e
    except protected.Blocked as e:
        raise click.ClickException(runs.blocked(e.changes)) from e
    except protected.ProtectedError as e:
        raise click.ClickException(t("Cannot check the protected files: {error}", error=e)) from e
    bench_self.record(store.conn, result)
    return result.model_dump(mode="json") | {"solved": result.solved, "total": len(result.cases)}


def print_check(data: dict[str, Any]) -> None:
    table = ui.table(t("Case"), t("Status"), t("Reason"))
    for case in data["cases"]:
        status = t("Passed") if case["solved"] else t("Did not pass")
        table.add_row(
            case["id"],
            status if case["judged"] else t("Unfinished"),
            Text(case["reason"] or ""),
        )
    ui.out(table)
    ui.out(t("Solved: {solved} of {total}.", solved=data["solved"], total=data["total"]))
    if data["outcome"] == "passed":
        ui.ok(t("{model} passed the self-change check.", model=data["model"]))
    elif data["outcome"] == "failed":
        ui.warn(t("{model} did not pass the self-change check.", model=data["model"]))
    else:
        ui.warn(t("The check is unfinished: it says nothing about the model. Try again later."))


@click.group("self")
def self_group() -> None:
    """Which models may change DESMAN's own code."""


@self_group.command("check")
@click.argument("model", metavar="PROVIDER/MODEL")
@db_option
@json_option
def check_command(model: str, db_path: Path | None, as_json: bool) -> None:
    """Check one model on bugs planted in DESMAN's code. Needs shell_execution and the sandbox.
    A completed check exits 0 even if it did not pass."""
    config = load_config().load()
    with closing(connect(db_path)) as conn:
        data = run_check(Store(conn), config, model, as_json=as_json)
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False))
    else:
        print_check(data)
