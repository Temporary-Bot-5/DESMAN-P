"""The local diagnostic journal is bounded, private and shared by processes."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Never

import pytest

from desman.config import Config
from desman.core import db, diag
from desman.core.store import Store
from desman.net import sign
from helpers import make_config


@pytest.fixture(autouse=True)
def reset_journal() -> None:
    diag.configure(False, None)


def test_context_redaction_and_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config()
    config.add_key("GROQ_API_KEY", "short-secret")
    monkeypatch.setenv("HF_TOKEN", "a-short-hf-token")
    folder = db.default_db_path().parent
    node_path = folder / "node.key"
    operator_path = folder / "operator.key"
    sign.node_key(node_path)
    sign.node_key(operator_path)
    node_secret = node_path.read_text(encoding="utf-8").splitlines()[1]
    operator_secret = operator_path.read_text(encoding="utf-8").splitlines()[1]
    diag.configure(True, config)
    now = datetime.now(UTC)
    with diag.context(session="s"):
        with diag.context(task="t"):
            diag.event(
                "test",
                message=f"{Path.home()}/project short-secret",
                nested=[{"short-secret": f"{node_secret} {operator_secret} a-short-hf-token"}],
            )
            try:
                raise ValueError("short-secret")
            except ValueError as exc:
                diag.exception("test", exc)
        diag.event("session")
    with diag.context(session="other"):
        diag.event("other")
    diag.event("unscoped_chat")
    diag.exception("chat", ValueError("unscoped"))
    diag.event("start")
    diag.event("config_changed")
    diag.exception("cli", ValueError("cli"))
    diag.exception("page_request", ValueError("page"))
    diag.event("exception", where="cli", type="UsageError", command="cli")
    diag.event("exception", where="page_request", type="UsageError")
    diag.event("warning_shown", message="other chat")
    diag.event("error_shown", message="other chat")
    diag.event("cap_reached")
    path = next((folder / "logs").glob("*.jsonl"))
    text = path.read_text(encoding="utf-8")
    assert all(
        secret not in text
        for secret in ("short-secret", node_secret, operator_secret, "a-short-hf-token")
    )
    assert "~/project" in text
    with path.open("a", encoding="utf-8") as file:
        file.write("malformed\n")
    found = diag.read(now, {"s"}, {"t"})
    process_events = ["start", "config_changed", "exception", "exception", "cap_reached"]
    assert [row["event"] for row in found] == [
        "test",
        "exception",
        "session",
        *process_events,
    ]
    assert [row["where"] for row in found[-3:-1]] == ["cli", "page_request"]
    assert found[0]["session"] == "s" and found[0]["task"] == "t"
    assert found[1]["type"] == "ValueError" and "Traceback" in found[1]["traceback"]
    assert [row["event"] for row in diag.read(now, set(), {"t"})] == [
        "test",
        "exception",
        *process_events,
    ]
    assert diag.read(now, set(), set()) == []
    assert not diag.read(now + timedelta(seconds=1), {"s"}, {"t"})
    diag.configure(False, config)
    diag.event("disabled")
    assert "disabled" not in path.read_text(encoding="utf-8")
    diag.clear()
    assert not path.exists()


def test_cap_retention_and_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = db.default_db_path().parent / "logs"
    folder.mkdir(parents=True)
    today = datetime.now(UTC).date()
    days = [folder / f"diagnostics-{today - timedelta(days=age)}.jsonl" for age in range(9)]
    for day in days:
        day.touch()
    diag.configure(True, None)
    assert set(folder.glob("*.jsonl")) == set(days[:7])
    monkeypatch.setattr(diag, "DAILY_CAP", 700)
    for _ in range(10):
        diag.event("test", message="a" * 150)
    path = days[0]
    assert path.stat().st_size <= 700
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["event"] == "cap_reached"
    assert sum(row["event"] == "cap_reached" for row in rows) == 1
    diag.clear()
    folder.rmdir()
    folder.touch()  # a file in place of the directory fails even when pytest runs as root
    diag.configure(True, None)
    diag.event("unwritable")
    diag.clear()
    assert diag.read(datetime.now(UTC) - timedelta(days=1), set(), set()) == []


def test_two_processes_append_complete_lines() -> None:
    script = """
from desman.core import diag
diag.configure(True, None)
for i in range(30):
    diag.event("subprocess", number=i, text="x" * 3000)
