"""CLI for DESMAN(P).

G.7b reports independent proposal check hand-ins alongside job events.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import click
from pydantic import ValidationError

from desman import (
    __version__,
    actions,
    automaton,
    bench_code,
    bench_self,
    commands,
    documents,
    i18n,
    knowledge,
    proposals_cli,
    providers,
    runs,
    selfcode,
    task_files,
    ui,
)
from desman.actions import find_task, open_existing, open_user_db, print_report
from desman.bench_cli import bench
from desman.chat import Chat
from desman.cli_args import FreeText
from desman.config import Config, ConfigError, ConfigManager, MasterChoices, Tuning, open_config
from desman.config_cli import (
    behaviour,
    config,
    interface,
    keys,
    language,
    load_config,
    parse_window,
    permissions,
    personalize,
    run_wizard,
    usage,
)
from desman.core import calls, db, diag
from desman.core.coordinator import DEFAULT_POLL_SECONDS, Coordinator, RunResult, WorkResult
from desman.core.models import Kind, Origin, Priority, TaskSpec
from desman.core.policy import Access
from desman.core.report import InboxWatch, TaskReport, inbox, task_report
from desman.core.sandbox import Sandbox
from desman.core.sessions import Sessions
from desman.core.states import SubtaskStatus, TaskStatus
from desman.core.stats import collect
from desman.core.store import DEFAULT_LEASE_SECONDS, Store
from desman.core.web import Web
from desman.core.workspace import PathEscapeError, Workspace, workspace_root_for
from desman.diagnostics_cli import diagnostics
from desman.docker_cli import docker
from desman.global_cli import global_group
from desman.handover_cli import handover_group
from desman.i18n import t, tn
from desman.info import print_project_info
from desman.llm import router
from desman.llm import waiting as provider_wait
from desman.llm.base import LLM
from desman.llm.fake import FakeLLM, ScriptExhausted
from desman.master_cli import master
from desman.messenger_cli import register_commands
from desman.models_cli import models
from desman.modules_cli import modules
from desman.net import node
from desman.nodes_cli import nodes_group
from desman.operator_cli import operator_group
from desman.planner import Planned, master_plan, must_run, plan, template_plan
from desman.proposals_cli import proposals_group
from desman.protected_cli import protected_group
from desman.report_cli import report_group
from desman.sandbox_cli import sandbox
from desman.search_cli import search
from desman.self_cli import self_group
from desman.stdio import configure_output
from desman.tools_cli import tools_group
from desman.tuning_cli import tuning
from desman.uninstall_cli import uninstall

F = TypeVar("F", bound=Callable[..., Any])

# Exit codes of `run`, `resume` and `status`, so scripts can tell outcomes apart.
EXIT_DONE = 0
EXIT_NEEDS_HUMAN = 3
EXIT_PAUSED = 4
EXIT_STOPPED = 5  # failed or cancelled
EXIT_ACTIVE = 6  # still in progress (someone holds a lease, or nobody has run it)


def db_option(command: F) -> F:
    return click.option(
        "--db",
        "db_path",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="Database file (default: $DESMAN_DATA_DIR/desman.db or ~/.local/share/desman/desman.db).",
    )(command)


class DesmanGroup(click.Group):
    """The root command: switches to the configured language before Click reads the
    arguments, so help and Click's own errors are translated too."""

    def main(self, *args: Any, **kwargs: Any) -> Any:
        configure_output()
        try:
            config = open_config().load()
        except (ConfigError, OSError):
            config = None
        diag.configure(config is not None and config.diagnostics, config)
        i18n.set_language(config.language if config is not None else "en")
        i18n.translate_commands(self)
        return super().main(*args, **kwargs)

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        with suppress(Exception):
            self._diagnostic_start(args)
        try:
            return super().parse_args(ctx, args)
        except click.UsageError as exc:
            self._usage_error(ctx, exc)
            raise
        except click.ClickException as exc:
            diag.exception("cli", exc)
            raise

    @staticmethod
    def _usage_error(ctx: click.Context, exc: click.UsageError) -> None:
        diag.event(
            "exception",
            where="cli",
            type=type(exc).__name__,
            command=(exc.ctx or ctx).command_path,
        )

    @staticmethod
    def _with_choices(ctx: click.Context, exc: click.UsageError) -> click.UsageError:
        """A missing argument with the values DESMAN knows for it (`keys add` lists the
        providers), so the person sees what to type."""
        param = getattr(exc, "param", None)
        if (
            not isinstance(exc, click.MissingParameter)
            or not isinstance(param, click.Argument)
            or isinstance(param.type, click.Choice)  # Click lists those itself
            or exc.message
        ):
            return exc
        path: list[str] = []
        level: click.Context | None = exc.ctx or ctx
        while level is not None and level.parent is not None:  # the program's own name left out
            path.insert(0, level.info_name or "")
            level = level.parent
        try:
            config = open_config().load()
        except (ConfigError, OSError):
            config = None
        names = [str(c.value) for c in commands.missing_choices(" ".join(path), param, config)]
        if not names:
            return exc
        return click.MissingParameter(
            t("Choose from: {names}.", names=", ".join(names)),
            ctx=exc.ctx,
            param=param,
        )

    def _diagnostic_start(self, args: list[str]) -> None:
        if not diag.enabled():
            return

        import platform

        command: click.Command = self
        subcommands: list[str] = []
        options: set[str] = set()
        skip = 0
        for arg in args:
            if skip:
                skip -= 1
                continue
            if arg == "--":
                break
            name, equals, _ = arg.partition("=")
            if name in {"--help", "-h"}:
                options.add(name)
                break
            option = next(
                (
                    param
                    for param in command.params
                    if isinstance(param, click.Option)
                    and name in (*param.opts, *param.secondary_opts)
                ),
                None,
            )
            if option is not None:
                options.add(name)
                if not option.is_flag and not option.count:
                    skip = option.nargs - bool(equals)
                continue
            if isinstance(command, click.Group):
                child = command.commands.get(arg)
                if child is None:
                    break
                subcommands.append(arg)
                command = child
        diag.event(
            "start",
            version=__version__,
            python=platform.python_version(),
            system=f"{platform.system()} {platform.release()}",
            command=" ".join(["desman", *(subcommands or ["chat"])]),
            options=sorted(options),
        )

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except click.UsageError as exc:
            self._usage_error(ctx, exc)
            shown = self._with_choices(ctx, exc)
            if shown is not exc:
                raise shown from None
            raise
        except (
            click.exceptions.Exit,
            click.Abort,
            ui.Cancelled,
            KeyboardInterrupt,
            runs.ModuleWaiting,
        ):
            raise
        except Exception as exc:
            diag.exception("cli", exc)
            raise


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    # Not click.version_option: it fixes its message at import, before the language is known.
    if value and not ctx.resilient_parsing:
        click.echo(t("{prog}, version {version}", prog="desman", version=__version__))
        ctx.exit()


