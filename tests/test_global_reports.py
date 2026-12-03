"""Confirmed one-shot reports: exact bodies, privacy, signatures and durable receipts."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from click import ClickException
from click.testing import CliRunner

from conftest import FakeClock
from desman import commands, global_cli
from desman.cli import cli
from desman.config import ApiKey, Config, ConfigManager, Network, default_config_path, open_config
from desman.core import db, profile, sessions
from desman.core.models import SubtaskSpec, TaskSpec
from desman.core.retry import FailureKind
from desman.core.states import Actor, SubtaskStatus
from desman.core.store import Store
from desman.core.workspace import Workspace, workspace_root_for
from desman.net import node, protocol, sign
from desman.registry import store as registry_store
from desman.registry.cli import cli as registry_cli
from desman.registry.server import Registry
from test_registry import Node


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    opened = db.open_db(":memory:")
    yield opened
    opened.close()


@pytest.fixture
def joined() -> Config:
    config = Config(language="en", network=Network(enabled=True, registry="https://registry.test"))
    ConfigManager(default_config_path()).save(config)
    sign.node_key(sign.default_node_key_path())
    return config


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def respond(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(200, json={"id": "receipt", "kind": body["signed"]["report"]["kind"]})

    original = node.submit_report

    def submit(
        address: str, key: sign.NodeKey, signed: protocol.SignedReport, **kwargs: Any
    ) -> protocol.ReportReceived:
        kwargs["transport"] = httpx.MockTransport(respond)
        return original(address, key, signed, **kwargs)

    monkeypatch.setattr(node, "submit_report", submit)
    return seen


@pytest.mark.parametrize(
    "args", [["report", "It", "crashes"], ["share"], ["share", "--no-stats", "--failures"]]
)
def test_cli_preview_and_confirmation(
    joined: Config, sent: list[dict[str, Any]], args: list[str]
) -> None:
    runner = CliRunner()
    shown = runner.invoke(cli, ["global", *args, "--json"])
    assert shown.exit_code == 0, shown.output
    preview = json.loads(shown.output)
    assert preview["sent"] is False and sent == []
    wrong = runner.invoke(cli, ["global", *args, "--confirm", "0" * 64])
    assert wrong.exit_code == 1 and "preview changed" in wrong.output and sent == []
    result = runner.invoke(cli, ["global", *args, "--confirm", preview["confirmation"], "--json"])
    assert result.exit_code == 0, result.output
    assert sent == [preview["submission"]]
    assert json.loads(result.output)["sent"] is True
    opened = db.open_db()
    try:
        entry = opened.execute(
            "SELECT details_json FROM network_log WHERE action = 'report_sent'"
        ).fetchone()
        assert set(json.loads(entry[0])) == {"registry", "node", "id", "kind"}
        assert "It crashes" not in entry[0]
    finally:
        opened.close()


def test_off_and_empty_selection_send_nothing(sent: list[dict[str, Any]], joined: Config) -> None:
    runner = CliRunner()
    empty = runner.invoke(cli, ["global", "share", "--no-stats", "--no-failures"])
    assert empty.exit_code == 1 and "Choose statistics" in empty.output
    joined.network.enabled = False
    ConfigManager(default_config_path()).save(joined)
    for args in (["report", "problem"], ["share"]):
        result = runner.invoke(cli, ["global", *args])
        assert result.exit_code == 1 and "is off" in result.output
    assert sent == []


@pytest.mark.parametrize("secret", ["sk-plain-test", 'sk-test"secret', "sk-test\\secret"])
def test_bug_secrets_are_never_printed(
    joined: Config, sent: list[dict[str, Any]], secret: str
) -> None:
    joined.api_keys = {"GROQ_API_KEY": [ApiKey(value=secret)]}
    ConfigManager(default_config_path()).save(joined)
    result = CliRunner().invoke(cli, ["global", "report", f"Failure with {secret}", "--json"])
    assert result.exit_code == 1
    assert "contains an API key" in result.output
    assert secret not in result.output and json.dumps(secret) not in result.output
    assert sent == []


def failed_task(conn: sqlite3.Connection, clock: FakeClock, cause: str) -> str:
    store = Store(conn, clock=clock)
    task = store.create_task(
        TaskSpec(
            goal="task goal",
            subtasks=[SubtaskSpec(description="description", acceptance_criteria="ok")],
        )
    )
    sub = store.claim("test")
    assert sub is not None
    store.record_failure(
        sub.id,
        SubtaskStatus.RUNNING,
        Actor.EXECUTOR,
        FailureKind.PERMANENT,
        lease=sub.lease_token,
        reason=cause,
    )
    return task


def test_memory_secrets_and_locked_config_recheck(
    conn: sqlite3.Connection, joined: Config, clock: FakeClock
) -> None:
    secret = 'sk-test"\\secret'
    # Keep the failure inside the deterministic sharing window.
    clock.now = global_cli._utc_now()
    failed_task(conn, clock, secret)
    signed = global_cli.memory_upload(conn, joined, stats=False, failures=True, days=30)
    assert secret in signed.report.model_dump_json().replace('\\"', '"').replace("\\\\", "\\")
    joined.api_keys = {"GROQ_API_KEY": [ApiKey(value=secret)]}
    manager = ConfigManager(default_config_path())
    manager.save(joined)
    with pytest.raises(ClickException, match="contains an API key"):
        global_cli.memory_upload(conn, joined, stats=False, failures=True, days=30)
    with pytest.raises(ClickException, match="contains an API key"):
        global_cli.send_report(manager, conn, signed)


def test_task_snapshot_and_private_data(
    conn: sqlite3.Connection, joined: Config, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(global_cli, "_utc_now", clock)
    task = failed_task(conn, clock, "failure cause")
    profile.Profile(conn).add("private profile marker", profile.Author.PERSON)
    sessions.Sessions(conn).add(None, sessions.Role.USER, "private chat marker")
    Workspace(workspace_root_for(conn), task).write("secret.txt", "workspace contents marker")
    bug = global_cli.report_upload(conn, joined, "problem", task)
    assert isinstance(bug.report, protocol.BugReport) and bug.report.task is not None
    assert bug.report.task.status == "needs_human"
    sub = bug.report.task.subtasks[0]
    assert sub.kind == "text" and sub.failure == "permanent" and sub.cause == "failure cause"
    memory = global_cli.memory_upload(conn, joined, stats=True, failures=True, days=30)
    for signed in (bug, memory):
        body = signed.model_dump_json()
        assert all(
            marker not in body
            for marker in (
                "private profile marker",
                "private chat marker",
                "workspace contents marker",
            )
        )
    assert isinstance(memory.report, protocol.MemoryShare)
    assert memory.report.failures and memory.report.failures[0]["said"] == "failure cause"
    assert memory.report.since.endswith("T00:00:00.000Z")


@pytest.mark.parametrize(
    "name,args", [("global report", {"text": "problem"}), ("global share", {"failures": True})]
)
def test_chat_window_contains_exact_body(
    conn: sqlite3.Connection, joined: Config, name: str, args: dict[str, Any]
) -> None:
    context = commands.Context(
        Store(conn), open_config(), lambda *_: None, lambda _: False, lambda: None
    )
    entry = commands.find(name)
    assert entry is not None
    parsed = entry.args.model_validate(args)
    assert entry.kind_of(parsed) is commands.Kind.CHANGE
    window = entry.handler(context, parsed)
    assert isinstance(window, commands.Proposal)
    exact = json.loads(window.lines[1])
    signed = protocol.SubmitReport.model_validate(exact).signed
    key = sign.node_key(sign.default_node_key_path())
    key.public.verify(base64.b64decode(signed.signature), protocol.report_content(signed.report))
    expected = "Send this bug report" if name == "global report" else "Send this memory snapshot"
    assert expected in window.lines[0]
    assert "https://registry.test" in window.lines[0]
    assert window.warnings


def test_memory_window_is_stable_within_day(
    conn: sqlite3.Connection, joined: Config, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(global_cli, "_utc_now", clock)
    first = global_cli.memory_upload(conn, joined, stats=True, failures=False, days=30)
    clock.advance(60)
    second = global_cli.memory_upload(conn, joined, stats=True, failures=False, days=30)
    assert first == second


def signed_bug(key: sign.NodeKey, text: str = "problem") -> protocol.SignedReport:
    report = protocol.BugReport(
        text=text,
        version="0.2",
        commit=None,
        python="3.12",
        system="Linux",
        language="en",
        task=None,
    )
    return protocol.SignedReport(
        report=report,
        signer=key.fingerprint,
        signature=base64.b64encode(key.sign(protocol.report_content(report))).decode(),
    )


@pytest.fixture
def registry(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> Registry:
    root = sign.NodeKey.generate()
    root_path = tmp_path / "root.pub"
    root_path.write_bytes(sign.public_pem(root.public))
    monkeypatch.setattr(sign, "ROOT_PUB", root_path)
    path = tmp_path / "registry" / "registry.db"
    monkeypatch.setenv(registry_store.DIR_ENV, str(path.parent))
    registry_store.open_registry(path).close()
    return Registry(path, clock=clock)


def test_registry_accepts_retries_limits_and_signatures(
    registry: Registry, clock: FakeClock
) -> None:
    caller = Node(registry, clock)
    assert caller.register().status_code == 200
    first_id = None
    for i in range(5):
        body = protocol.SubmitReport(signed=signed_bug(caller.key, f"problem {i}")).model_dump(
            mode="json"
        )
        reply = caller.call("POST", protocol.REPORTS, body)
        assert reply.status_code == 200, reply.text
        if i == 0:
            first_id = reply.json()["id"]
    body = protocol.SubmitReport(signed=signed_bug(caller.key, "problem 0")).model_dump(mode="json")
    assert caller.call("POST", protocol.REPORTS, body).json()["id"] == first_id
    body = protocol.SubmitReport(signed=signed_bug(caller.key, "sixth")).model_dump(mode="json")
    reply = caller.call("POST", protocol.REPORTS, body)
    assert reply.status_code == 403 and reply.json()["error"] == "report_limit"
    memory = protocol.MemoryShare(
        since="2026-01-01T00:00:00Z", stats={}, failures=None, plan_fallbacks=None
    )
    signed = protocol.SignedReport(
        report=memory,
        signer=caller.fingerprint,
        signature=base64.b64encode(caller.key.sign(protocol.report_content(memory))).decode(),
    )
    assert (
        caller.call(
            "POST", protocol.REPORTS, protocol.SubmitReport(signed=signed).model_dump(mode="json")
        ).status_code
        == 200
    )
    forged = protocol.SubmitReport(signed=signed_bug(caller.key)).model_dump(mode="json")
    forged["signed"]["report"]["text"] = "tampered"
    assert caller.call("POST", protocol.REPORTS, forged).status_code == 401
    other = protocol.SubmitReport(signed=signed_bug(sign.NodeKey.generate())).model_dump(
        mode="json"
    )
    assert caller.call("POST", protocol.REPORTS, other).status_code == 401
    clock.advance(24 * 60 * 60 + 1)
    assert caller.call("POST", protocol.REPORTS, body).status_code == 200
    listing = CliRunner().invoke(registry_cli, ["reports", "--kind", "bug", "--json"])
    assert listing.exit_code == 0, listing.output
    assert len(json.loads(listing.output)) == 6
    shown = CliRunner().invoke(registry_cli, ["report", "show", str(first_id), "--json"])
    assert shown.exit_code == 0 and json.loads(shown.output)["id"] == first_id


def test_registry_upgrade_and_append_only(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "old.db"
    old = db.connect(path)
    db.migrate(old, registry_store.MIGRATIONS[:7])
    old.close()
    conn = registry_store.open_registry(path)
    try:
        received, created = registry_store.submit_report(
            conn, "node", signed_bug(sign.NodeKey.generate()), clock()
        )
        assert created
        for sql in ("UPDATE reports SET kind = 'memory'", "DELETE FROM reports"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)
        assert conn.execute("SELECT id FROM reports").fetchone()[0] == received.id
        event = conn.execute(
            "SELECT details_json FROM registry_log WHERE action = 'report_received'"
        ).fetchone()[0]
        assert json.loads(event) == {"id": received.id, "kind": "bug", "registered": False}
    finally:
        conn.close()


@pytest.mark.parametrize("memory", [False, True])
def test_node_to_registry_wire_round_trip(
    registry: Registry, clock: FakeClock, conn: sqlite3.Connection, joined: Config, memory: bool
) -> None:
    key = sign.node_key(sign.default_node_key_path())
    caller = Node(registry, clock, key=key)
    assert caller.register().status_code == 200
    signed = (
        global_cli.memory_upload(conn, joined, stats=True, failures=False, days=30)
        if memory
        else global_cli.report_upload(conn, joined, "problem", None)
    )
    wire = protocol.SubmitReport(signed=signed).model_dump(mode="json", exclude_none=True)
    received = global_cli.send_report(
        ConfigManager(default_config_path()),
        conn,
        signed,
        transport=httpx.MockTransport(caller._handle),
        clock=clock,
    )
    assert caller.last is not None and json.loads(caller.last.content) == wire
    assert received.kind == signed.report.kind
    # Neither the HTTP signature nor omitted null fields change the durable identity.
    again = global_cli.send_report(
        ConfigManager(default_config_path()),
        conn,
        signed,
        transport=httpx.MockTransport(caller._handle),
        clock=clock,
    )
    assert received == again


def test_confirmation_refuses_changed_memory_and_registry(
    joined: Config, sent: list[dict[str, Any]]
) -> None:
    runner = CliRunner()
    shown = json.loads(runner.invoke(cli, ["global", "share", "--json"]).output)
    conn = db.open_db()
    try:
        Store(conn).create_task(
            TaskSpec(
                goal="new work",
                subtasks=[SubtaskSpec(description="work", acceptance_criteria="ok")],
            )
        )
    finally:
        conn.close()
    changed = runner.invoke(cli, ["global", "share", "--confirm", shown["confirmation"]])
    assert changed.exit_code == 1 and "preview changed" in changed.output
    preview = json.loads(runner.invoke(cli, ["global", "report", "problem", "--json"]).output)
    joined.network.registry = "https://other.test"
    ConfigManager(default_config_path()).save(joined)
    changed = runner.invoke(
        cli, ["global", "report", "problem", "--confirm", preview["confirmation"]]
    )
    assert changed.exit_code == 1 and "preview changed" in changed.output
    assert sent == []


def test_invalid_contents_and_report_size_are_generic(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "private invalid text" * 400
    with pytest.raises(ClickException, match="invalid contents") as raised:
        global_cli.report_upload(conn, joined, secret, None)
    assert secret not in str(raised.value)
    monkeypatch.setattr(protocol, "MAX_REPORT_BYTES", 100)
    with pytest.raises(ClickException, match="too large"):
        global_cli.report_upload(conn, joined, "problem", None)


def test_registry_refuses_oversized_reports_and_accepts_left_nodes(
    registry: Registry, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = Node(registry, clock)
    assert caller.register().status_code == 200
    body = protocol.SubmitReport(signed=signed_bug(caller.key)).model_dump(mode="json")
    with monkeypatch.context() as limited:
        limited.setattr(protocol, "MAX_REPORT_BYTES", 100)
        reply = caller.call("POST", protocol.REPORTS, body)
        assert reply.status_code == 400
    assert caller.call("POST", protocol.LEAVE).status_code == 200
    # A node that left may still report (ADR 0022: reports need no registration).
    assert caller.call("POST", protocol.REPORTS, body).status_code == 200


def test_registry_accepts_reports_from_unregistered_keys_within_a_shared_limit(
    registry: Registry, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol, "MAX_UNREGISTERED_REPORTS_PER_DAY", 3)
    registered = Node(registry, clock)
    assert registered.register().status_code == 200
    strangers = [Node(registry, clock) for _ in range(4)]
    for i, stranger in enumerate(strangers[:3]):
        body = protocol.SubmitReport(signed=signed_bug(stranger.key, f"p{i}")).model_dump(
            mode="json"
        )
        reply = stranger.call("POST", protocol.REPORTS, body)
        assert reply.status_code == 200, reply.text
        assert stranger.call("POST", protocol.REPORTS, body).status_code == 200  # a retry
    body = protocol.SubmitReport(signed=signed_bug(strangers[3].key)).model_dump(mode="json")
    reply = strangers[3].call("POST", protocol.REPORTS, body)
    assert reply.status_code == 403 and reply.json()["error"] == "report_pool_full"
    # Registered nodes keep their own limit; unregistered keys never join the network.
    body = protocol.SubmitReport(signed=signed_bug(registered.key)).model_dump(mode="json")
    assert registered.call("POST", protocol.REPORTS, body).status_code == 200
    assert strangers[0].call("POST", protocol.HEARTBEAT, {}).status_code == 403
    clock.advance(24 * 60 * 60 + 1)
    body = protocol.SubmitReport(signed=signed_bug(strangers[3].key)).model_dump(mode="json")
    assert strangers[3].call("POST", protocol.REPORTS, body).status_code == 200
    # Shared memory still needs an active node.
    memory = protocol.MemoryShare(
        since="2026-01-01T00:00:00Z", stats={}, failures=None, plan_fallbacks=None
    )
    signed = protocol.SignedReport(
        report=memory,
        signer=strangers[0].key.fingerprint,
        signature=base64.b64encode(strangers[0].key.sign(protocol.report_content(memory))).decode(),
    )
    reply = strangers[0].call(
        "POST", protocol.REPORTS, protocol.SubmitReport(signed=signed).model_dump(mode="json")
    )
    assert reply.status_code == 403 and reply.json()["error"] == "not_registered"
    # A node that leaves later keeps its earlier reports out of the shared pool.
    assert registered.call("POST", protocol.LEAVE).status_code == 200
    conn = registry_store.open_registry(registry_store.default_dir() / "registry.db")
    try:
        rows = {tuple(row) for row in conn.execute("SELECT node, registered FROM reports")}
    finally:
        conn.close()
    assert (registered.key.fingerprint, 1) in rows
    assert (strangers[0].key.fingerprint, 0) in rows


def test_failure_secret_is_refused_by_cli_without_output(
    joined: Config,
    sent: list[dict[str, Any]],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = 'sk-private"\\failure'
    monkeypatch.setattr(global_cli, "_utc_now", clock)
    conn = db.open_db()
    try:
        failed_task(conn, clock, secret)
    finally:
        conn.close()
    joined.api_keys = {"GROQ_API_KEY": [ApiKey(value="unrelated"), ApiKey(value=secret)]}
    ConfigManager(default_config_path()).save(joined)
    result = CliRunner().invoke(cli, ["global", "share", "--failures", "--json"])
    assert result.exit_code == 1 and "contains an API key" in result.output
    assert secret not in result.output and json.dumps(secret) not in result.output
    assert sent == []


def test_report_signature_has_a_separate_domain(registry: Registry, clock: FakeClock) -> None:
    caller = Node(registry, clock)
    assert caller.register().status_code == 200
    signed = signed_bug(caller.key)
    signature = base64.b64encode(
        caller.key.sign(sign.canonical(signed.report.model_dump(mode="json")))
    ).decode()
    wrong_domain = signed.model_copy(update={"signature": signature})
    reply = caller.call(
        "POST", protocol.REPORTS, protocol.SubmitReport(signed=wrong_domain).model_dump(mode="json")
    )
    assert reply.status_code == 401


@pytest.mark.parametrize("confirm", [False, True, None])
def test_described_malfunction_offers_a_report(
    conn: sqlite3.Connection,
    joined: Config,
    sent: list[dict[str, Any]],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    confirm: bool | None,
) -> None:
    from desman import runs, ui
    from desman.chat import Chat
    from desman.llm.fake import FakeLLM

    config = joined.model_copy(
        update={"configured": True, "network": joined.network if confirm is not None else Network()}
    )
    open_config().save(config)
    text = "DESMAN crashes when I open /status."
    history = sessions.Sessions(conn, clock=clock)
    session = history.add(None, sessions.Role.USER, "Run an example task.").session_id
    task = Store(conn, clock=clock).create_task(
        TaskSpec(
            goal="Example goal",
            subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")],
        ),
        session_id=session,
    )
    provider = FakeLLM(clock=clock, sleep=clock.sleep).on(
        "Chat turn",
        json.dumps(
            {"type": "command", "name": "global report", "args": {"text": text, "task": task}}
        ),
    )
    monkeypatch.setattr(runs, "models", lambda *args, **kwargs: runs.Models(provider, None))

    def decide(question: str, default: bool = False) -> bool:
        assert confirm is not None and not default and not sent
        shown = capsys.readouterr().out
        assert "Send this bug report" in shown and text in shown
        return confirm

    monkeypatch.setattr(ui, "confirm", decide)
    chat = Chat(history)
    chat.session_id = session
    chat._message(text)
    [request] = provider.calls
    assert "offer to report it with a report chat command turn" in request.messages[0].content
    if confirm:
        [submission] = sent
        report = submission["signed"]["report"]
        assert report["text"] == text
        assert report["task"]["goal"] == "Example goal"
    else:
        assert not sent
    if confirm is None:
        assert "join it first (`desman global join`)" in capsys.readouterr().err
        assert not open_config().load().network.enabled


def test_diagnostic_snapshot(conn: sqlite3.Connection, joined: Config) -> None:
    import os
    from datetime import UTC, datetime

    from desman import diag_report
    from desman.core import diag

    key = 'configured-"key'
    joined.add_key("GROQ_API_KEY", key)
    history = sessions.Sessions(conn)
    opening = history.add(None, sessions.Role.USER, f"first message {key}")
    session_id = opening.session_id
    spec = TaskSpec(
        goal="Example", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")]
    )
    task_id = Store(conn).create_task(spec, session_id=session_id)
    history.add(session_id, sessions.Role.DESMAN, "second message", task_id=task_id)
    sub = Store(conn).claim("test")
    assert sub is not None and sub.lease_token is not None
    Store(conn).submit(sub.id, sub.lease_token, {"text": f"result {key}"})
    other_session = history.add(None, sessions.Role.USER, "other chat").session_id
    other_task = Store(conn).create_task(spec, session_id=other_session)
    conn.executemany(
        """INSERT INTO model_calls
           (task_id, session_id, provider, model, key_id, prompt_hash, latency_ms, role)
           VALUES (?, ?, 'groq', ?, 'key-fingerprint', 'prompt-hash', 10, ?)""",
        [
            (task_id, session_id, "task-model", "executor"),
            (None, session_id, "chat-model", "interlocutor"),
            (None, other_session, "other-model", "interlocutor"),
        ],
    )
    history.register_turn(opening.seq)
    history.settle_turn(opening.seq)
    diag.configure(True, joined)
    with diag.context(task=task_id):
        diag.event("own_task", message=f"journal {key}")
    with diag.context(session=session_id):
        diag.event("own_session")
    with diag.context(task=other_task):
        diag.event("other_task")
    with diag.context(session=other_session):
        diag.event("other_session")
    signed, path = diag_report.build(conn, joined, "chat", session_id, "description")
    report = signed.report
    assert isinstance(report, protocol.DiagnosticReport)
    data = protocol.unpack(report)
    assert data.session is not None
    assert [row["text"] for row in data.session.messages] == [
        "first message [key removed]",
        "second message",
    ]
    assert data.session.chat_turns[0]["settled_at"]
    assert len(data.tasks) == 1
    assert data.tasks[0].audit_log
    [task_call] = data.tasks[0].model_calls
    [chat_call] = data.session.model_calls
    assert task_call["role"] == "executor" and task_call["status"] == "ok"
    assert chat_call["role"] == "interlocutor" and chat_call["model"] == "chat-model"
    assert chat_call.keys() == task_call.keys()
    assert diag_report.preview_details(report)["counts"]["calls"] == 2
    assert data.tasks[0].artifacts[0]["name"] == "result"
    assert path is not None
    assert key not in path.read_text(encoding="utf-8")
    assert "key-fingerprint" not in path.read_text(encoding="utf-8")
    assert "result [key removed]" in data.tasks[0].subtasks[0]["result"]
    assert [row["event"] for row in data.journal if row.get("task") or row.get("session")] == [
        "own_task",
        "own_session",
    ]
    assert path.read_bytes() == sign.canonical(data.model_dump(mode="json"))
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    signed, _ = diag_report.build(conn, joined, "task", task_id)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    task_data = protocol.unpack(signed.report)
    assert task_data.session is None and task_data.tasks == data.tasks
    assert [row["event"] for row in task_data.journal if row.get("task") or row.get("session")] == [
        "own_task"
    ]
    assert diag_report.preview_details(signed.report)["counts"]["calls"] == 1
    assert datetime.fromisoformat(task_data.meta.at) <= datetime.now(UTC)


def test_diagnostic_build_prunes_stale_report_files(
    conn: sqlite3.Connection, joined: Config
) -> None:
    import os
    from datetime import UTC, datetime, timedelta

    from desman import diag_report

    session_id = sessions.Sessions(conn).add(None, sessions.Role.USER, "report it").session_id
    folder = db.data_dir() / "reports"
    folder.mkdir()
    old_mtime = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    for name in ("report-old.json", "pending-old.json", "other.json"):
        path = folder / name
        path.touch()
        os.utime(path, (old_mtime, old_mtime))
    (folder / "report-recent.json").touch()
    (folder / "pending-recent.json").touch()

    _, preview = diag_report.build(conn, joined, "chat", session_id)

    assert preview is not None
    assert {path.name for path in folder.iterdir()} == {
        preview.name,
        "other.json",
        "report-recent.json",
        "pending-recent.json",
    }


def test_diagnostic_preview_is_stable(joined: Config, sent: list[dict[str, Any]]) -> None:
    from desman.core import diag

    opened = db.open_db()
    try:
        sessions.Sessions(opened).add(None, sessions.Role.USER, "It froze.")
    finally:
        opened.close()
    runner = CliRunner()
    args = ["report", "chat", "It", "froze", "--json"]
    shown = runner.invoke(cli, args)
    assert shown.exit_code == 0, (shown.output, shown.exception)
    preview = json.loads(shown.output)
    assert sent == []
    wrong = runner.invoke(cli, [*args, "--confirm", "0" * 64])
    assert wrong.exit_code == 1 and sent == []
    diag.event("new_event")
    result = runner.invoke(cli, [*args, "--confirm", preview["confirmation"]])
    assert result.exit_code == 0, (result.output, result.exception)
    assert sent == [preview["submission"]]
    joined.network.enabled = False
    open_config().save(joined)
    saved_reports = set((db.default_db_path().parent / "reports").iterdir())
    refused = runner.invoke(cli, args)
    assert refused.exit_code == 1 and "is off" in refused.output
    assert set((db.default_db_path().parent / "reports").iterdir()) == saved_reports


def test_large_diagnostic_trims_oldest_messages(conn: sqlite3.Connection, joined: Config) -> None:
    import random

    from desman import diag_report

    rng = random.Random(42)
    history = sessions.Sessions(conn)
    session_id = history.add(None, sessions.Role.USER, "oldest").session_id
    for _ in range(10):
        history.add(session_id, sessions.Role.INTERLOCUTOR, rng.randbytes(25_000).hex())
    history.add(session_id, sessions.Role.USER, "latest")
    signed, _ = diag_report.build(conn, joined, "chat", session_id)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    data = protocol.unpack(signed.report)
    assert data.truncated["messages"] > 0
    assert data.session is not None
    assert data.session.messages[0]["text"] != "oldest"
    assert data.session.messages[-1]["text"] == "latest"
    assert len(protocol.SubmitReport(signed=signed).model_dump_json().encode()) <= protocol.MAX_BODY


def test_registry_validates_and_shows_diagnostic_reports(
    registry: Registry, clock: FakeClock, conn: sqlite3.Connection, joined: Config, tmp_path: Path
) -> None:
    import hashlib
    import zlib

    from desman import diag_report

    session_id = sessions.Sessions(conn).add(None, sessions.Role.USER, "report it").session_id
    signed, _ = diag_report.build(conn, joined, "chat", session_id)
    report = signed.report
    assert isinstance(report, protocol.DiagnosticReport)
    caller = Node(registry, clock)
    assert caller.register().status_code == 200

    def send(payload: protocol.DiagnosticReport) -> httpx.Response:
        replacement = protocol.SignedReport(
            report=payload,
            signer=caller.key.fingerprint,
            signature=base64.b64encode(caller.key.sign(protocol.report_content(payload))).decode(),
        )
        return caller.call(
            "POST", protocol.REPORTS, {"signed": replacement.model_dump(mode="json")}
        )

    for payload in [
        report.model_copy(update={"payload": "invalid!"}),
        report.model_copy(update={"content_sha256": "0" * 64}),
        *[
            report.model_copy(
                update={
                    "payload": base64.b64encode(zlib.compress(raw)).decode(),
                    "content_sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            for raw in (b" " * (protocol.MAX_DIAGNOSTIC_CONTENT + 1), b'{"extra":true}')
        ],
    ]:
        invalid = send(payload)
        assert invalid.status_code == 400
        assert invalid.json()["error"] == "malformed"
    accepted = send(report)
    assert accepted.status_code == 200, accepted.text
    report_id = accepted.json()["id"]
    shown = CliRunner().invoke(registry_cli, ["report", "show", report_id, "--json"])
    assert shown.exit_code == 0, shown.output
    saved = json.loads(shown.output)
    assert saved["content"] == protocol.unpack(report).model_dump(mode="json")
    assert saved["report"]["report"] == report.model_dump(mode="json", exclude={"payload"})
    assert saved["report"]["signer"] == caller.key.fingerprint
    expected_signature = base64.b64encode(caller.key.sign(protocol.report_content(report))).decode()
    assert saved["report"]["signature"] == expected_signature
    assert saved["id"] == report_id
    assert saved["node"] == caller.key.fingerprint
    assert saved["created_at"] == db.to_iso(clock())
    assert saved["kind"] == "diagnostic"
    save = tmp_path / "report.json"
    assert (
        CliRunner()
        .invoke(registry_cli, ["report", "show", report_id, "--save", str(save)])
        .exit_code
        == 0
    )
    assert json.loads(save.read_text(encoding="utf-8")) == json.loads(shown.output)

    with registry_store.connection(registry.path) as stored_conn:
        bad, _ = registry_store.submit_report(
            stored_conn,
            caller.key.fingerprint,
            signed.model_copy(update={"report": report.model_copy(update={"payload": "invalid!"})}),
            clock(),
        )
    failed = CliRunner().invoke(registry_cli, ["report", "show", bad.id, "--json"])
    assert failed.exit_code == 1
    assert "The stored diagnostic report could not be unpacked." in failed.output


@pytest.mark.parametrize("confirm", [False, True])
def test_slash_report_asks_before_sending(
    conn: sqlite3.Connection,
    joined: Config,
    sent: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    session_id = history.add(None, sessions.Role.USER, "This is the conversation.").session_id

    def decide(question: str, *, default: bool) -> bool:
        assert not default and sent == []
        assert "https://registry.test" in question and "Preview file" in question
        assert question.startswith(f"Chat {session_id[:8]}: This is the conversation.")
        assert "The full chat text" in question
        return confirm

    monkeypatch.setattr(ui, "confirm", decide)
    assert Chat(history, session_id=session_id)._slash("/report Reproduce this")
    assert len(sent) == int(confirm)
    assert bool(list((db.data_dir() / "reports").glob("report-*.json"))) is confirm
    if confirm:
        report = protocol.SubmitReport.model_validate(sent[0]).signed.report
        assert isinstance(report, protocol.DiagnosticReport)
        data = protocol.unpack(report)
        assert data.meta.text == "Reproduce this"


def test_diagnostic_migration_preserves_existing_reports() -> None:
    old_key = sign.NodeKey.generate()
    existing = signed_bug(old_key, "Existing report")
    conn = db.connect(":memory:")
    try:
        db.migrate(conn, registry_store.MIGRATIONS[:-2])  # before the diagnostic rebuild
        conn.execute(
            "INSERT INTO reports (id, node, kind, report_json, created_at) "
            "VALUES (?, ?, 'bug', ?, ?)",
            ("existing-id", old_key.fingerprint, existing.model_dump_json(), "2026-01-01"),
        )
        assert db.migrate(conn, registry_store.MIGRATIONS) == 2
        assert conn.execute("SELECT kind, report_json, registered FROM reports").fetchone()[:] == (
            "bug",
            existing.model_dump_json(),
            1,
        )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM reports")
    finally:
        conn.close()


def test_diagnostic_without_commit_confirms_and_reaches_registry(
    registry: Registry, clock: FakeClock, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import diag_report

    monkeypatch.setattr(diag_report, "report_commit", lambda: None)
    caller = Node(registry, clock, key=sign.node_key(sign.default_node_key_path()))
    assert caller.register().status_code == 200
    original = node.submit_report

    def submit(
        address: str, key: sign.NodeKey, signed: protocol.SignedReport, **kwargs: Any
    ) -> protocol.ReportReceived:
        kwargs.update(transport=httpx.MockTransport(caller._handle), clock=clock)
        return original(address, key, signed, **kwargs)

    monkeypatch.setattr(node, "submit_report", submit)
    opened = db.open_db()
    try:
        sessions.Sessions(opened).add(None, sessions.Role.USER, "It froze.")
    finally:
        opened.close()
    runner = CliRunner()
    args = ["report", "chat", "--json"]
    shown = runner.invoke(cli, args)
    assert shown.exit_code == 0, (shown.output, shown.exception)
    preview = json.loads(shown.output)
    [pending] = (db.data_dir() / "reports").glob("pending-*.json")
    wire = json.loads(pending.read_bytes())
    assert wire == preview["submission"]
    assert "commit" not in wire["signed"]["report"]
    parsed = protocol.SubmitReport.model_validate(wire).signed.report
    assert isinstance(parsed, protocol.DiagnosticReport)
    meta = protocol.unpack(parsed).meta
    assert parsed.commit is None and meta.commit is None
    assert protocol.DiagnosticMeta.model_validate(meta.model_dump(exclude_none=True)) == meta
    confirmed = runner.invoke(cli, [*args, "--confirm", preview["confirmation"]])
    assert confirmed.exit_code == 0, (confirmed.output, confirmed.exception)
    assert caller.last is not None
    assert json.loads(caller.last.content) == wire


def test_large_diagnostic_trims_oldest_audit_details(
    conn: sqlite3.Connection, joined: Config
) -> None:
    import random

    from desman import diag_report

    rng = random.Random(42)
    history = sessions.Sessions(conn)
    session_id = history.add(None, sessions.Role.USER, "report it").session_id
    spec = TaskSpec(
        goal="Example", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")]
    )
    store = Store(conn)
    ids = []
    for _ in range(40):
        task = store.create_task(spec, session_id=session_id)
        ids.append(task)
        store.note_task(task, Actor.HUMAN, "example", {"text": rng.randbytes(5_000).hex()})

    signed, _ = diag_report.build(conn, joined, "chat", session_id)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    data = protocol.unpack(signed.report)
    assert {task.id for task in data.tasks} == set(ids)
    assert data.truncated["audit_details"] > 0
    oldest = data.tasks[0].audit_log[-1]
    assert oldest["action"] == "example" and oldest["actor"] == "human" and oldest["ts"]
    assert "details" not in oldest
    assert data.tasks[-1].audit_log[-1]["details"]["text"]
    assert len(protocol.SubmitReport(signed=signed).model_dump_json().encode()) <= protocol.MAX_BODY


def test_chat_report_ref_rejects_empty_and_ambiguous(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from desman import diag_report

    ids = iter(["same-first", "same-second"])
    monkeypatch.setattr(
        sessions, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(ids)))
    )
    history = sessions.Sessions(conn)
    for _ in range(2):
        history.add(None, sessions.Role.USER, "report it")
    with pytest.raises(ClickException, match=r"No session matches"):
        diag_report.build(conn, joined, "chat", "")
    with pytest.raises(ClickException, match=r"More than one session matches same\."):
        diag_report.build(conn, joined, "chat", "same")


def test_slash_report_task_requires_a_matching_task(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat

    chat = Chat(sessions.Sessions(conn))
    task = Store(conn).create_task(
        TaskSpec(
            goal="Example", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")]
        )
    )
    reports = []
    errors: list[str] = []
    monkeypatch.setattr(chat, "_diagnostic_report", lambda *args: reports.append(args))
    monkeypatch.setattr(ui, "error", errors.append)

    assert chat._slash("/report task is stuck")
    assert chat._slash(f"/report task {task[:12]} stuck")
    assert chat._slash("/report task")
    assert reports == [("task", task, "stuck")]
    assert errors == ["No task matches is.", "Usage: /report task ID [TEXT]"]


def test_slash_report_shows_task_lookup_errors(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat
    from desman.core import store

    ids = iter(["abcd0001", "sub1", "abcd0002", "sub2"])
    monkeypatch.setattr(store, "_new_id", lambda: next(ids))
    chat = Chat(sessions.Sessions(conn))
    spec = TaskSpec(
        goal="Example", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")]
    )
    chat.store.create_task(spec)
    chat.store.create_task(spec)

    errors: list[str] = []
    monkeypatch.setattr(ui, "error", errors.append)

    def unexpected_report(*args: object) -> None:
        pytest.fail("A failed task lookup must not open a report.")

    monkeypatch.setattr(chat, "_diagnostic_report", unexpected_report)
    from desman import i18n

    previous = i18n.language()
    i18n.set_language("ru")
    try:
        assert chat._slash("/report task abcd stuck")
        assert chat._slash("/report task ffff stuck")
    finally:
        i18n.set_language(previous)
    assert errors == [
        "Найдено несколько совпадений. Укажите более длинную часть ID.",
        "Задача ffff не найдена.",
    ]


def test_empty_chat_report_message_from_terminal_and_page(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat

    manager = open_config()
    manager.save(Config())
    expected = "Nothing to report in this chat yet: send a message first."
    errors: list[str] = []
    monkeypatch.setattr(ui, "error", errors.append)
    assert Chat(sessions.Sessions(conn))._slash("/report")
    assert errors == [expected]

    page = commands.Context(Store(conn), manager, lambda *_: None, lambda _: False, on_page=True)
    entry = commands.find("report chat")
    assert entry is not None
    with pytest.raises(ClickException) as exc:
        entry.handler(page, commands.FullReportArgs(scope="chat"))
    assert exc.value.format_message() == expected


@pytest.mark.parametrize("kind", ["bug", "memory"])
def test_registry_show_preserves_legacy_stored_json(
    registry: Registry, clock: FakeClock, kind: str
) -> None:
    key = sign.NodeKey.generate()
    raw = {"report": {"kind": kind}, "signer": key.fingerprint, "signature": "stored"}
    with registry_store.connection(registry.path) as opened:
        opened.execute(
            "INSERT INTO reports (id, node, kind, report_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("legacy", key.fingerprint, kind, json.dumps(raw), db.to_iso(clock())),
        )
    shown = CliRunner().invoke(registry_cli, ["report", "show", "legacy", "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["report"] == raw


def test_registry_checks_diagnostic_quota_before_unpacking(
    conn: sqlite3.Connection,
    joined: Config,
    registry: Registry,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman import diag_report

    caller = Node(registry, clock)
    assert caller.register().status_code == 200
    session_id = sessions.Sessions(conn).add(None, sessions.Role.USER, "report it").session_id
    monkeypatch.setattr(protocol, "MAX_REPORTS_PER_DAY", 1)

    def submission(text: str) -> dict[str, Any]:
        signed, _ = diag_report.build(conn, joined, "chat", session_id, text)
        payload = signed.model_copy(
            update={
                "signer": caller.key.fingerprint,
                "signature": base64.b64encode(
                    caller.key.sign(protocol.report_content(signed.report))
                ).decode(),
            }
        )
        return protocol.SubmitReport(signed=payload).model_dump(mode="json")

    first = submission("first")
    second = submission("second")
    accepted = caller.call("POST", protocol.REPORTS, first)
    assert accepted.status_code == 200, accepted.text

    def unexpected_unpack(report: protocol.DiagnosticReport) -> protocol.DiagnosticContent:
        pytest.fail("A submission at the daily limit must not be unpacked.")

    monkeypatch.setattr(protocol, "unpack", unexpected_unpack)
    retry = caller.call("POST", protocol.REPORTS, first)
    assert retry.status_code == 200 and retry.json() == accepted.json()
    excess = caller.call("POST", protocol.REPORTS, second)
    assert excess.status_code == 403
    assert excess.json()["error"] == "report_limit"


@pytest.mark.parametrize("cancel", [True, False])
def test_report_window_discards_preview_on_cancel_or_send_failure(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    session_id = history.add(None, sessions.Role.USER, "preview").session_id
    folder = db.data_dir() / "reports"

    def decide(question: str, *, default: bool) -> bool:
        assert len(list(folder.glob("report-*.json"))) == 1
        if cancel:
            raise ui.Cancelled()
        return True

    def fail(*args: Any, **kwargs: Any) -> None:
        assert not cancel
        raise ClickException("Registry unavailable.")

    monkeypatch.setattr(ui, "confirm", decide)
    monkeypatch.setattr(global_cli, "send_report", fail)
    chat = Chat(history, session_id=session_id)
    if cancel:
        monkeypatch.setattr(ui, "text", lambda _: "reproduction")
        chat._report_problem()
    else:
        assert chat._slash("/report")
    assert not list(folder.glob("report-*.json"))


@pytest.mark.parametrize("explicit", [False, True])
def test_temporary_chat_report_stays_in_memory_and_cli_refuses_it(
    joined: Config, monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]], explicit: bool
) -> None:
    from desman import ui
    from desman.chat import Chat

    opened = db.open_db()
    try:
        history = sessions.Sessions(opened)
        session_id = history.add(None, sessions.Role.USER, "temporary", temporary=True).session_id
        history.add(session_id, sessions.Role.USER, "full preview text")
        folder = db.data_dir() / "reports"

        def decide(question: str, *, default: bool) -> bool:
            assert "Messages: 2." in question
            assert "full preview text" not in question
            assert "Preview file:" not in question
            assert not folder.exists()
            return True

        monkeypatch.setattr(ui, "confirm", decide)
        chat = Chat(history, temporary=True)
        chat.session_id = session_id
        selection = f" --session {session_id[:8]}" if explicit else ""
        assert chat._slash(f"/report chat{selection}")
        assert len(sent) == 1 and not folder.exists()
        result = CliRunner().invoke(cli, ["report", "chat", "--session", session_id])
        assert result.exit_code == 1 and "Select a non-temporary chat session." in result.output
        assert not folder.exists()
    finally:
        opened.close()


def test_catalog_chat_scope_and_explicit_slash_session(
    conn: sqlite3.Connection,
    joined: Config,
    monkeypatch: pytest.MonkeyPatch,
    sent: list[dict[str, Any]],
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    current = history.add(None, sessions.Role.USER, "current chat").session_id
    other = history.add(None, sessions.Role.USER, "another chat").session_id
    temporary = history.add(None, sessions.Role.USER, "temporary", temporary=True).session_id
    history.rename(other, "named\u202e\x1b" + "x" * 75)
    ctx = commands.Context(
        Store(conn), open_config(), lambda *_: None, lambda _: False, session_id=lambda: current
    )
    entry = commands.find("report chat")
    assert entry is not None
    with pytest.raises(ClickException, match="Only the current chat"):
        entry.handler(ctx, commands.FullReportArgs(scope="chat", ref=other))
    assert not (db.data_dir() / "reports").exists()
    proposal = entry.handler(ctx, commands.FullReportArgs(scope="chat", ref=current[:8]))
    assert isinstance(proposal, commands.Proposal)
    assert proposal.lines[0] == f"Chat {current[:8]}: current chat"
    assert proposal.discard is not None
    proposal.discard()

    def decide(question: str, *, default: bool) -> bool:
        assert question.splitlines()[0] == f"Chat {other[:8]}: named" + "x" * 55
        return True

    monkeypatch.setattr(ui, "confirm", decide)
    chat = Chat(history, session_id=current)
    assert chat._slash(f"/report chat --session {other[:8]} Some details")
    report = protocol.SubmitReport.model_validate(sent[0]).signed.report
    assert isinstance(report, protocol.DiagnosticReport)
    assert protocol.unpack(report).meta.text == "Some details"
    errors: list[str] = []
    monkeypatch.setattr(ui, "error", errors.append)
    assert chat._slash(f"/report chat --session {temporary} Some details")
    assert errors == ["Select a non-temporary chat session."]


def test_task_report_includes_unscoped_diagnostics_from_matching_pid(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from desman import diag_report
    from desman.core import diag

    diag.configure(True, joined)
    diag.event("provider_error", http_status=429)
    diag.event("warning_shown", message="planner retry")
    with monkeypatch.context() as patch:
        patch.setattr(os, "getpid", lambda: -1)
        diag.event("provider_error", http_status=503)
    task = Store(conn).create_task(
        TaskSpec(
            goal="run\x1b\n" + "x" * 75,
            subtasks=[SubtaskSpec(description="Do it", acceptance_criteria="Done")],
        )
    )
    with diag.context(task=task):
        diag.event("task_created")
    signed, _ = diag_report.build(conn, joined, "task", task)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    assert diag_report.preview(signed.report)[0] == f"Task {task[:8]}: run" + "x" * 57
    journal = protocol.unpack(signed.report).journal
    assert [row["http_status"] for row in journal if row["event"] == "provider_error"] == [429]
    assert all(row["event"] != "warning_shown" for row in journal)


def test_report_chat_cli_uses_latest_kept_message_and_strips_ref(joined: Config) -> None:
    with db.open_db() as opened:
        history = sessions.Sessions(opened)
        pinned = history.add(None, sessions.Role.USER, "pinned").session_id
        history.pin(pinned, True)
        latest = history.add(None, sessions.Role.USER, "latest kept").session_id
        deleted = history.add(None, sessions.Role.USER, "deleted").session_id
        history.delete(deleted)
        history.add(None, sessions.Role.USER, "temporary", temporary=True)
    runner = CliRunner()

    def selected(*args: str) -> str:
        result = runner.invoke(cli, ["report", "chat", "--json", *args])
        assert result.exit_code == 0, result.output
        signed = protocol.SubmitReport.model_validate(
            json.loads(result.output)["submission"]
        ).signed
        assert isinstance(signed.report, protocol.DiagnosticReport)
        session = protocol.unpack(signed.report).session
        assert session is not None
        return session.id

    assert selected() == latest
    assert selected("--session", f"  {pinned}  ") == pinned
    short = runner.invoke(cli, ["report", "chat", "--session", f"  {latest[:3]}  "])
    assert short.exit_code == 1 and f"No session matches {latest[:3]}." in short.output


def test_task_report_scope_is_enforced(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import diag_report, ui
    from desman.chat import Chat
    from desman.core.models import Origin
    from desman.interlocutor import Command

    history = sessions.Sessions(conn)
    current = history.add(None, sessions.Role.USER, "current").session_id
    other = history.add(None, sessions.Role.USER, "other").session_id
    temporary = history.add(None, sessions.Role.USER, "temporary", temporary=True).session_id
    chat = Chat(history, session_id=current)
    spec = TaskSpec(
        goal="Example", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="Done")]
    )
    own = chat.store.create_task(spec, session_id=current)
    foreign = chat.store.create_task(spec, session_id=other)
    private = chat.store.create_task(spec, session_id=temporary)
    network = chat.store.create_task(spec, session_id=current, origin=Origin.NETWORK)
    for task in (private, network):
        with pytest.raises(ClickException, match="No task matches"):
            diag_report.build(conn, joined, "task", task)
    with pytest.raises(ClickException, match="No task matches"):
        diag_report.build(conn, joined, "task", private, temporary_session=temporary)
    signed, _ = diag_report.build(conn, joined, "chat", current)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    assert [task.id for task in protocol.unpack(signed.report).tasks] == [own]
    errors: list[str] = []
    previews: list[str] = []
    monkeypatch.setattr(ui, "error", errors.append)
    monkeypatch.setattr(
        chat, "_confirmed", lambda proposal, **_: previews.append(proposal.lines[0])
    )

    for task in (foreign, private, network, own):
        chat._command(
            Command(type="command", name="report", args={"scope": "task", "ref": task}),
            joined,
            None,
            None,
        )
    assert len(previews) == 1
    assert len(errors) == 3 and all("No task matches" in error for error in errors)


@pytest.mark.parametrize("typed", [True, False])
def test_confirmed_report_send_failure_is_journaled(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch, typed: bool
) -> None:
    from desman.chat import Chat
    from desman.interlocutor import Command

    history = sessions.Sessions(conn)
    session_id = history.add(None, sessions.Role.USER, "problem").session_id
    chat = Chat(history, session_id=session_id)
    monkeypatch.setattr(chat, "_confirmed", lambda *args, **kwargs: True)

    def fail(*args: object, **kwargs: object) -> None:
        raise ClickException("Registry unavailable")

    monkeypatch.setattr(global_cli, "send_report", fail)
    if typed:
        assert chat._slash("/report chat problem")
    else:
        chat._command(
            Command(type="command", name="report", args={"scope": "chat"}), joined, None, None
        )
    [row] = conn.execute("SELECT action, details_json FROM operator_log").fetchall()
    assert row["action"] == "operator_command"
    details = json.loads(row["details_json"])
    assert details["started"] is False
    assert details["reason"] == "ClickException"


@pytest.mark.parametrize("selection", ["current", "explicit", "latest"])
def test_typed_chat_report_from_terminal(
    conn: sqlite3.Connection,
    joined: Config,
    sent: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    current = history.add(None, sessions.Role.USER, "current chat").session_id
    latest = history.add(None, sessions.Role.USER, "latest chat").session_id
    chat = Chat(history, session_id=current)
    if selection == "latest":
        chat._terminal_open()
    monkeypatch.setattr(ui, "is_terminal_front", lambda: True)
    monkeypatch.setattr(ui, "confirm", lambda *_, **__: True)
    command = "!report chat"
    if selection == "explicit":
        command += f" --session {latest[:8]}"
    chat._terminal_command(command)
    [submission] = sent
    report = protocol.SubmitReport.model_validate(submission).signed.report
    assert isinstance(report, protocol.DiagnosticReport)
    session = protocol.unpack(report).session
    assert session is not None
    assert session.id == (current if selection == "current" else latest)


@pytest.mark.parametrize("terminal_front", [False, True])
def test_typed_chat_report_with_no_current_session(
    conn: sqlite3.Connection,
    joined: Config,
    sent: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    terminal_front: bool,
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    history.add(None, sessions.Role.USER, "previous chat")
    chat = Chat(history)
    errors: list[str] = []
    monkeypatch.setattr(ui, "is_terminal_front", lambda: terminal_front)
    monkeypatch.setattr(ui, "error", errors.append)
    monkeypatch.setattr(ui, "confirm", lambda *_, **__: pytest.fail("Unexpected report preview"))
    chat._terminal_command("!report chat")
    assert errors == ["Nothing to report in this chat yet: send a message first."]
    assert sent == []


def test_kept_task_report_from_temporary_chat_has_preview_file(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    kept = history.add(None, sessions.Role.USER, "kept").session_id
    temporary = history.add(None, sessions.Role.USER, "temporary", temporary=True).session_id
    chat = Chat(history, temporary=True)
    chat.session_id = temporary
    task = chat.store.create_task(
        TaskSpec(
            goal="Test goal",
            subtasks=[SubtaskSpec(description="private subtask text", acceptance_criteria="Done")],
        ),
        session_id=kept,
    )
    folder = db.data_dir() / "reports"
    questions: list[str] = []

    def decline(question: str, *, default: bool) -> bool:
        questions.append(question)
        [path] = folder.glob("report-*.json")
        assert "private subtask text" in path.read_text(encoding="utf-8")
        assert str(path) in question
        assert "private subtask text" not in question
        return False

    monkeypatch.setattr(ui, "confirm", decline)
    assert chat._slash(f"/report task {task}")
    assert len(questions) == 1
    assert not list(folder.glob("report-*.json"))


def test_typed_temporary_report_stays_out_of_general_terminal(
    conn: sqlite3.Connection, joined: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat

    history = sessions.Sessions(conn)
    terminal = history.terminal()
    temporary = history.add(None, sessions.Role.USER, "private first message", temporary=True)
    chat = Chat(history, temporary=True)
    chat.session_id = temporary.session_id
    monkeypatch.setattr(ui, "is_terminal_front", lambda: True)

    questions: list[str] = []

    def decline(question: str, *, default: bool) -> bool:
        questions.append(question)
        return False

    monkeypatch.setattr(ui, "confirm", decline)
    chat._terminal_command("!report chat private description")
    assert len(questions) == 1
    assert "private first message" in questions[0]
    assert not conn.execute("SELECT 1 FROM messages WHERE session_id = ?", (terminal,)).fetchall()


@pytest.mark.parametrize("scope", ["chat", "task", "standalone"])
def test_diagnostic_operator_log_is_session_scoped(
    conn: sqlite3.Connection, joined: Config, scope: str
) -> None:
    from desman import diag_report
    from desman.core import operator

    history = sessions.Sessions(conn)
    current = history.add(None, sessions.Role.USER, "current chat").session_id
    other = history.add(None, sessions.Role.USER, "other chat").session_id
    task = Store(conn).create_task(
        TaskSpec(goal="Goal", subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")]),
        session_id=None if scope == "standalone" else current,
    )
    own_details = {"command": "run", "args": {"goal": "current goal"}}
    operator.record(conn, "operator_command", own_details, session_id=current)
    operator.record(conn, "operator_command", {"args": {"goal": "other goal"}}, session_id=other)
    operator.record(conn, "operator_command", {"command": "run", "args": {"goal": "global goal"}})

    if scope == "chat":
        signed, _ = diag_report.build(conn, joined, "chat", current)
    else:
        signed, _ = diag_report.build(conn, joined, "task", task)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    rows = protocol.unpack(signed.report).operator_log
    assert [row["session_id"] for row in rows] == (
        [None] if scope == "standalone" else [current, None]
    )
    assert [row["details"] for row in rows] == (
        [{"command": "run"}] if scope == "standalone" else [own_details, {"command": "run"}]
    )
    assert all(row["action"] == "operator_command" and row["ts"] for row in rows)


def test_diagnostic_settings_only_include_names(conn: sqlite3.Connection, joined: Config) -> None:
    from desman import diag_report

    session = sessions.Sessions(conn).add(None, sessions.Role.USER, "problem").session_id
    joined.settings["UNRECOGNIZED_SETTING"] = "private value"
    signed, _ = diag_report.build(conn, joined, "chat", session)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    data = protocol.unpack(signed.report)
    assert data.config["settings"] == sorted(joined.settings)
    assert "private value" not in data.model_dump_json()


@pytest.mark.parametrize("scope", ["chat", "task"])
def test_diagnostic_confirm_rejects_corrupt_pending_payload(
    joined: Config, sent: list[dict[str, Any]], scope: str
) -> None:
    from desman import net
    from desman.global_cli import proposal_confirmation

    with db.open_db() as opened:
        if scope == "chat":
            ref = sessions.Sessions(opened).add(None, sessions.Role.USER, "problem").session_id
            args = ["report", "chat", "--session", ref]
        else:
            ref = Store(opened).create_task(
                TaskSpec(
                    goal="Goal",
                    subtasks=[SubtaskSpec(description="Work", acceptance_criteria="OK")],
                )
            )
            args = ["report", "task", ref]
    runner = CliRunner()
    shown = runner.invoke(cli, [*args, "--json"])
    assert shown.exit_code == 0, (shown.output, shown.exception)
    [pending] = (db.data_dir() / "reports").glob("pending-*.json")
    body = json.loads(pending.read_bytes())
    body["signed"]["report"]["payload"] = "invalid!"
    address = net.registry(joined)
    assert address is not None
    digest = proposal_confirmation(address, body)
    old_digest = json.loads(shown.output)["confirmation"]
    corrupt = pending.with_name(pending.name.replace(old_digest, digest, 1))
    corrupt.write_text(json.dumps(body), encoding="utf-8")
    result = runner.invoke(cli, [*args, "--confirm", digest])
    assert result.exit_code == 1
    assert "The preview changed; nothing was sent." in result.output
    assert sent == []


def test_diagnostic_omits_legacy_handover_destination(
    conn: sqlite3.Connection, joined: Config
) -> None:
    from desman import diag_report
    from desman.core import operator

    session = sessions.Sessions(conn).add(None, sessions.Role.USER, "handover").session_id
    target = "/private/home/note.txt"
    details = {"op": "place_file", "state": "applied", "path": "~/note.txt"}
    operator.record(conn, "handover_decided", {**details, "resolved": target}, session_id=session)
    signed, _ = diag_report.build(conn, joined, "chat", session)
    assert isinstance(signed.report, protocol.DiagnosticReport)
    data = protocol.unpack(signed.report)
    [entry] = data.operator_log
    assert entry["details"] == details
    assert target not in data.model_dump_json()