"""
    workers = [subprocess.Popen([sys.executable, "-c", script]) for _ in range(2)]
    try:
        assert all(worker.wait(timeout=20) == 0 for worker in workers)
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    path = next((db.default_db_path().parent / "logs").glob("*.jsonl"))
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 60 and len({row["pid"] for row in rows}) == 2
    assert all(row["text"] == "x" * 3000 for row in rows)


def test_diagnostics_cli_switch_and_clear() -> None:
    from click.testing import CliRunner

    from desman.cli import cli

    runner = CliRunner()
    folder = db.default_db_path().parent / "logs"
    for action, on in (("status", True), ("off", False), ("on", True), ("clear", True)):
        result = runner.invoke(cli, ["diagnostics", action, "--json"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert json.loads(result.output) == {"on": on}
    assert not list(folder.glob("*.jsonl"))
    conn = db.open_db()
    try:
        rows = conn.execute(
            "SELECT json_extract(details_json, '$.action') FROM operator_log "
            "WHERE action = 'operator_diagnostics' ORDER BY seq"
        )
        assert [row[0] for row in rows] == ["off", "on", "clear"]
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        ("/home/al", "/home/alice /home/al/project /home/al", "/home/alice ~/project ~"),
        ("/", "/usr/local", "/usr/local"),
        ("", "/usr/local", "/usr/local"),
    ],
)
def test_home_redaction_boundary(
    monkeypatch: pytest.MonkeyPatch, home: str, text: str, expected: str
) -> None:
    monkeypatch.setattr(Path, "home", lambda: home)
    assert diag.redact(text, None, ()) == expected


def test_cli_start_avoids_subprocesses_and_skips_disabled_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform
    from unittest.mock import Mock

    from click.testing import CliRunner

    from desman.cli import cli
    from desman.config import open_config

    config = Config()
    open_config().save(config)
    spawn = Mock(side_effect=AssertionError("unexpected subprocess"))
    monkeypatch.setattr(subprocess, "Popen", spawn)
    runner = CliRunner()
    result = runner.invoke(cli, ["diagnostics", "status"])
    assert result.exit_code == 0, result.output
    [start] = [
        row
        for path in (db.data_dir() / "logs").glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line))["event"] == "start"
    ]
    assert "commit" not in start
    spawn.assert_not_called()

    config.diagnostics = False
    open_config().save(config)
    version = Mock(side_effect=AssertionError("unexpected platform lookup"))
    monkeypatch.setattr(platform, "python_version", version)
    result = runner.invoke(cli, ["diagnostics", "status"])
    assert result.exit_code == 0, result.output
    assert not diag.enabled()
    version.assert_not_called()


def test_broken_config_keeps_diagnostics_disabled() -> None:
    from click.testing import CliRunner

    from desman.cli import cli
    from desman.config import open_config

    manager = open_config()
    manager.save(Config(diagnostics=False))
    manager.config_path.write_text("{", encoding="utf-8")
    diag.configure(True, None)
    diag.clear()

    result = CliRunner().invoke(cli, ["diagnostics", "status"])
    assert result.exit_code == 1 and "not valid JSON" in result.output
    assert not diag.enabled()
    assert not list((db.data_dir() / "logs").glob("*.jsonl"))


def test_chat_command_and_page_actions_keep_session_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman import ui
    from desman.chat import Chat
    from desman.core.sessions import Role, Sessions
    from desman.settings_actions import Diagnostics

    opened = db.open_db(":memory:")
    try:
        history = Sessions(opened)
        own = history.add(None, Role.USER, "own chat").session_id
        other = history.add(None, Role.USER, "other chat").session_id
        now = datetime.now(UTC)
        diag.configure(True, None)
        for session in (own, other):
            chat = Chat(history, session_id=session)
            monkeypatch.setattr(chat, "_dispatch_slash", lambda _: diag.event("slash"))
            monkeypatch.setattr(chat, "_dispatch_action", lambda _: diag.event("page"))
            monkeypatch.setattr(
                chat, "_apply_settings_action", lambda *_: diag.event("config_changed")
            )
            monkeypatch.setattr(chat, "_tell_waiting", lambda: diag.event("notice"))
            monkeypatch.setattr(chat, "_tell_blocked", lambda: None)
            chat._notices()
            chat._slash("/clear")
            chat._action(ui.SessionAction(type="pin", id=session))
            chat._settings_action(
                ui.SettingsAction(
                    type="settings", id="test", change=Diagnostics(section="diagnostics", on=True)
                )
            )
        assert [(row["event"], row["session"]) for row in diag.read(now, {own}, set())] == [
            ("notice", own),
            ("slash", own),
            ("page", own),
            ("config_changed", own),
        ]
    finally:
        opened.close()


def test_saving_bench_config_leaves_personal_journal_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman.config import ConfigManager, open_config

    manager = open_config()
    personal = Config()
    personal.add_key("GROQ_API_KEY", 'personal-"secret')
    monkeypatch.setenv("HF_TOKEN", "personal-hf-token")
    manager.save(personal)
    bench = tmp_path / "bench"
    bench.mkdir()
    bench_manager = ConfigManager(bench / "config.json")
    bench_config = Config()
    bench_config.add_key("GROQ_API_KEY", "bench-secret")
    monkeypatch.setenv("HF_TOKEN", "bench-hf-token")

    bench_manager.save(bench_config)
    with diag.context(session="session"):
        diag.event("test", message=r"personal-\"secret personal-hf-token bench-secret")
    [record] = [
        row
        for row in diag.read(datetime.now(UTC) - timedelta(minutes=1), {"session"}, set())
        if row["event"] == "test"
    ]
    assert record["message"] == "[key removed] [key removed] bench-secret"
    personal.diagnostics = False
    manager.save(personal)
    before = diag._settings
    bench_config.language = "es"
    bench_manager.save(bench_config)
    assert not diag.enabled()
    assert diag._settings is before


def test_reconfigure_keeps_current_secrets_until_new_ones_are_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HF_TOKEN", "previous-hf-token")
    diag.configure(True, Config())

    def collect(config: Config | None) -> tuple[str, ...]:
        diag.event("test", message="previous-hf-token")
        return ("next-hf-token",)

    monkeypatch.setattr(diag, "secrets", collect)
    with diag.context(session="session"):
        diag.configure(True, Config())
        diag.event("test", message="next-hf-token")
    records = diag.read(datetime.now(UTC) - timedelta(minutes=1), {"session"}, set())
    assert [row["message"] for row in records] == ["[key removed]", "[key removed]"]


@pytest.mark.parametrize("kind", ["cancelled", "abort", "interrupt", "waiting", "failed"])
def test_chat_turn_and_cli_log_an_exception_only_once(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import click
    from click.testing import CliRunner

    from desman import cli, runs, ui
    from desman.chat import Chat, run_turn
    from desman.config import open_config
    from desman.core.sessions import Sessions

    error = {
        "cancelled": ui.Cancelled(),
        "abort": click.Abort(),
        "interrupt": KeyboardInterrupt(),
        "waiting": runs.ModuleWaiting("interlocutor"),
        "failed": ValueError("unexpected failure"),
    }[kind]
    open_config().save(Config())

    def message(*args: object, **kwargs: object) -> None:
        raise error

    def open_interface(*args: object) -> None:
        with db.open_db(":memory:") as conn:
            run_turn("session", "hello", context=Chat(Sessions(conn)))

    monkeypatch.setattr(Chat, "_message", message)
    monkeypatch.setattr(cli, "_open_interface", open_interface)
    CliRunner().invoke(cli.cli)
    records = diag.read(datetime.now(UTC) - timedelta(minutes=1), {"session"}, set())
    assert [row["kind"] for row in records if row["event"] == "chat_turn"] == ["unknown"]
    if kind == "failed":
        assert [row["outcome"] for row in records if row["event"] == "chat_turn"] == ["failed"]
        assert [row["where"] for row in records if row["event"] == "exception"] == ["chat"]
    else:
        assert [row["outcome"] for row in records if row["event"] == "chat_turn"] == ["cancelled"]
        assert all(row["event"] != "exception" for row in records)


@pytest.mark.parametrize("error", [ConnectionError, BrokenPipeError, TimeoutError, ValueError])
def test_http_server_journals_only_unexpected_errors(error: type[Exception]) -> None:
    from socket import socket
    from unittest.mock import Mock

    from desman.gui.server import QuietHTTPServer

    diag.configure(True, None)
    server = QuietHTTPServer.__new__(QuietHTTPServer)
    try:
        raise error("handler failure")
    except Exception:
        server.handle_error(Mock(spec=socket), None)
    records = [
        json.loads(line)
        for path in (db.data_dir() / "logs").glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["type"] for row in records] == (["ValueError"] if error is ValueError else [])


@pytest.mark.parametrize("command", ["", "init-db"])
def test_cli_usage_error_omits_arguments_and_traceback(command: str) -> None:
    from click.testing import CliRunner

    from desman.cli import cli

    fake_key = "private-unconfigured-key-1234567"
    args = [command, fake_key] if command else ["--" + fake_key]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 2, result.output
    assert fake_key in result.output
    files = list((db.data_dir() / "logs").glob("*.jsonl"))
    text = "".join(path.read_text(encoding="utf-8") for path in files)
    assert fake_key not in text
    [error] = [
        row for line in text.splitlines() if (row := json.loads(line))["event"] == "exception"
    ]
    assert error["type"] == ("UsageError" if command else "NoSuchOption")
    assert error["command"] == ("cli " + command if command else "cli")
    assert "message" not in error and "traceback" not in error


def test_long_unicode_exception_is_kept_with_traceback_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "MAX_LINE", 800)
    diag.configure(True, None)
    since = datetime.now(UTC)
    with diag.context(session="session"):
        diag.event(
            "exception",
            message="Ошибка " * 4000,
            traceback="Строка " * 4000 + "Последняя строка",
        )
    [row] = diag.read(since, {"session"}, set())
    assert row["message"].startswith("Ошибка")
    assert row["traceback"].endswith("Последняя строка")
    [path] = (db.data_dir() / "logs").glob("*.jsonl")
    assert "Ошибка".encode() in path.read_bytes()
    assert len(path.read_bytes()) <= diag.MAX_LINE


@pytest.mark.parametrize("kind", ["stop", "exit", "generator", "base"])
def test_chat_turn_cancels_on_base_exceptions(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from desman.chat import Chat, run_turn
    from desman.core.sessions import Sessions
    from desman.gui.runners import Stopped

    error = {
        "stop": Stopped(),
        "exit": SystemExit(),
        "generator": GeneratorExit(),
        "base": BaseException(),
    }[kind]

    def message(*args: object, **kwargs: object) -> Never:
        raise error

    monkeypatch.setattr(Chat, "_message", message)
    diag.configure(True, None)
    with db.open_db(":memory:") as conn, pytest.raises(type(error)):
        run_turn("session", "hello", context=Chat(Sessions(conn)))
    [row] = diag.read(datetime.now(UTC) - timedelta(minutes=1), {"session"}, set())
    assert row["event"] == "chat_turn"
    assert row["outcome"] == "cancelled"


@pytest.mark.parametrize("enabled", [False, True])
def test_coordinator_diagnostics_lookup_is_optional_and_private_on_error(
    store: Store, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from desman.core.coordinator import Coordinator, Review, Success, Verdict
    from desman.core.models import SubtaskSpec, TaskSpec

    task = store.create_task(
        TaskSpec(goal="Goal", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")])
    )
    looked_up = []

    def unavailable(task_id: str) -> Never:
        looked_up.append(task_id)
        raise sqlite3.OperationalError("diagnostic lookup unavailable")

    def execute(_work: object) -> Success:
        diag.event("inside_execution")
        return Success(content={})

    def review(*_args: object) -> Review:
        diag.event("inside_review")
        return Review(verdict=Verdict.ACCEPT)

    monkeypatch.setattr(store, "task_session_is_temporary", unavailable)
    diag.configure(enabled, None)
    coordinator = Coordinator(store, execute, review, gate=lambda: diag.event("inside_tick"))
    assert coordinator.tick(task, [])
    assert coordinator.tick(task, [])
    assert looked_up == ([task] * 4 if enabled else [])
    assert not list((db.data_dir() / "logs").glob("*.jsonl"))


@pytest.mark.parametrize("phase", ["_execute", "_review", "gate"])
def test_worker_journals_tick_exception_once(
    store: Store, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from desman.core.coordinator import Coordinator, Review, Success, Verdict
    from desman.core.models import SubtaskSpec, TaskSpec

    diag.configure(True, None)
    task = store.create_task(
        TaskSpec(goal="Goal", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")])
    )
    if phase == "_review":
        claimed = store.claim("worker", task_id=task)
        assert claimed is not None and claimed.lease_token is not None
        store.submit(claimed.id, claimed.lease_token, {})
    coordinator = Coordinator(
        store, lambda _: Success(content={}), lambda *_: Review(verdict=Verdict.ACCEPT)
    )

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("worker crashed")

    monkeypatch.setattr(coordinator, phase, crash)
    with pytest.raises(RuntimeError, match="worker crashed"):
        coordinator.tick(None, [])
    [path] = (db.data_dir() / "logs").glob("*.jsonl")
    exceptions = [
        row
        for line in path.read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line))["event"] == "exception"
    ]
    [record] = exceptions
    assert record["where"] == "coordinator"
    assert record.get("task") == (None if phase == "gate" else task)


@pytest.mark.parametrize("failure", ["click", "unexpected", "cancelled"])
@pytest.mark.parametrize("temporary", [False, True])
def test_command_turn_diagnostic_outcome_and_temporary_privacy(
    monkeypatch: pytest.MonkeyPatch, failure: str, temporary: bool
) -> None:
    from dataclasses import replace

    import click

    from desman import commands, runs
    from desman.chat import Chat, run_turn
    from desman.config import open_config
    from desman.core.sessions import Role, Sessions
    from desman.llm.fake import FakeLLM

    config = make_config(language="en", configured=True)
    open_config().save(config)
    (path,) = (db.data_dir() / "logs").glob("*.jsonl")
    before = path.read_bytes()
    fake = FakeLLM('{"type":"command","name":"list","args":{}}')
    monkeypatch.setattr(runs, "models", lambda *_, **__: runs.Models(fake, None))
    error = {
        "click": click.ClickException("command failed"),
        "unexpected": RuntimeError("command failed"),
        "cancelled": KeyboardInterrupt(),
    }[failure]
    entry = commands.find("list")
    assert entry is not None

    def broken(ctx: commands.Context, args: commands.Args) -> Never:
        diag.event("inside_command")
        raise error

    find = commands.find
    monkeypatch.setattr(
        commands,
        "find",
        lambda name: replace(entry, handler=broken) if name == "list" else find(name),
    )
    with db.open_db(":memory:") as conn:
        sessions = Sessions(conn)
        session = sessions.add(None, Role.USER, "hello", temporary=temporary).session_id
        chat = Chat(sessions, temporary=temporary)
        if failure == "click":
            run_turn(session, "hello", context=chat, added=True)
        else:
            with pytest.raises(type(error)):
                run_turn(session, "hello", context=chat, added=True)
            if failure == "unexpected":
                diag.exception("cli", error)

        if temporary:
            sessions.erase(session)
        records = diag.read(datetime.now(UTC) - timedelta(minutes=1), {session}, set())

    if temporary:
        assert records == []
        assert path.read_bytes() == before
    else:
        [turn] = [row for row in records if row["event"] == "chat_turn"]
        assert turn["kind"] == "command"
        assert turn["outcome"] == ("cancelled" if failure == "cancelled" else "failed")


def test_status_exit_codes_are_not_journaled() -> None:
    from click.testing import CliRunner

    from desman.cli import EXIT_ACTIVE, cli
    from desman.core.coordinator import Coordinator, Review, Success, Verdict
    from desman.core.models import SubtaskSpec, TaskSpec

    with db.open_db() as conn:
        store = Store(conn)
        task = store.create_task(
            TaskSpec(
                goal="Goal", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")]
            )
        )
        runner = CliRunner()
        active = runner.invoke(cli, ["status", task])
        assert active.exit_code == EXIT_ACTIVE, active.output
        Coordinator(
            store, lambda _: Success(content={}), lambda *_: Review(verdict=Verdict.ACCEPT)
        ).run(task)
        done = runner.invoke(cli, ["status", task])
        assert done.exit_code == 0, done.output
    assert list((db.data_dir() / "logs").glob("*.jsonl"))
    for path in (db.data_dir() / "logs").glob("*.jsonl"):
        assert all(
            json.loads(line)["event"] != "exception"
            for line in path.read_text(encoding="utf-8").splitlines()
        )


@pytest.mark.parametrize("phase", ["_execute", "_review"])
def test_worker_keeps_temporary_task_diagnostics_private(
    store: Store, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from desman.core.coordinator import Coordinator, Review, Success, Verdict
    from desman.core.models import SubtaskSpec, TaskSpec
    from desman.core.sessions import Role, Sessions

    diag.configure(True, None)
    session = Sessions(store.conn).add(None, Role.USER, "private", temporary=True).session_id
    task = store.create_task(
        TaskSpec(goal="Goal", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")]),
        session_id=session,
    )
    if phase == "_review":
        claimed = store.claim("worker", task_id=task)
        assert claimed is not None and claimed.lease_token is not None
        store.submit(claimed.id, claimed.lease_token, {})
    coordinator = Coordinator(
        store, lambda _: Success(content={}), lambda *_: Review(verdict=Verdict.ACCEPT)
    )

    def crash(*args: object, **kwargs: object) -> None:
        diag.event("private_step")
        raise RuntimeError("private error")

    monkeypatch.setattr(coordinator, phase, crash)
    with pytest.raises(RuntimeError, match="private error"):
        coordinator.tick(None, [])
    assert not list((db.data_dir() / "logs").glob("*.jsonl"))