@click.group(cls=DesmanGroup, invoke_without_command=True)
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version and exit.",
)
@click.option(
    "-c",
    "--continue",
    "resume",
    is_flag=True,
    help="Continue the last chat session instead of starting a new one.",
)
@click.option(
    "-t",
    "--temporary",
    is_flag=True,
    help="A temporary chat: nothing said is kept, it is erased when you leave.",
)
@click.option("--launcher", is_flag=True, hidden=True)
@click.pass_context
def cli(ctx: click.Context, resume: bool, temporary: bool, launcher: bool) -> None:
    """DESMAN(P) - Decentralized Self-Evolving Modular Agents Network (Prototype)"""
    if ctx.invoked_subcommand is not None:
        if resume or temporary:
            raise click.UsageError(t("-c and -t are for the chat: give them without a command."))
        return
    try:
        if resume and temporary:
            raise click.UsageError(
                t("A temporary chat starts afresh: -c and -t do not go together.")
            )
        _open_interface(resume, temporary)
    except ui.Cancelled:
        return
    except (click.Abort, click.exceptions.Exit):
        raise
    except Exception as error:
        if launcher and sys.stdin.isatty() and not isinstance(error, runs.ModuleWaiting):
            diag.exception("cli", error)
        if not launcher or not sys.stdin.isatty():
            raise
        if isinstance(error, click.ClickException):
            error.show()
            code = error.exit_code
        else:
            traceback.print_exc()
            sys.stderr.flush()
            code = 1
        with suppress(ui.Cancelled, click.Abort, KeyboardInterrupt, EOFError):
            ui.text(t("Press Enter to close."))
        ctx.exit(code)


def _open_interface(resume: bool, temporary: bool) -> None:
    manager = load_config()
    if not manager.is_configured():
        with ui.chat_output():
            run_wizard(manager)
    if manager.load().interface == "gui" and _open_page(resume, temporary):
        return
    session_id = None
    while True:
        chat = _terminal_chat(manager, resume, temporary, session_id)
        if not chat.open_page:
            return
        session_id = chat.page_session
        resume = temporary = False
        if _open_page(resume, temporary, session_id):
            return


def _open_page(resume: bool, temporary: bool, session_id: str | None = None) -> bool:
    from desman.gui.app import ServerStartError, run

    try:
        run(resume, temporary, 0, True, session_id=session_id)
    except (ServerStartError, OSError) as e:
        with ui.chat_output():
            ui.error(
                t(
                    "The page could not start: {error}. Staying in the terminal chat.",
                    error=(e.detail if isinstance(e, ServerStartError) else str(e)).rstrip("."),
                )
            )
        return False
    return True


def _terminal_chat(
    manager: ConfigManager, resume: bool, temporary: bool, session_id: str | None
) -> Chat:
    with ui.chat_output():
        print_project_info(manager)
    conn = open_user_db()
    try:
        chat = Chat(Sessions(conn), resume=resume, temporary=temporary, session_id=session_id)
        chat.run()
        return chat
    finally:
        conn.close()


@cli.command()
@click.option(
    "--port",
    type=click.IntRange(0, 65535),
    default=0,
    help="Local web page port (default: automatic).",
)
@click.option(
    "--no-browser", is_flag=True, help="Print the page address without opening a browser."
)
@click.option(
    "-c",
    "--continue",
    "resume",
    is_flag=True,
    help="Continue the last chat session instead of starting a new one.",
)
@click.option(
    "-t",
    "--temporary",
    is_flag=True,
    help="A temporary chat: nothing said is kept, it is erased when you leave.",
)
@click.option("--shortcut", is_flag=True, help="Create a DESMAN shortcut.")
def gui(port: int, no_browser: bool, resume: bool, temporary: bool, shortcut: bool) -> None:
    """Open the chat as a local web page."""
    if shortcut:
        commands.create_shortcuts()
        return
    if resume and temporary:
        raise click.UsageError(t("A temporary chat starts afresh: -c and -t do not go together."))
    from desman.gui.app import run

    run(resume, temporary, port, not no_browser)


@cli.command()
@click.pass_context
def help(ctx: click.Context) -> None:
    """Show help for commands."""
    from desman.commands import print_help

    print_help(shell=True)


cli.add_command(config)
cli.add_command(keys)
cli.add_command(usage)
cli.add_command(language)
cli.add_command(permissions)
cli.add_command(personalize)
cli.add_command(diagnostics)
cli.add_command(report_group)
cli.add_command(interface)
cli.add_command(behaviour)
cli.add_command(tuning)
cli.add_command(master)
cli.add_command(bench)
cli.add_command(self_group)
cli.add_command(modules)
cli.add_command(models)
cli.add_command(search)
cli.add_command(sandbox)
cli.add_command(docker)
cli.add_command(uninstall)
cli.add_command(protected_group, name="protected")
cli.add_command(nodes_group, name="nodes")
cli.add_command(handover_group)
cli.add_command(tools_group)
cli.add_command(proposals_group, name="proposals")
register_commands(global_group)
cli.add_command(global_group, name="global")
cli.add_command(operator_group)


@cli.command("init-db")
@db_option
def init_db(db_path: Path | None) -> None:
    """Create the database or apply pending migrations. Safe to re-run."""
    path = db_path or db.default_db_path()
    actions.print_init(path, actions.init_database(path))


@cli.command()
@click.argument("task")
@db_option
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
def audit(task: str, db_path: Path | None, as_json: bool) -> None:
    """Show the full history of TASK (its id or a unique prefix of it).

    Every status change, reviewer verdict, checkpoint and discarded piece of work, in order.
    Exits with 1 if the history does not account for the current state.
    """
    store = open_existing(db_path)
    try:
        found = actions.task_history(store, task)
    finally:
        store.conn.close()
    if as_json:
        click.echo(json.dumps(found.as_json(), ensure_ascii=False, indent=2))
    else:
        actions.print_history(found)
    if found.problems:
        if as_json:
            click.echo(t("History is incomplete:"), err=True)
            for problem in found.problems:
                click.echo(f"  {problem}", err=True)
        raise SystemExit(1)


# ── Task commands ────────────────────────────────────────────────────────────


def json_option(command: F) -> F:
    return click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")(command)


def run_options(command: F) -> F:
    command = click.option(
        "--wait",
        is_flag=True,
        help="Sleep through provider pauses instead of returning (exit code 4) when only "
        "paused work is left.",
    )(command)
    return model_options(command)


def model_options(command: F) -> F:
    """How a run's agents are driven: shared by `run`, `resume` and `worker`."""
    command = click.option(
        "--no-cache",
        is_flag=True,
        help="Ask the model even when the same request already has an accepted reply "
        "(by default such a reply is reused for 7 days, which saves quota on a resume).",
    )(command)
    command = click.option(
        "--model",
        default=None,
        help="Model to use (default: the provider's free-tier default, see `desman keys check`).",
    )(command)
    command = click.option(
        "--provider",
        "provider_name",
        default=None,
        help="Provider to use, e.g. groq (default: the first configured one in the preference "
        "order). All its keys are used in turn.",
    )(command)
    command = click.option(
        "--fake-llm",
        "fake_script",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
        default=None,
        help="Drive the agents with a scripted fake provider (JSON script, see desman.llm.fake). "
        "Scripted latency and timeouts take real time.",
    )(command)
    command = click.option(
        "--lease-seconds",
        type=click.IntRange(min=1),
        default=DEFAULT_LEASE_SECONDS,
        show_default=True,
        help="How long a claimed subtask stays ours without a heartbeat; after a crash, "
        "`resume` waits at most this long.",
    )(command)
    return command


