"""`desman bench code` (ROADMAP L.7, ADR 0026): the code tasks with hidden tests
(`desman.bench_code`) run on the person's models, kept in `code_checks` for `desman stats`."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import click
from rich.text import Text

from desman import bench_code, runs, ui
from desman.config import Config
from desman.config_cli import json_option, load_config
from desman.core import db, protected
from desman.core.policy import PolicyError
from desman.core.sandbox import Sandbox
from desman.core.states import TaskStatus
from desman.core.store import Store
from desman.core.workspace import workspace_root_for
from desman.i18n import t
from desman.llm import router
from desman.master_cli import valid_label
from desman.protected_cli import connect, db_option

_PREFIX = "desman-codebench-"
_STALE_SECONDS = 2 * 24 * 3600


def _sweep(home: Path, prefix: str = _PREFIX) -> None:
    """Remove the folders of runs that were killed: nothing in them written for two days."""
    cutoff = time.time() - _STALE_SECONDS
    for folder in home.glob(f"{prefix}*"):
        with suppress(OSError):
            if not folder.is_dir() or folder.is_symlink():
                continue
            files = [folder, *folder.glob("desman.db*")]
            if max(path.stat().st_mtime for path in files) < cutoff:
                shutil.rmtree(folder, ignore_errors=True)


def notice(model: str | None) -> str:
    if model is None:
        return t("Run the code tasks with hidden tests on your models. This spends their quota.")
    return t(
        "Run the code tasks with hidden tests on {model}. This spends its provider’s quota.",
        model=model,
    )


def sandbox_ready(config: Config) -> Sandbox:
    """The sandbox the cases' code runs in; refused while the person keeps commands off, and
    where the sandbox could read the hidden tests."""
    if not config.permissions.shell_execution:
        raise click.ClickException(
            t(
                "The code tasks run the code they produce: turn on shell_execution first "
                "(`desman permissions`)."
            )
        )
    sandbox = Sandbox()
    if (problem := sandbox.unavailable()) is not None:
        raise click.ClickException(
            t(
                "There is no sandbox to run code in ({reason}). Set it up with `desman sandbox "
                "setup`.",
                reason=problem,
            )
        )
    if (folder := bench_code.exposed(sandbox)) is not None:
        raise click.ClickException(
            t(
                "DESMAN is installed in {folder}, which the sandbox can read, so the code being "
                "measured could read the hidden tests. Install DESMAN in your home folder.",
                folder=folder,
            )
        )
    return sandbox


def run_code(
    store: Store, config: Config, model: str | None, *, as_json: bool = False, warn: bool = True
) -> dict[str, Any]:
    """Run the cases on a database of their own next to the person's, keep each judged case
    in theirs as it ends, and return the run. `warn`: say first that it spends quota (the
    chat has said so in its window)."""
    label = None if model is None else valid_label(model, config)
    provider, model_id = (None, None) if label is None else label.split("/", 1)
    runs.guard(store)
    sandbox = sandbox_ready(config)
    if warn:
        ui.warn(notice(label), stderr=as_json)
    keep = bench_code.Keeper(store.conn, bench_code.VERSION, "real")
    # Next to the person's database and workspaces: every sandbox backend can reach it.
    home = workspace_root_for(store.conn).parent
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _sweep(home)
    try:
        with (
            tempfile.TemporaryDirectory(
                prefix=_PREFIX, dir=home, ignore_cleanup_errors=True
            ) as folder,
            closing(db.open_db(Path(folder) / "desman.db")) as conn,
        ):
            # Checked against the person's approval of the protected files, not the shipped one.
            protected.carry(store.conn, conn)
            result = bench_code.run(
                Store(conn),
                "real",
                sandbox,
                config=config,
                provider=provider,
                model=model_id,
                calls_conn=store.conn,
                load=lambda: load_config().load(),
                keep=keep,
                on_pause=lambda seconds: ui.provider_wait(seconds, as_json),
                on_sandbox_pause=lambda seconds, reason: ui.sandbox_wait(seconds, reason, as_json),
            )
    except router.NoProvider as e:
        raise click.ClickException(str(e)) from e
    except PolicyError as e:
        raise click.ClickException(t("Cannot use the tool policy: {error}", error=e)) from e
    except protected.Blocked as e:
        raise click.ClickException(runs.blocked(e.changes)) from e
    except protected.ProtectedError as e:
        raise click.ClickException(t("Cannot check the protected files: {error}", error=e)) from e
    return {
        "run": keep.run,
        "version": result.version,
        "solved": result.solved,
        "total": len(result.cases),
        "stopped": result.stopped,
        "cases": [case.model_dump(mode="json") for case in result.cases],
    }


def print_run(data: dict[str, Any]) -> None:
    labels = {
        TaskStatus.ACTIVE: t("unfinished"),
        TaskStatus.NEEDS_HUMAN: t("needs human"),
        TaskStatus.DONE: t("done"),
        TaskStatus.FAILED: t("failed"),
        TaskStatus.CANCELLED: t("cancelled"),
    }
    table = ui.table(t("Case"), t("Task"), t("Hidden tests"), t("Model"), t("Reason"))
    for case in data["cases"]:
        if not case["tested"]:
            tests = Text(t("not run"), style="muted")
        else:
            tests = Text(
                t("{passed} passed, {failed} failed", passed=case["passed"], failed=case["failed"]),
                style="good" if case["solved"] else "bad",
            )
        who = f"{case['provider']}/{case['model']}" if case["provider"] else "—"
        table.add_row(
            case["id"],
            labels[TaskStatus(case["status"])],
            tests,
            Text(who),
            Text(case["reason"] or ""),
        )
    ui.out(table)
    ui.note(t("Solved: {solved} of {total}.", solved=data["solved"], total=data["total"]))
    stopped = data["stopped"]
    if stopped == "limit":
        ui.warn(
            t(
                "A provider’s limit paused a task, so the run stopped there. Try again later "
                "or name another model."
            )
        )
    elif stopped == "provider":
        ui.warn(
            t(
                "A provider failed a task (a limit, an outage or a refusal), so the run stopped "
                "there. Try again later or name another model."
            )
        )
    elif stopped == "tests":
        ui.warn(
            t(
                "The hidden tests could not run (no sandbox, or too little disk space), so the "
                "run stopped there. Try again later."
            )
        )
    elif stopped == "sandbox":
        ui.warn(t("The sandbox paused a task, so the run stopped there. Try again later."))
    elif stopped == "shell_off":
        ui.warn(t("shell_execution was turned off, so the run stopped there."))
    if any(not case["judged"] for case in data["cases"]):
        ui.note(t("Cases that say nothing about the model are not counted in `desman stats`."))
    ui.note(t("`desman stats` shows the share each model solved."))


@click.group("bench")
def bench() -> None:
    """Measure how well DESMAN works."""


@bench.command("code")
@click.argument("model", required=False, metavar="[PROVIDER/MODEL]")
@db_option
@json_option
def code_command(model: str | None, db_path: Path | None, as_json: bool) -> None:
    """Run the code tasks with hidden tests on your models (or on one named model), and keep
    the outcome for `desman stats`. Spends the providers' quota; needs shell_execution and
    the sandbox."""
    config = load_config().load()
    with closing(connect(db_path)) as conn:
        data = run_code(Store(conn), config, model, as_json=as_json)
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False))
    else:
        print_run(data)