@cli.command()
@click.argument("goal", cls=FreeText, required=False)
@click.option(
    "--spec",
    "spec_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="A task graph as JSON (TaskSpec: goal, priority, subtasks with depends_on).",
)
@click.option(
    "--file",
    "file",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Attach a text file to GOAL. Repeat for more files.",
)
@click.option(
    "--priority",
    type=click.Choice([p.name.lower() for p in Priority]),
    default=None,
    help="Overrides the priority (default: normal, or the spec's).",
)
@click.option(
    "--plan",
    "plan_mode",
    type=click.Choice(["llm", "template"]),
    default=None,
    help="How GOAL becomes subtasks: llm asks the model for a plan (the default; if it fails, "
    "the template is used), template makes the goal itself the only subtask (the default "
    "with --fake-llm).",
)
@click.option(
    "--runs-code",
    is_flag=True,
    help="The work must run code: it is done only once run_command really ran it, whatever "
    "the plan (without the shell_execution permission it waits for you).",
)
@click.option(
    "--master",
    is_flag=True,
    help="Give GOAL whole to one strong model (a master module) instead of splitting it into "
    "subtasks: only a model qualified for it, with many more tool rounds. If it keeps failing, "
    "the work is split for the other models.",
)
@click.option(
    "--self",
    "self_change",
    is_flag=True,
    help="GOAL is a change to DESMAN's own code: the work gets a copy of this DESMAN, runs its "
    "checks there and hands in a diff. Nothing is applied to your DESMAN by itself.",
)
@run_options
@db_option
@json_option
def run(
    goal: str | None,
    spec_path: Path | None,
    file: tuple[Path, ...],
    priority: str | None,
    plan_mode: str | None,
    runs_code: bool,
    master: bool,
    self_change: bool,
    fake_script: Path | None,
    provider_name: str | None,
    model: str | None,
    wait: bool,
    lease_seconds: int,
    db_path: Path | None,
    as_json: bool,
    no_cache: bool,
) -> None:
    """Create a task for GOAL (or from --spec) and work on it.

    The model splits GOAL into subtasks; if it cannot, the goal itself is the only subtask
    (see --plan). Exit codes: 0 done, 3 waiting for the operator, 4 paused (provider limit or sandbox outage),
    5 failed or cancelled, 6 still in progress elsewhere.
    """
    if (goal is None) == (spec_path is None):
        raise click.UsageError(t("give either GOAL or --spec, not both"))
    if spec_path is not None and plan_mode is not None:
        raise click.UsageError(t("--plan is for GOAL: a --spec is already a plan"))
    if spec_path is not None and file:
        raise click.UsageError(t("--file requires GOAL and cannot be used with --spec"))
    if master and (spec_path is not None or plan_mode is not None):
        raise click.UsageError(t("--master is for GOAL, without --spec or --plan"))
    if goal is not None and not goal.strip():
        raise click.UsageError(t("GOAL is empty"))
    if self_change and (spec_path is not None or plan_mode is not None or runs_code):
        raise click.UsageError(t("--self is for GOAL, without --spec, --plan or --runs-code"))
    repo: Path | None = None
    base: str | None = None
    if self_change:
        try:
            repo = selfcode.checkout()
            base = selfcode.head(repo)
        except selfcode.SelfCodeError as e:
            raise click.ClickException(
                t("DESMAN's own code cannot be changed from here: {error}", error=e)
            ) from e
    try:
        given = task_files.given_paths(file)
    except task_files.GivenFileError as e:
        raise click.ClickException(task_files.attachment_error(e)) from e
    spec = _load_spec(spec_path, db_path) if spec_path is not None else None
    level = None if priority is None else int(Priority[priority.upper()])
    source = _provider(fake_script, provider_name, model, as_json)  # fail fast
    sandbox = Sandbox()
    access = _executor_access(as_json, sandbox)
    path = db_path or db.default_db_path()
    store = Store(open_user_db(path))
    try:
        runs.guard(store)  # before any model is asked
        models = _attach(source, store, cache=not no_cache, as_json=as_json, master=master)
        if master and models.choice is not None:
            found = models.master_status()
            if found.models is None:
                raise click.ClickException(
                    found.problem or t("No model ready for a master module.")
                )
        planned: Planned | None = None
        fetched = documents.Prefetched([], [])
        docs: list[documents.Document] = []
        reader = None
        if self_change:
            assert goal is not None and base is not None
            spec = selfcode.spec(goal + task_files.goal_note(given), base, level, master=master)
        if spec is None:
            assert goal is not None
            reader = runs.document_web(goal, _config_or_default(), store, access)
            if reader is not None:
                fetched = documents.prefetch(goal, reader, allowed=True)
            inputs = given + fetched.given
            docs = documents.attached(inputs)
            by_model = plan_mode == "llm" or (plan_mode is None and fake_script is None)
            planned = _plan(
                models.for_(calls.Role.PLANNER),
                goal + documents.files_note(inputs, docs),
                level,
                by_model=by_model,
                as_json=as_json,
                tree=runs.task_tree(store.conn, _config_or_default().personalize),
                clock=store.clock,
                master=master,
            )
            spec = planned.spec
        elif level is not None:
            spec = spec.model_copy(update={"priority": level})
        if runs_code:  # held to it whatever the plan, the template's too
            spec = must_run(spec)
        if planned is not None:
            spec = documents.in_parts(spec, docs)
        plan_details = planned.details() if planned else None
        details = (
            {**plan_details, **documents.audit_details(docs, fetched)}
            if plan_details is not None
            else None
        )
        placed: list[str] = []

        def copy(conn: sqlite3.Connection, new_task: str) -> None:
            placed.extend(
                task_files.place(
                    workspace_root_for(conn), new_task, given, prefetched=fetched.given
                )
            )
            if repo is not None and base is not None:
                selfcode.export(repo, Workspace(workspace_root_for(conn), new_task), base)

        try:
            task_id = store.create_task(
                spec,
                details=details,
                also=copy if given or fetched.given or self_change else None,
                self_base=base,
            )
        except selfcode.SelfCodeError as e:
            raise click.ClickException(
                t("DESMAN's own code cannot be changed from here: {error}", error=e)
            ) from e
        except (OSError, PathEscapeError) as e:
            if not given and not fetched.given:
                raise
            raise click.ClickException(
                t(
                    "The attached files could not be saved. The task was not started: {error}",
                    error=e,
                )
            ) from e
        if not as_json:
            click.echo(
                tn(
                    len(spec.subtasks),
                    "Task {id} created ({n} subtask)",
                    "Task {id} created ({n} subtasks)",
                    id=task_id,
                )
            )
            if given:
                click.echo(t("Files attached: {files}", files=", ".join(placed[: len(given)])))
            if base is not None:
                ui.note(
                    t(
                        "The work has a copy of DESMAN at {commit} in its folder {folder}/. "
                        "Its change is checked there and never applied to your DESMAN by itself.",
                        commit=base[:12],
                        folder=selfcode.FOLDER,
                    )
                )
            for notice in runs.prefetch_notices(fetched):
                ui.note(notice)
            sys.stdout.flush()  # visible before any work starts, even through a pipe
        _drive(
            store,
            models,
            access,
            task_id,
            wait,
            lease_seconds,
            as_json,
            plan_details,
            sandbox=sandbox,
            files=placed,
            document_reader=reader,
        )
    finally:
        store.conn.close()


@cli.command()
@click.argument("task")
@run_options
@db_option
@json_option
def resume(
    task: str,
    fake_script: Path | None,
    provider_name: str | None,
    model: str | None,
    wait: bool,
    lease_seconds: int,
    db_path: Path | None,
    as_json: bool,
    no_cache: bool,
) -> None:
    """Continue TASK where it stopped: after a crash, a pause or the operator's decisions.

    Work a crashed run left behind is taken back at once if that run was on this machine,
    otherwise when its lease expires. Finished subtasks are never redone. Same exit codes as
    `run`.
    """
    source = _provider(fake_script, provider_name, model, as_json)
    sandbox = Sandbox()
    access = _executor_access(as_json, sandbox)
    store = open_existing(db_path)
    try:
        runs.guard(store)  # before any model is asked
        task_id = find_task(store, task)
        if store.origin(task_id) is Origin.NETWORK:
            # Its models are the ones lent, within their quotas: only a worker has them.
            raise click.ClickException(
                t("A job from desman-global runs only in `desman worker`, with the models lent.")
            )
        models = _attach(source, store, cache=not no_cache, as_json=as_json)
        store.resume_task(task_id)  # only once the models are there: a failed resume stays paused
        _drive(store, models, access, task_id, wait, lease_seconds, as_json, sandbox=sandbox)
    finally:
        store.conn.close()


@cli.command()
@click.option(
    "--until-idle",
    is_flag=True,
    help="Stop once no task has work left that a worker could do (by default the worker keeps "
    "waiting for new work, and for paused work to resume).",
)
@click.option(
    "--poll-seconds",
    type=click.FloatRange(min=0.1),
    default=DEFAULT_POLL_SECONDS,
    show_default=True,
    help="How often a worker with nothing to do looks for work again.",
)
@click.option(
    "--automaton",
    "automatic",
    is_flag=True,
    help="Keep going without you: a subtask that needs a human is retried up to 4 times, then failed; "
    "when no work is left, the next goal of --queue starts, and every --scout-hours a task that "
    "ports one new idea into DESMAN's own code (a diff for you, never applied by itself). "
    "Permissions, the network setting and protected files stay yours.",
)
@click.option(
    "--queue",
    "queue_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="With --automaton: a text file of goals, one per line, each started once.",
)
@click.option(
    "--scout-hours",
    type=click.FloatRange(min=0),
    default=24.0,
    show_default=True,
    help="With --automaton: hours between scouting tasks (0: none).",
)
@click.option(
    "--max-starts",
    type=click.IntRange(min=0),
    default=10,
    show_default=True,
    help="With --automaton: most tasks it may start in one run (0: none).",
)
@click.option(
    "--max-tokens",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="With --automaton: once this run used this many tokens, it starts and retries nothing "
    "more (0: no limit).",
)
@model_options
@db_option
@json_option
def worker(
    automatic: bool,
    queue_path: Path | None,
    scout_hours: float,
    max_starts: int,
    max_tokens: int,
    until_idle: bool,
    poll_seconds: float,
    fake_script: Path | None,
    provider_name: str | None,
    model: str | None,
    lease_seconds: int,
    db_path: Path | None,
    as_json: bool,
    no_cache: bool,
) -> None:
    """Work on the subtasks of every task until stopped (Ctrl+C).

    Several workers may run at once, in separate terminals, on one database: each takes the
    most urgent ready subtask of any task and reviews results waiting for a verdict, and never
    the same one as another worker. A worker that is stopped or killed leaves nothing behind:
    another worker, or `resume`, takes its subtask back.
    """
    if queue_path is not None and not (automatic and queue_path.is_file()):
        raise click.UsageError(t("--queue needs --automaton and an existing file."))
    source = _provider(fake_script, provider_name, model, as_json)
    sandbox = Sandbox()
    access = _executor_access(as_json, sandbox)
    store = open_existing(db_path)
    interrupted = False
    starts = 0
    last_error = ""
    first_call: int | None = None
    spent_out = False
    try:
        runs.guard(store)  # before any model is asked
        first_call = automaton.last_call(store)
        manager = load_config()
        config = manager.load()
        diag.configure(config.diagnostics, config)
        network_config = config
        models = _attach(
            source,
            store,
            cache=not no_cache,
            as_json=as_json,
            read_tuning=lambda: network_config.tuning,
            read_master=lambda: network_config.master,
        )
        network_access = runs.network_executor_access(access.policy, config, manager.load)
        crew = runs.network_crew(
            store,
            config,
            manager.load,
            given=models if source.fake is not None else None,
            access=network_access,
            cache=not no_cache,
        )
        coordinator = runs.coordinator(
            store,
            models,
            access,
            config,
            lease_seconds=lease_seconds,
            network=crew,
            sandbox=sandbox,
            load=manager.load,
            read_tuning=lambda: network_config.tuning,
        )
        coordinator.poll_seconds = poll_seconds
        watch = InboxWatch(store)
        network = node.Node(
            store.conn,
            manager.load,
            work=crew is not None,
            cluster_model=crew.planner if crew else None,
        )

        def network_poll(*, idle: bool = False) -> node.Event | None:
            nonlocal network_config
            try:
                current = manager.load()
            except ConfigError:
                return _keep_in_touch(network, as_json, idle=idle)
            if current != network_config:
                coordinator.network = runs.network_crew(
                    store,
                    current,
                    manager.load,
                    given=models if source.fake is not None else None,
                    access=network_access,
                    cache=not no_cache,
                )
                network.work = coordinator.network is not None
                network.cluster_model = coordinator.network.planner if coordinator.network else None
                network_config = current
            return _keep_in_touch(network, as_json, idle=idle)

        if not as_json:
            ui.note(t("Worker {owner} started. Ctrl+C stops it.", owner=coordinator.owner))
            _tell_waiting(watch)  # what already waits, then what comes to
            sys.stdout.flush()
        progress = None if as_json else _worker_progress(coordinator, watch)

        def ticked(result: WorkResult) -> None:
            if progress is not None:
                progress(result)
            network_poll()

        def called() -> None:
            network_poll()

        def say(text: str) -> None:
            if not as_json:  # stdout is the JSON report's alone
                ui.note(text)

        def idle() -> bool:
            nonlocal starts, last_error, spent_out
            if progress is not None:
                progress(None)
            if automatic and max_tokens and not spent_out and first_call is not None:
                spent_out = automaton.tokens_since(store, first_call) >= max_tokens
                if spent_out:
                    say(t("Automaton: the token limit of this run is used up."))
            if automatic and not spent_out:
                try:
                    retried, failed, started = automaton.cycle(
                        store, automaton.queue(queue_path), scout_hours, starts < max_starts
                    )
                except (OSError, UnicodeDecodeError, sqlite3.Error) as exc:
                    # one bad cycle must not stop an unattended worker; say it once, not per poll
                    if str(exc) != last_error:
                        last_error = str(exc)
                        say(last_error)
                else:
                    last_error = ""
                    if retried or failed:
                        say(
                            t(
                                "Automaton: {retried} sent back to try again, {failed} failed.",
                                retried=retried,
                                failed=failed,
                            )
                        )
                    if started:
                        say(t("Automaton: started task {task}.", task=store.short_id(started)))
                    starts += started is not None
                    if retried or started:
                        return True
            event = network_poll(idle=True)
            return event is not None and event.change is node.Change.WORK_TAKEN

        diagnostic_config = config

        def before_step() -> None:
            nonlocal diagnostic_config
            with suppress(ConfigError):
                current = manager.load()
                if current != diagnostic_config:
                    diag.configure(current.diagnostics, current)
                    diagnostic_config = current
            # Refresh role choices before claiming resumed work, including the first call
            # after an operator's Pause → Change → Resume between polling intervals.
            network_poll()

        try:
            network_poll()
            # Between a step's model calls too: a job's lease at the registry is extended (and
            # its heartbeat sent) while one execution asks a slow model several times.
            with calls.watching(called):
                coordinator.work(
                    until_idle=until_idle, before_tick=before_step, on_tick=ticked, on_idle=idle
                )
        except KeyboardInterrupt:
            interrupted = True
        except ScriptExhausted as e:
            raise click.ClickException(t("fake LLM script ran out: {error}", error=e)) from e
        finally:
            network.close()
    finally:
        store.conn.close()
    if as_json:
        out = {
            "owner": coordinator.owner,
            "executed": coordinator.executed,
            "reviewed": coordinator.reviewed,
            "preempted": coordinator.preempted,
            "interrupted": interrupted,
        }
        click.echo(json.dumps(out, ensure_ascii=False, indent=2))
        return
    ui.note(
        t(
            "Worker stopped. Executions: {executed}, reviews: {reviewed}.",
            executed=coordinator.executed,
            reviewed=coordinator.reviewed,
        )
    )


def _worker_progress(coordinator: Coordinator, watch: InboxWatch) -> Callable[[object], None]:
    """A line whenever the worker's counts change (not on housekeeping alone), and whatever
    came to wait for the operator since the last look (any worker's, any task's)."""
    last = (0, 0)
    pause_seq = coordinator.store.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM audit_log"
    ).fetchone()[0]

    def show(_: object) -> None:
        nonlocal last, pause_seq
        pauses = coordinator.store.conn.execute(
            "SELECT seq, task_id FROM audit_log WHERE action = 'task_paused' AND seq > ? ORDER BY seq",
            (pause_seq,),
        ).fetchall()
        for paused in pauses:
            pause_seq = paused["seq"]
            ui.note(
                t(
                    "Task {ref} paused. `desman resume {ref}` continues it.",
                    ref=coordinator.store.short_id(paused["task_id"]),
                )
            )
        now = (coordinator.executed, coordinator.reviewed)
        if now != last:
            last = now
            ui.note(
                t("Executions: {executed}, reviews: {reviewed}.", executed=now[0], reviewed=now[1])
            )
        _tell_waiting(watch)
        sys.stdout.flush()

    return show


def _keep_in_touch(network: node.Node, as_json: bool, *, idle: bool = False) -> node.Event | None:
    """desman-global between the worker's steps (G.5) and model calls: a contact when it is
    due, the jobs held tended, one asked for while the worker is `idle` (G.6b), and what
    changed told to the person (and returned). The network never stops the worker's own work."""
    event = network.poll(idle=idle)
    if event is None or as_json:
        return event
    if event.change is node.Change.RELEASE:
        ui.note(
            t(
                "Release {number} is available. Inspect it with `desman global update --show {number}`.",
                number=event.detail,
            )
        )
    elif event.change is node.Change.CONNECTED:
        ui.ok(t("In touch with the desman-global registry {url}.", url=event.registry))
    elif event.change is node.Change.UNREACHABLE:
        ui.warn(
            t(
                "The desman-global registry cannot be reached ({error}); trying again in "
                "{seconds} s. Your own work goes on.",
                error=event.detail,
                seconds=round(event.retry_in or 0),
            )
        )
    elif event.change is node.Change.REFUSED:
        ui.warn(
            t(
                "The desman-global registry refused this node ({error}); trying again in "
                "{seconds} s. A clock that is off is the usual cause.",
                error=event.detail,
                seconds=round(event.retry_in or 0),
            )
        )
    elif event.change is node.Change.REVOKED:
        ui.warn(
            t(
                "This node's key is revoked: it no longer talks to desman-global. "
                "Your own work goes on."
            )
        )
    elif event.change is node.Change.NO_KEY:
        ui.warn(t("The node's key cannot be used: {error}", error=event.detail))
    elif event.change is node.Change.WORK_TAKEN:
        ui.note(
            t(
                "Took a job from desman-global ({stage}). Your own work still goes first.",
                stage=event.detail,
            )
        )
    elif event.change is node.Change.CHECK_HANDED_IN:
        ui.note(t("Handed a proposal check in to desman-global ({outcome}).", outcome=event.detail))
    elif event.change is node.Change.WORK_HANDED_IN:
        ui.note(t("Handed a job in to desman-global ({outcome}).", outcome=event.detail))
    elif event.change is node.Change.WORK_DROPPED:
        ui.warn(t("A job from desman-global was dropped: {reason}", reason=event.detail))
    sys.stdout.flush()
    return event


def _tell_waiting(watch: InboxWatch) -> None:
    actions.print_waiting(
        watch.new(), t("Decide with: desman retry|accept|fail <ref> [--note TEXT]")
    )
    sys.stdout.flush()


@cli.command()
@click.argument("task")
@db_option
@json_option
def status(task: str, db_path: Path | None, as_json: bool) -> None:
    """Show TASK and its subtasks. Same exit codes as `run`."""
    store = open_existing(db_path)
    try:
        report = task_report(store, find_task(store, task))
        if as_json:
            extra = actions.report_output(store, report)
        else:
            print_report(report, store)
    finally:
        store.conn.close()
    if as_json:
        click.echo(
            json.dumps({**report.model_dump(mode="json"), **extra}, ensure_ascii=False, indent=2)
        )
    raise SystemExit(_exit_code(report.status, paused=_has_paused(report)))


@cli.command("list")
@click.option("--all", "all_tasks", is_flag=True, help="Include hidden tasks.")
@click.option("--subtasks", is_flag=True, help="Include each task’s subtasks.")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice([s.value for s in TaskStatus]),
    default=None,
    help="Only tasks with this status.",
)
@click.option("--limit", type=click.IntRange(min=1), default=20, show_default=True)
@db_option
@json_option
def list_tasks(
    status_filter: str | None,
    limit: int,
    db_path: Path | None,
    as_json: bool,
    subtasks: bool,
    all_tasks: bool,
) -> None:
    """List tasks, newest first."""
    store = open_existing(db_path)
    try:
        wanted = TaskStatus(status_filter) if status_filter else None
        summaries = actions.list_tasks(
            store, status=wanted, limit=limit, subtasks=subtasks, all=all_tasks
        )
    finally:
        store.conn.close()
    if as_json:
        rows = [
            s.model_dump(mode="json", exclude=set() if subtasks else {"subtasks"})
            for s in summaries
        ]
        click.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    actions.print_summaries(summaries, subtasks=subtasks)


def _plan(
    llm: LLM,
    goal: str,
    priority: int | None,
    *,
    by_model: bool,
    as_json: bool,
    tree: tuple[knowledge.Node, ...] | None = None,
    clock: Callable[[], datetime] | None = None,
    master: bool = False,
) -> Planned:
    level = Priority.NORMAL if priority is None else priority
    tuning = _tuning()
    if master:  # the person gave the goal whole to one model: no plan by a model
        return Planned(runs.tuned_spec(master_plan(goal, level), tuning), "master")
    if not by_model:
        return Planned(runs.tuned_spec(template_plan(goal, level), tuning), "template")
    if not as_json:
        ui.note(t("Planning…"))
        sys.stdout.flush()
    try:
        with (
            provider_wait.waiting(
                clock=clock or (lambda: datetime.now(UTC)),
                announce=lambda seconds: ui.provider_wait(seconds, as_json),
            ) as waiting,
            calls.for_(calls.Purpose(calls.Role.PLANNER)),
        ):  # before the task exists
            planned = plan(
                llm,
                goal,
                level,
                limit=runs.tuned(tuning, "max_subtasks"),
                tree=knowledge.task_tree() if tree is None else tree,
                clock=clock,
            )
    except ScriptExhausted as e:
        raise click.ClickException(t("fake LLM script ran out: {error}", error=e)) from e
    if planned.error is not None:
        ui.provider_limit(waiting.limited_until, as_json=as_json)
    if planned.error is not None and not as_json:
        ui.warn(
            t(
                "The model did not make a plan, so the goal is the only subtask: {error}",
                error=planned.error,
            )
        )
    return Planned(runs.tuned_spec(planned.spec, tuning), planned.source, planned.error)


def _tuning() -> Tuning:
    """The person's tuning; DESMAN's defaults when there is no config (e.g. with --fake-llm)."""
    return _config_or_default().tuning


def _config_or_default() -> Config:
    """The config; an empty one when it cannot be read (a run with --fake-llm needs none)."""
    try:
        return open_config().load()
    except ConfigError:
        return Config()


def _load_spec(spec_path: Path, db_path: Path | None = None) -> TaskSpec:
    try:
        spec = TaskSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
    except (ValidationError, UnicodeDecodeError) as e:
        raise click.ClickException(
            t("{path}: not a valid task spec:\n{error}", path=spec_path, error=e)
        ) from e
    # Knowledge paths as the tree spells them, like a plan's (`planner.Plan.known`).
    tree = knowledge.task_tree()
    if any(sub.knowledge for sub in spec.subtasks):  # the person's nodes too, when they may
        conn = open_user_db(db_path or db.default_db_path())
        try:
            tree = runs.task_tree(conn, _config_or_default().personalize)
        finally:
            conn.close()
    subtasks = []
    for sub in spec.subtasks:
        paths = [(given, knowledge.resolve(tree, given)) for given in sub.knowledge]
        unknown = [given for given, path in paths if path is None or not given.strip("/ ")]
        if unknown:
            raise click.ClickException(
                t(
                    "{path}: no such node of the knowledge tree: {nodes}",
                    path=spec_path,
                    nodes=", ".join(unknown),
                )
            )
        resolved = [path for _, path in paths if path is not None]
        subtasks.append(sub.model_copy(update={"knowledge": list(dict.fromkeys(resolved))}))
    return spec.model_copy(update={"subtasks": subtasks})


@dataclass(frozen=True)
class _Source:
    """Where a run's models come from: a fake script, or the config (narrowed by --provider
    and --model)."""

    fake: LLM | None = None
    provider: str | None = None
    model: str | None = None


@proposals_group.command("analyze")
@click.option(
    "--since",
    default="all",
    show_default=True,
    help="Read the failures of this window: e.g. 24h, 7d, or 'all'.",
)
@run_options
@db_option
@json_option
def analyze(
    since: str,
    fake_script: Path | None,
    provider_name: str | None,
    model: str | None,
    wait: bool,
    lease_seconds: int,
    db_path: Path | None,
    as_json: bool,
    no_cache: bool,
) -> None:
    """Have the Improvement Analyst study the failures and propose a change to DESMAN's
    prompts or workflow, as a diff. Nothing is applied.

    The analysis is a task like any other (no tools): if it stops, `desman resume` continues
    it, and `desman proposals` shows the proposal once it has ended. Same exit codes as `run`.
    """
    start = proposals_cli.since_of(since)
    source = _provider(fake_script, provider_name, model, as_json)  # fail fast
    sandbox = Sandbox()
    access = _executor_access(as_json, sandbox)
    path = db_path or db.default_db_path()
    store = Store(open_user_db(path))
    try:
        runs.guard(store)  # before any model is asked
        analysis = proposals_cli.prepare(store, start, _config_or_default())
        if analysis is None:
            if as_json:
                click.echo(json.dumps({"proposal": None}, indent=2))
            else:
                proposals_cli.print_nothing_to_analyse()
            return
        models = _attach(source, store, cache=not no_cache, as_json=as_json)
        if not as_json:
            proposals_cli.print_start(store, analysis)
            sys.stdout.flush()
        proposal_id = analysis.proposal.id

        def then(as_json: bool) -> tuple[str, Any]:
            found = proposals_cli.finish(store, proposal_id)
            if not as_json:
                proposals_cli.print_proposal(store, found)
            return "proposal", proposals_cli.proposal_json(store, found)

        _drive(
            store,
            models,
            access,
            analysis.proposal.task_id,
            wait,
            lease_seconds,
            as_json,
            then=then,
            sandbox=sandbox,
        )
    finally:
        store.conn.close()


def _provider(
    fake_script: Path | None, provider_name: str | None, model: str | None, as_json: bool
) -> _Source:
    """Checks that the run can have models before anything else happens (fail fast)."""
    if fake_script is not None:
        if provider_name is not None or model is not None:
            raise click.UsageError(t("--fake-llm replaces the provider: drop --provider/--model"))
        try:
            return _Source(FakeLLM.from_file(fake_script, sleep=time.sleep))  # latency is real
        except (ValidationError, ValueError) as e:
            raise click.ClickException(
                t("{path}: not a valid fake LLM script:\n{error}", path=fake_script, error=e)
            ) from e
    try:
        router.lineup(load_config().load(), calls.Role.EXECUTOR, provider_name, model)
    except router.NoProvider as e:
        raise click.ClickException(str(e)) from e
    return _Source(provider=provider_name, model=model)


def _attach(
    source: _Source,
    store: Store,
    *,
    cache: bool,
    as_json: bool,
    read_tuning: Callable[[], Tuning] | None = None,
    read_master: Callable[[], MasterChoices] | None = None,
    master: bool = False,
) -> runs.Models:
    """The run's models (`runs.models`: a lineup per role), said to the operator. The fake is
    not wrapped: its scripts test the retry policy and count every call. `master`: the run's
    work is one master subtask, so its models are said instead of the executor's."""
    if source.fake is not None:
        return runs.Models(source.fake, None)
    config = load_config().load()
    try:
        models = runs.models(
            config,
            store.conn,
            provider=source.provider,
            model=source.model,
            cache=cache,
            read_tuning=read_tuning,
            read_master=read_master,
        )
    except router.NoProvider as e:
        raise click.ClickException(str(e)) from e
    choice = models.choice
    if as_json or choice is None:
        return models
    found = models.master_status() if master else None
    if found is not None and found.choice is not None:
        choice = found.choice
        actions.show_master(choice.provider.name, choice.model)
    elif choice.provider.key_env is None:
        url = choice.provider.endpoint(config)
        ui.note(
            t(
                "Using {provider} · {model} (on this machine)",
                provider=choice.provider.name,
                model=choice.model,
            )
            if providers.on_this_machine(url)
            else t(
                "Using {provider} · {model} (server at {url})",
                provider=choice.provider.name,
                model=choice.model,
                url=url,
            )
        )
    else:
        ui.note(
            tn(
                len(config.keys(choice.provider.key_env)),
                "Using {provider} · {model} ({n} key)",
                "Using {provider} · {model} ({n} keys)",
                provider=choice.provider.name,
                model=choice.model,
            )
        )
    reviewer = models.first(calls.Role.REVIEWER)
    if reviewer is not None and reviewer.label != choice.label:
        ui.note(
            t(
                "Plans and reviews by {provider} · {model}",
                provider=reviewer.provider.name,
                model=reviewer.model,
            )
        )
    code = None if found else _first_for(models, Kind.CODE)
    if code is not None and code.label != choice.label:
        ui.note(t("Code by {provider} · {model}", provider=code.provider.name, model=code.model))
    analysis = None if found else _first_for(models, Kind.ANALYSIS)
    if analysis is not None and analysis.label != choice.label:
        ui.note(
            t(
                "Analysis by {provider} · {model}",
                provider=analysis.provider.name,
                model=analysis.model,
            )
        )
    if choice.provider.paid:
        ui.warn(t("{name} is a paid provider: every call is billed.", name=choice.provider.name))
        ui.warn(providers.untested_note())
    other = found.other_choice if found is not None else models.other_choice
    if other is not None:
        ui.note(
            t(
                "Retries may also use {provider} · {model}",
                provider=other.provider.name,
                model=other.model,
            )
        )
    return models


def _first_for(models: runs.Models, kind: Kind) -> router.Choice | None:
    """The model the executor asks first for a subtask of `kind` (None for a fake)."""
    choices: list[router.Choice] = getattr(models.executor(kind)[0], "choices", [])
    return choices[0] if choices else None


def _executor_access(as_json: bool, sandbox: Sandbox) -> Access:
    manager = load_config()
    return runs.executor_access(
        manager.load(),
        stderr=as_json,
        sandbox=sandbox,
        load=manager.load,
    )


def _drive(
    store: Store,
    models: runs.Models,
    access: Access,
    task_id: str,
    wait: bool,
    lease_seconds: int,
    as_json: bool,
    plan_details: dict[str, Any] | None = None,
    then: Callable[[bool], tuple[str, Any]] | None = None,
    *,
    sandbox: Sandbox,
    files: list[str] | None = None,
    document_reader: Web | None = None,
) -> None:
    """Run the task and report it. `then(as_json)` comes after the run: what it returns joins
    the JSON output as (key, data); without --json it prints, after the task's report."""
    coordinator = runs.coordinator(
        store,
        models,
        access,
        load_config().load(),
        lease_seconds=lease_seconds,
        sandbox=sandbox,
        document_reader=document_reader,
    )
    try:
        result = coordinator.run(
            task_id,
            wait_for_pauses=wait,
            short_pause_seconds=provider_wait.PROVIDER_WAIT,
            on_pause=lambda seconds: ui.provider_wait(seconds, as_json),
            on_sandbox_pause=lambda seconds, reason: ui.sandbox_wait(seconds, reason, as_json),
        )
    except ScriptExhausted as e:
        raise click.ClickException(t("fake LLM script ran out: {error}", error=e)) from e
    report = task_report(store, task_id)
    short = store.short_id(task_id)
    if as_json:
        out: dict[str, Any] = {"run": _run_summary(result)}
        if plan_details is not None:
            out["plan"] = plan_details
        out["task"] = report.model_dump(mode="json")
        if files:
            out["files"] = files
        if then is not None:
            key, data = then(True)
            out[key] = data
        click.echo(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print_report(report, store)
        if then is not None:
            then(False)
        if report.paused_at:
            ui.note(t("Task {ref} paused. `desman resume {ref}` continues it.", ref=short))
        if result.paused_until and result.sandbox_pause_reason is not None:
            ui.note(
                t(
                    "Waiting for the sandbox until {until}. {reason} (desman resume {ref})",
                    until=ui.when(result.paused_until),
                    reason=result.sandbox_pause_reason,
                    ref=short,
                )
            )
        elif result.paused_until:
            ui.note(
                t(
                    "`desman resume --wait {ref}` or `desman worker` waits automatically for longer limits.",
                    ref=short,
                )
            )
            click.echo(
                t(
                    "Paused by a provider limit until {until}. Continue with: desman resume {ref}",
                    until=ui.when(result.paused_until),
                    ref=short,
                )
            )
    raise SystemExit(
        _exit_code(
            report.status, paused=report.paused_at is not None or result.paused_until is not None
        )
    )


def _run_summary(result: RunResult) -> dict[str, Any]:
    return {
        "status": result.status.value,
        "ticks": result.ticks,
        "paused_until": result.paused_until,
        **(
            {"sandbox_pause_reason": result.sandbox_pause_reason}
            if result.sandbox_pause_reason is not None
            else {}
        ),
    }


def _exit_code(status: TaskStatus, *, paused: bool) -> int:
    if status is TaskStatus.DONE:
        return EXIT_DONE
    if status is TaskStatus.NEEDS_HUMAN:
        return EXIT_NEEDS_HUMAN
    if status is TaskStatus.ACTIVE:
        return EXIT_PAUSED if paused else EXIT_ACTIVE
    return EXIT_STOPPED


def _has_paused(report: TaskReport) -> bool:
    """Only paused work is left: nothing can move before a pause ends."""
    moving = {"ready", "running", "review"}
    statuses = {s.status.value for s in report.subtasks}
    return report.paused_at is not None or "paused" in statuses and not statuses & moving


# ── Operator decisions (a minimal subset of ROADMAP 5.1) ─────────────────────


@cli.command("stats")
@click.option(
    "--since",
    default="all",
    show_default=True,
    help="Window: e.g. 30m, 24h, 7d, or 'all'.",
)
@db_option
@json_option
def stats_command(since: str, db_path: Path | None, as_json: bool) -> None:
    """How well tasks go: success, retries, reviews, failures, model calls and tokens by role
    and by provider and model. A window counts what happened in it (tasks created since)."""
    window = parse_window(since)
    store = open_existing(db_path)
    try:
        result = collect(store.conn, None if window is None else datetime.now(UTC) - window)
        code = bench_code.shares(store.conn)
        checks = bench_self.latest(store.conn)
    finally:
        store.conn.close()
    if as_json:
        click.echo(
            json.dumps(actions.stats_json(result, code, checks), ensure_ascii=False, indent=2)
        )
        return
    actions.print_stats(result, since, code, checks)


@cli.command("inbox")
@click.option(
    "--list", "list_only", is_flag=True, help="List waiting subtasks without choosing a decision."
)
@db_option
@json_option
def inbox_command(db_path: Path | None, as_json: bool, list_only: bool) -> None:
    """List subtasks waiting for the operator (needs_human, failed), with the reason."""
    store = open_existing(db_path)
    try:
        if (
            not as_json
            and not list_only
            and ui.interactive()
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        ):
            actions.choose_inbox(store)
            return
        items = inbox(store)
    finally:
        store.conn.close()
    if as_json:
        click.echo(
            json.dumps([i.model_dump(mode="json") for i in items], ensure_ascii=False, indent=2)
        )
        return
    actions.print_inbox(items)


def if_version_option(command: F) -> F:
    return click.option(
        "--if-version",
        type=int,
        default=None,
        help="Act only if the subtask has not changed since `inbox --json` showed this version.",
    )(command)


@cli.command()
@click.argument("subtask")
@click.option(
    "--note", default=None, help="Guidance for the next attempt (passed to the executor)."
)
@if_version_option
@db_option
@json_option
def retry(
    subtask: str, note: str | None, if_version: int | None, db_path: Path | None, as_json: bool
) -> None:
    """Send SUBTASK back to work with a fresh attempt budget.

    Works on a subtask waiting for you or one marked failed (its dependents are unblocked).
    Continue the task with `desman resume`.

    SUBTASK is "<task>/<number>" as `desman status` and `inbox` show it, or its id.
    """
    reason = (note or "").strip() or "retry requested by operator"
    _decide(subtask, SubtaskStatus.READY, reason, "operator_retry", if_version, db_path, as_json)


@cli.command()
@click.argument("subtask")
@click.option("--note", default=None, help="Why it is acceptable.")
@if_version_option
@db_option
@json_option
def accept(
    subtask: str, note: str | None, if_version: int | None, db_path: Path | None, as_json: bool
) -> None:
    """Mark SUBTASK done as it is (its latest result is kept only if it was under review).

    SUBTASK is "<task>/<number>" as `desman status` and `inbox` show it, or its id.
    """
    reason = (note or "").strip() or "accepted by operator"
    _decide(subtask, SubtaskStatus.DONE, reason, "operator_accept", if_version, db_path, as_json)


@cli.command()
@click.argument("subtask")
@click.option("--note", help="Why it failed (recorded in the audit log).")
@if_version_option
@db_option
@json_option
def fail(
    subtask: str, note: str | None, if_version: int | None, db_path: Path | None, as_json: bool
) -> None:
    """Give up on SUBTASK: it becomes failed and everything depending on it is blocked.

    `desman retry` brings it back later.

    SUBTASK is "<task>/<number>" as `desman status` and `inbox` show it, or its id.
    """
    reason = (note or "").strip() or "failed by operator"
    _decide(subtask, SubtaskStatus.FAILED, reason, "operator_fail", if_version, db_path, as_json)


@cli.command()
@click.argument("task")
@click.option("--note", default="cancelled by operator", show_default=True)
@db_option
@json_option
def cancel(task: str, note: str, db_path: Path | None, as_json: bool) -> None:
    """Cancel TASK: every subtask not finished yet stops. A running one notices at its next
    heartbeat."""
    store = open_existing(db_path)
    try:
        result = actions.cancel_task(store, find_task(store, task), note)
    finally:
        store.conn.close()
    if as_json:
        click.echo(json.dumps(result.as_json(), indent=2))
    else:
        actions.print_cancelled(result)


def _decide(
    ref: str,
    target: SubtaskStatus,
    note: str,
    action: str,
    if_version: int | None,
    db_path: Path | None,
    as_json: bool,
) -> None:
    store = open_existing(db_path)
    try:
        pending = actions.prepare_decision(store, ref, target, if_version)
        decision = actions.apply_decision(store, pending, note, action)
    finally:
        store.conn.close()
    if as_json:
        click.echo(json.dumps(decision.as_json(), indent=2))
    else:
        actions.print_decision(decision)


@cli.group("task")
def task_group() -> None:
    """Pin, hide or pause tasks."""


@task_group.command("pin")
@click.argument("task")
@db_option
def task_pin(task: str, db_path: Path | None) -> None:
    """Pin TASK and its modules."""
    _task_control("pin", task, db_path)


@task_group.command("unpin")
@click.argument("task")
@db_option
def task_unpin(task: str, db_path: Path | None) -> None:
    """Unpin TASK and its modules."""
    _task_control("unpin", task, db_path)


@task_group.command("pause")
@click.argument("task", required=False)
@click.option("--all", "all_tasks", is_flag=True, help="Pause unfinished unpinned tasks.")
@db_option
def task_pause(task: str | None, all_tasks: bool, db_path: Path | None) -> None:
    """Pause TASK, or all unfinished unpinned tasks."""
    if (task is None) != all_tasks:
        raise click.UsageError(t("Choose a task or the bulk option."))
    _task_control("pause", task, db_path)


@task_group.command("hide")
@click.argument("task", required=False)
@click.option("--finished", is_flag=True, help="Hide finished unpinned tasks.")
@db_option
def task_hide(task: str | None, finished: bool, db_path: Path | None) -> None:
    """Hide finished TASK, or all finished unpinned tasks."""
    if (task is None) != finished:
        raise click.UsageError(t("Choose a task or the bulk option."))
    _task_control("hide", task, db_path)


@task_group.command("extend")
@click.argument("task")
@click.argument("goal", cls=FreeText, required=True)
@db_option
def task_extend(task: str, goal: str, db_path: Path | None) -> None:
    """Continue TASK: plan and add new subtasks doing GOAL on its result so far."""
    _continue(task, goal, None, db_path)


@task_group.command("redo")
@click.argument("subtask")
@click.argument("note", cls=FreeText, required=True)
@db_option
def task_redo(subtask: str, note: str, db_path: Path | None) -> None:
    """Do a done SUBTASK again, as NOTE says: new subtasks give its task a new result."""
    _continue(None, note, subtask, db_path)


def _continue(task: str | None, ask: str, redo: str | None, db_path: Path | None) -> None:
    store = open_existing(db_path)
    try:
        pending = actions.prepare_continuation(store, task, ask, redo)
        runs.guard(store)  # before any model is asked
        config = load_config().load()
        try:
            models = runs.models(config, store.conn)
        except router.NoProvider as e:
            raise click.ClickException(str(e)) from e
        ref, count = continued(store, pending, models, config)
        ui.note(
            tn(
                count,
                "Task {ref} continues: {n} new subtask. `desman resume {ref}` works on it.",
                "Task {ref} continues: {n} new subtasks. `desman resume {ref}` works on them.",
                ref=ref,
            )
        )
    finally:
        store.conn.close()


def continued(
    store: Store,
    pending: actions.Continuation,
    models: runs.Models,
    config: Config,
    by: str = "person",
    *,
    personal: bool | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] | None = None,
    announce: Callable[[float], None] = ui.provider_wait,
) -> tuple[str, int]:
    """Plan and add a continuation (ADR 0010); the task's ref and how many subtasks it got.
    Shared by the CLI and the chat."""
    with (
        provider_wait.waiting(
            sleep=sleep, clock=clock or store.clock, announce=announce
        ) as waiting,
        calls.for_(calls.Purpose(calls.Role.PLANNER, task_id=pending.task_id)),
    ):
        master = models.master_status()
        ids, error = actions.continue_task(
            store,
            models.for_(calls.Role.PLANNER),
            pending,
            limit=runs.tuned(config.tuning, "max_subtasks"),
            by=by,
            master_ready=master.models is not None or models.choice is None,
            no_master=master.problem,
            # The person's nodes only with personalisation on, never for a temporary chat.
            tree=runs.task_tree(store.conn, config.personalize if personal is None else personal),
        )
    if error is not None:
        ui.provider_limit(waiting.limited_until)
        ui.warn(
            t(
                "The model did not make a plan, so the goal is the only subtask: {error}",
                error=error,
            )
        )
    return store.short_id(pending.task_id), len(ids)


def _task_control(operation: str, task: str | None, db_path: Path | None) -> None:
    store = open_existing(db_path)
    try:
        result = actions.task_change(store, operation, task)
        ui.note(
            t(
                "Task settings updated: {count}.",
                count=result.get("count", int(result.get("changed", False))),
            )
        )
    finally:
        store.conn.close()
