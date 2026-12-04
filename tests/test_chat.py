"""Tests for chat sessions (ROADMAP C.2): the store, the migration and bare `desman`."""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from conftest import FakeClock
from desman import commands, ui
from desman.chat import Chat
from desman.cli import cli
from desman.config import ConfigManager, default_config_path
from desman.core import db
from desman.core.sessions import Kind, Role, Sessions
from helpers import make_config


@pytest.fixture
def sessions(clock: FakeClock) -> Iterator[Sessions]:
    conn = db.open_db(":memory:")
    yield Sessions(conn, clock=clock)
    conn.close()


def configured() -> None:
    ConfigManager(default_config_path()).save(make_config(language="en", configured=True))


def chat(*lines: str, args: tuple[str, ...] = ()) -> Result:
    result = CliRunner().invoke(cli, list(args), input="".join(f"{line}\n" for line in lines))
    assert result.exit_code == 0, result.output
    return result


def again(*lines: str) -> Result:
    """`desman -c`: the chat continuing the last session."""
    return chat(*lines, args=("-c",))


def stored() -> Sessions:
    return Sessions(db.open_db(db.default_db_path()))


# ── Store ────────────────────────────────────────────────────────────────────


def test_a_session_starts_with_its_first_message(sessions: Sessions, clock: FakeClock) -> None:
    assert sessions.latest() is None and sessions.recent() == []
    first = sessions.add(None, Role.USER, "hello")
    clock.advance(1)
    second = sessions.add(first.session_id, Role.DESMAN, "task started", kind=Kind.EVENT)
    assert second.session_id == first.session_id and second.seq > first.seq
    assert [(m.role, m.kind, m.text) for m in sessions.messages(first.session_id)] == [
        (Role.USER, Kind.MESSAGE, "hello"),
        (Role.DESMAN, Kind.EVENT, "task started"),
    ]
    [info] = sessions.recent()
    assert info.messages == 2 and info.opening == "hello" and info.last_at == second.at


def test_the_latest_session_is_the_one_written_to_last(
    sessions: Sessions, clock: FakeClock
) -> None:
    old = sessions.add(None, Role.USER, "old one").session_id
    clock.advance(1)
    new = sessions.add(None, Role.USER, "new one").session_id
    clock.advance(1)
    sessions.add(old, Role.USER, "back to the old one")
    assert [s.id for s in sessions.recent()] == [old, new]
    assert sessions.latest() is not None and sessions.latest().id == old  # type: ignore[union-attr]
    assert [s.id for s in sessions.recent(limit=1)] == [old]


def test_last_messages_keep_their_order(sessions: Sessions) -> None:
    session_id = sessions.add(None, Role.USER, "m0").session_id
    for i in range(1, 5):
        sessions.add(session_id, Role.USER, f"m{i}")
    assert [m.text for m in sessions.messages(session_id, last=2)] == ["m3", "m4"]


def test_messages_are_append_only(sessions: Sessions) -> None:
    message = sessions.add(None, Role.USER, "said once")
    conn = sessions.conn
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE messages SET text = 'rewritten' WHERE seq = ?", (message.seq,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM messages WHERE seq = ?", (message.seq,))
    with pytest.raises(sqlite3.IntegrityError):  # its session stays too: messages refer to it
        conn.execute("DELETE FROM sessions WHERE id = ?", (message.session_id,))


def test_a_message_names_an_existing_task(sessions: Sessions) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        sessions.add(None, Role.DESMAN, "done", kind=Kind.EVENT, task_id="no-such-task")
    assert sessions.recent() == []  # the session it would have started is not left behind


@pytest.mark.parametrize(("column", "enum"), [("role", Role), ("kind", Kind)])
def test_message_checks_match_the_enums(
    sessions: Sessions, column: str, enum: type[Role] | type[Kind]
) -> None:
    sql = sessions.conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
    ).fetchone()[0]
    match = re.search(rf"{column}\s+TEXT NOT NULL CHECK \({column} IN \(([^)]*)\)\)", sql)
    assert match is not None
    assert set(re.findall(r"'(\w+)'", match.group(1))) == {e.value for e in enum}


# ── Bare `desman` ────────────────────────────────────────────────────────────


def test_messages_are_kept_and_every_chat_starts_a_new_session() -> None:
    configured()
    first = chat("find cheap flights to Lisbon", "/exit", "never read")
    assert "New session" in first.output
    assert "no model is ready to answer" in first.output
    [info] = stored().recent()
    assert info.opening == "find cheap flights to Lisbon" and info.messages == 1

    second = chat("and back on Sunday")
    assert "New session" in second.output and "Continuing the session" not in second.output
    assert "find cheap flights" not in second.output
    assert [s.opening for s in stored().recent()] == [
        "and back on Sunday",
        "find cheap flights to Lisbon",
    ]


def test_c_continues_the_last_session() -> None:
    configured()
    chat("find cheap flights to Lisbon")
    result = again("and back on Sunday")
    assert "Continuing the session" in result.output
    assert "You › find cheap flights to Lisbon" in result.output
    [info] = stored().recent()
    assert info.messages == 2


def test_new_starts_a_session_with_the_next_message() -> None:
    configured()
    chat("first")
    result = again("/new", "/new", "second")
    assert "New session: it starts with your next message" in result.output
    assert "This session is new already" in result.output
    assert [s.opening for s in stored().recent()] == ["second", "first"]


def test_leaving_without_writing_leaves_no_session() -> None:
    configured()
    chat("/new", "/help", "", "   ")
    assert stored().recent() == []


def test_sessions_switches_to_the_chosen_one() -> None:
    configured()
    chat("about flights")
    chat("about trains")
    # Listed newest first: 1 is "about trains" (current), 2 is "about flights".
    result = again("/sessions", "2", "more on flights")
    assert "Which session?" in result.output and "current" in result.output
    assert "Switched to the session" in result.output
    assert "You › about flights" in result.output
    flights, trains = stored().recent()  # the one written to last comes first
    assert flights.opening == "about flights" and flights.messages == 2
    assert trains.messages == 1


def test_sessions_without_any_and_leaving_the_window() -> None:
    configured()
    assert "No sessions yet" in chat("/sessions").output
    chat("hello")
    result = chat("/sessions")  # input ends inside the window: the chat just ends
    assert "Which session?" in result.output


def test_help_and_unknown_commands() -> None:
    configured()
    result = chat("/help", "/frobnicate", "/EXIT")
    for command in ("/help", "/new", "/sessions", "/exit"):
        assert command in result.output
    assert "“frobnicate” is not a command." in result.output
    assert stored().recent() == []  # a command is not a message


def test_subcommands_and_help_do_not_open_the_chat() -> None:
    configured()
    result = CliRunner().invoke(cli, ["--help"], input="hello\n")
    assert result.exit_code == 0 and "Usage" in result.output
    assert "New session" not in result.output
    assert not db.default_db_path().exists()


def test_a_message_is_kept_as_typed() -> None:
    configured()
    chat("    return answer  ")
    [info] = stored().recent()
    assert info.opening == "    return answer  "


def test_every_session_stays_reachable_page_by_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("desman.chat.LISTED_SESSIONS", 2)
    configured()
    chat("oldest", "/new", "middle", "/new", "newest")
    # Page 1: newest (current), middle, "earlier sessions…" (3); page 2: oldest (1).
    result = again("/sessions", "3", "1", "back to the oldest")
    assert "earlier sessions…" in result.output
    assert "Switched to the session" in result.output
    assert [s.opening for s in stored().recent()] == ["oldest", "newest", "middle"]
    assert [s.opening for s in stored().recent(limit=1, offset=2)] == ["middle"]


# ── Suggestions for the chat's commands ──────────────────────────────────────

SLASH = {"/help": "list", "/new": "new", "/sessions": "earlier", "/exit": "leave"}


@pytest.mark.parametrize(
    ("typed", "names"),
    [
        ("/", ["/exit", "/help", "/new", "/sessions"]),
        ("/s", ["/sessions"]),
        ("/E", ["/exit"]),
        ("/x", []),
        ("/sessions now", []),  # a space: the name is done
        ("hello /", []),  # a message, not a command
        ("", []),
    ],
)
def test_slash_suggests_the_commands_a_line_may_become(typed: str, names: list[str]) -> None:
    assert [name for name, _ in ui.slash_matches(typed, SLASH)] == names


def test_the_completer_replaces_what_was_typed_and_says_what_a_command_does() -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    found = list(ui._completer(SLASH).get_completions(Document("/se"), CompleteEvent()))
    assert [(c.text, c.start_position, c.display_meta_text) for c in found] == [
        ("/sessions", -3, "earlier")
    ]


def test_the_chat_offers_its_own_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    configured()
    offered: list[list[str]] = []

    def line(commands: dict[str, str] | None = None) -> None:
        offered.append(list(commands or {}))
        return None  # the person leaves

    monkeypatch.setattr(ui, "line", line)
    Chat(stored()).run()
    from desman.chat import _commands

    assert offered == [list({**_commands(), **commands.completions()})]


# ── Naming and deleting sessions ─────────────────────────────────────────────


def test_a_session_is_renamed_and_named_back(sessions: Sessions) -> None:
    first = sessions.add(None, Role.USER, "find flights to Oslo").session_id
    sessions.rename(first, "  Trip   to Oslo ")
    named = sessions.get(first)
    assert named is not None and (named.title, named.name) == ("Trip to Oslo", "Trip to Oslo")
    sessions.rename(first, "x" * 500)
    assert len(sessions.get(first).title or "") == 80  # type: ignore[union-attr]
    sessions.rename(first, None)
    back = sessions.get(first)
    assert back is not None and (back.title, back.name) == (None, "find flights to Oslo")


def test_a_deleted_session_leaves_the_lists_but_keeps_its_messages(sessions: Sessions) -> None:
    kept = sessions.add(None, Role.USER, "keep me").session_id
    gone = sessions.add(None, Role.USER, "forget me").session_id
    sessions.delete(gone)
    assert [s.id for s in sessions.recent()] == [kept]
    assert sessions.latest() is not None and sessions.latest().id == kept  # type: ignore[union-attr]
    assert sessions.get(gone) is None
    assert [m.text for m in sessions.messages(gone)] == ["forget me"]


def operator_log() -> list[tuple[str, dict[str, object]]]:
    from desman.core import operator

    conn = db.open_db(db.default_db_path())
    try:
        return [(e.action, e.details) for e in operator.entries(conn)]
    finally:
        conn.close()


def test_rename_names_the_session_in_the_list() -> None:
    configured()
    chat("find flights to Oslo", "/rename Trip to Oslo")
    [session] = stored().recent()
    assert session.title == "Trip to Oslo"
    listed = again("/sessions")
    [row] = [line for line in listed.output.splitlines() if "· current" in line]
    assert "Trip to Oslo" in row and "find flights" not in row
    assert operator_log() == [("operator_session_renamed", {"title": "Trip to Oslo"})]


def test_rename_without_a_name_asks_for_one_and_dash_names_it_back() -> None:
    configured()
    result = chat("find flights to Oslo", "/rename", "Oslo")
    assert "Name of this session" in result.output
    assert stored().recent()[0].title == "Oslo"
    again("/rename -")
    assert stored().recent()[0].title is None


def test_a_key_never_becomes_a_session_name() -> None:
    configured()
    key = "gsk_" + "Abc123" * 8
    result = chat("hello", f"/rename my {key}")
    assert "looked like an API key" in result.output
    title = stored().recent()[0].title or ""
    assert key not in title and key not in str(operator_log())


def test_nothing_to_rename_or_delete_before_the_first_message() -> None:
    configured()
    result = chat("/rename Nothing", "/delete")
    assert result.output.count("nothing to it yet") == 2
    assert operator_log() == []


def test_delete_asks_then_the_chat_starts_afresh() -> None:
    configured()
    chat("find flights to Oslo")
    declined = again("/delete", "n")
    assert "Its messages stay in the database" in declined.output
    assert "Nothing changed." in declined.output and len(stored().recent()) == 1
    deleted = again("/delete", "y", "something else")
    assert "Session deleted." in deleted.output
    [left] = stored().recent()
    assert left.opening == "something else"
    assert [action for action, _ in operator_log()] == ["operator_session_deleted"]
    # The deleted session is never continued, and its messages are still there.
    continued = again()
    assert "find flights" not in continued.output
    conn = db.open_db(db.default_db_path())
    assert (
        conn.execute("SELECT COUNT(*) FROM messages WHERE text LIKE 'find flights%'").fetchone()[0]
        == 1
    )
    conn.close()


# ── Temporary chats (C.11) ───────────────────────────────────────────────────


def temporary(*lines: str) -> Result:
    """`desman -t`."""
    return chat(*lines, args=("-t",))


def texts() -> list[str]:
    conn = db.open_db(db.default_db_path())
    try:
        return [r[0] for r in conn.execute("SELECT text FROM messages ORDER BY seq")]
    finally:
        conn.close()


def test_a_temporary_chat_is_erased_when_it_ends_and_never_listed() -> None:
    configured()
    chat("a kept one")
    result = temporary("a secret plan", "/help")
    assert "Temporary chat" in result.output
    assert texts() == ["a kept one"]  # its messages are gone, the kept session's stay
    assert [s.opening for s in stored().recent()] == ["a kept one"]
    assert "a secret plan" not in again().output  # `-c` continues the kept one
    conn = db.open_db(db.default_db_path())
    [row] = conn.execute("SELECT temporary, owner FROM sessions WHERE temporary = 1")
    assert row["owner"]  # the row stays: tasks and calls of the chat may name it
    conn.close()


def test_a_temporary_chat_has_no_commands_about_kept_sessions() -> None:
    configured()
    result = temporary("/help", "hello", "/sessions", "/rename X", "/compact", "/delete")
    for name in ("/sessions", "/rename", "/compact", "/delete"):
        assert f"{name} is not available in a temporary chat" in result.output
    assert "start a normal session" in result.output
    assert texts() == []


def test_new_in_a_temporary_chat_erases_the_one_before(sessions: Sessions) -> None:
    lines = iter(["first secret", "/new", "second secret"])
    chat_ = Chat(sessions, read=lambda: next(lines, None), temporary=True)
    seen: list[list[str]] = []
    erase = sessions.erase

    def watched(session_id: str) -> None:
        seen.append([m.text for m in sessions.messages(session_id)])
        erase(session_id)

    sessions.erase = watched  # type: ignore[method-assign]
    chat_.run()
    assert seen == [["first secret"]]  # /new switches to a normal, kept session
    assert [m.text for m in sessions.messages(chat_.session_id or "")] == ["second secret"]


def test_what_a_crashed_temporary_chat_left_is_erased_by_the_next_chat(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from desman.core import sessions as sessions_module

    dead = f"{socket.gethostname()}:{2**22 + 12345}"  # above any pid_max: no such process
    monkeypatch.setattr(sessions_module, "current_owner", lambda: dead)
    left = sessions.add(None, Role.USER, "left behind", temporary=True).session_id
    monkeypatch.setattr(sessions_module, "current_owner", lambda: "elsewhere:1")
    alive = sessions.add(None, Role.USER, "another machine's", temporary=True).session_id
    assert sessions.sweep() == 1
    assert sessions.messages(left) == [] and len(sessions.messages(alive)) == 1


def test_only_a_temporary_session_s_messages_may_be_erased(sessions: Sessions) -> None:
    kept = sessions.add(None, Role.USER, "kept").session_id
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        sessions.erase(kept)
    with pytest.raises(sqlite3.IntegrityError, match="temporary from its start"):
        sessions.conn.execute(
            "UPDATE sessions SET temporary = 1, owner = 'x:1' WHERE id = ?", (kept,)
        )
    with pytest.raises(sqlite3.IntegrityError):  # a temporary session always has its owner
        sessions.conn.execute("INSERT INTO sessions (id, temporary) VALUES ('t', 1)")
    assert [m.text for m in sessions.messages(kept)] == ["kept"]


def test_a_temporary_chat_keeps_no_profile_and_no_cached_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman import runs
    from desman.llm.fake import FakeLLM

    llm = FakeLLM().on("Chat turn", '{"type": "reply", "text": "Hi!", "profile": [{"add": "x"}]}')
    asked: list[bool] = []

    def models(config: object, conn: object, **kwargs: object) -> runs.Models:
        asked.append(bool(kwargs.get("cache", True)))
        return runs.Models(llm, None)

    monkeypatch.setattr(runs, "models", models)
    config = make_config(language="en", configured=True)
    config.personalize = True
    ConfigManager(default_config_path()).save(config)
    assert "Hi!" in temporary("hello").output
    assert asked == [False]
    [request] = llm.calls
    assert '"profile"' not in request.prompt  # the model was told nothing of the notes
    conn = db.open_db(db.default_db_path())
    assert conn.execute("SELECT COUNT(*) FROM personal_nodes").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize(
    "args", [["-t", "list"], ["-c", "status", "x"], ["-c", "-t"]], ids=" ".join
)
def test_c_and_t_are_for_the_chat_alone(args: list[str]) -> None:
    configured()
    result = CliRunner().invoke(cli, args, input="hello\n")
    assert result.exit_code == 2 and "-c" in result.output
    assert not db.default_db_path().exists() or texts() == []


def test_a_temporary_chat_s_command_is_journaled_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman import runs
    from desman.llm.fake import FakeLLM

    turn = '{"type": "command", "name": "run", "args": {"goal": "plan my secret trip"}}'
    llm = FakeLLM().on("Chat turn", turn)
    monkeypatch.setattr(runs, "models", lambda config, conn, **_: runs.Models(llm, None))
    configured()
    temporary("run it", "n")
    assert operator_log() == [
        ("operator_declined", {"command": "run", "args_given": ["goal"], "temporary": True})
    ]
    conn = db.open_db(db.default_db_path())
    dumped = "\n".join(conn.iterdump())
    conn.close()
    assert "secret trip" not in dumped and "run it" not in dumped  # nowhere in the database


@pytest.mark.parametrize("temporary", [False, True])
def test_gui_handoff_follows_chat_cleanup(
    temporary: bool, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    from desman import runs
    from desman.gui import app
    from desman.llm.fake import FakeLLM

    configured()
    fake = FakeLLM().on("Chat turn", '{"type": "reply", "text": "Hello!"}')
    monkeypatch.setattr(runs, "models", lambda *args, **kwargs: runs.Models(fake, None))
    calls: list[str | None] = []

    def start(
        resume: bool, temp: bool, port: int, browser: bool, *, session_id: str | None = None
    ) -> None:
        assert (resume, temp, port, browser) == (False, False, 0, True)
        with db.open_db() as conn:
            sessions = Sessions(conn, clock=clock)
            if temporary:
                assert session_id is None
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM messages JOIN sessions ON session_id = sessions.id WHERE temporary = 1"
                    ).fetchone()[0]
                    == 0
                )
            else:
                assert session_id is not None
                assert sessions.messages(session_id)[0].text == "hello"
        calls.append(session_id)

    monkeypatch.setattr(app, "run", start)
    result = chat("hello", "/terminal", "/gui", "unread", args=("-t",) if temporary else ())
    assert len(calls) == 1
    assert "Opening the page in your browser." in result.output
    assert "unread" not in result.output
    assert len(fake.calls) == 1


@pytest.mark.parametrize("permission_denied", [False, True], ids=["port-busy", "permission-denied"])
def test_gui_start_failure_returns_to_the_same_chat(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, permission_denied: bool
) -> None:
    from desman.gui import app

    configured()
    with db.open_db() as conn:
        sessions = Sessions(conn, clock=clock)
        session_id = sessions.add(None, Role.USER, "kept chat").session_id

    def start(*args: object, **kwargs: object) -> None:
        assert kwargs["session_id"] == session_id
        if permission_denied:
            raise PermissionError("Permission denied")
        raise app.ServerStartError("Port is busy.")

    monkeypatch.setattr(app, "run", start)
    result = again("/gui", "/rename Continued", "/exit")
    message = "Permission denied" if permission_denied else "Port is busy"
    assert f"The page could not start: {message}." in result.output
    assert "--port" not in result.output
    assert stored().get(session_id).title == "Continued"  # type: ignore[union-attr]


@pytest.mark.parametrize("turn_type", ["reply", "clarify"])
def test_reply_hints_change_only_on_display(
    monkeypatch: pytest.MonkeyPatch, turn_type: str
) -> None:
    import json

    from desman import runs
    from desman.llm.fake import FakeLLM

    configured()
    reply = "See `desman list`.\n```sh\ndesman list\n```"
    field = "question" if turn_type == "clarify" else "text"
    answer = json.dumps({"type": turn_type, field: reply})
    fake = FakeLLM().on("Chat turn", answer, answer)
    monkeypatch.setattr(runs, "models", lambda *args, **kwargs: runs.Models(fake, None))

    result = chat("What can I run?", "/exit")
    assert "\n\nDESMAN ›\nSee `/list`." in result.output
    assert "\ndesman list\n" in result.output
    with db.open_db() as conn:
        sessions = Sessions(conn)
        session = sessions.latest()
        assert session is not None
        assert sessions.history(session.id).messages[-1].text == reply

    replay = again("/exit")
    assert "You › What can I run?\n\nDESMAN ›\nSee `/list`." in replay.output
    assert "\ndesman list\n" in replay.output


def test_adding_paid_key_in_chat_points_to_role_selection() -> None:
    configured()
    result = chat("/keys add openai", "sk-example-paid", "/exit")
    assert "choose its model and key under Models and keys for roles in `/config`" in " ".join(
        result.output.split()
    )
    assert "--provider" not in result.output


def test_chat_global_update_looks_for_signed_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    from desman import applying

    fetched: list[Path] = []

    def no_origin(repo: Path) -> None:
        fetched.append(repo)
        raise applying.ApplyError("Could not fetch release tags from git origin.")

    monkeypatch.setattr(applying, "_fetch_release_tags", no_origin)
    # Whatever the real checkout is on (a release CI build is a detached tag).
    monkeypatch.setattr(applying, "checkout", lambda repo: (Path("."), "0" * 40, "main"))
    configured()
    result = chat("/global update", "/exit")
    assert fetched  # with desman-global off, the tags are looked up in git
    assert "Could not fetch release tags from git origin." in " ".join(result.output.split())
    assert "desman worker" not in result.output


def test_piped_eof_declines_confirmation_and_exits_temporary_chat() -> None:
    configured()
    script = """
from desman import runs
from desman.cli import cli
from desman.interlocutor import CHAT
from desman.llm.fake import FakeLLM

model = FakeLLM().on(
    CHAT, '{"type":"command","name":"language","args":{"code":"ru"}}'
)
runs.models = lambda *a, **k: runs.Models(model, None)
cli(["-t"])
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        input="switch to Russian\n",
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("(Y/N)") == 1
    assert not result.stderr
    assert ConfigManager(default_config_path()).load().language == "en"
    conn = db.open_db()
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM messages JOIN sessions ON session_id = sessions.id WHERE temporary = 1"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_chat_thinking_wraps_model_call_and_ends_before_reply(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from desman import runs
    from desman.core.store import Clock
    from desman.llm.base import Request
    from desman.llm.fake import FakeLLM

    configured()
    events: list[str] = []

    @contextmanager
    def thinking(clock: Clock) -> Iterator[None]:
        assert clock is sessions.clock
        events.append("start")
        try:
            yield
        finally:
            events.append("stop")

    def reply(_request: Request) -> str:
        assert events == ["start"]
        events.append("model")
        return '{"type": "reply", "text": "Done"}'

    fake = FakeLLM().on("Chat turn", reply)
    monkeypatch.setattr(runs, "models", lambda *args, **kwargs: runs.Models(fake, None))
    monkeypatch.setattr(ui, "thinking", thinking)
    conversation = Chat(sessions)
    monkeypatch.setattr(conversation, "_say", lambda text: events.append(text))
    conversation._message("Hello")
    assert events == ["start", "model", "stop", "Done"]


@pytest.mark.parametrize(
    ("flags", "answer", "expected", "person_master"),
    [
        ({"runs_code": True}, False, "Code will be run for this task.", False),
        ({"runs_code": True}, True, "Code will be run for this task.", False),
        ({"master": True}, False, "One master model does the whole task: groq/test-model", False),
        ({"master": True}, True, "One master model does the whole task: groq/test-model", False),
        ({}, True, None, False),
        ({}, True, None, True),
    ],
)
def test_model_task_consent(
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    flags: dict[str, bool],
    answer: bool,
    expected: str | None,
    person_master: bool,
) -> None:
    import json

    from desman import providers, runs
    from desman.interlocutor import CHAT
    from desman.llm.fake import FakeLLM
    from desman.llm.router import Choice
    from desman.planner import PLAN

    configured()
    goal = "Goal\n" + "long " * 100 + "[bold]ending[/bold]"
    llm = (
        FakeLLM()
        .on(
            CHAT,
            json.dumps({"type": "task", "title": "[bold]Title[/bold]", "goal": goal, **flags}),
        )
        .on(PLAN, '{"subtasks":[{"id":"one","description":"Goal","acceptance_criteria":"Done"}]}')
    )
    choice = Choice(providers.find("groq"), "test-model")
    monkeypatch.setattr(
        runs,
        "models",
        lambda *_args, **_kwargs: runs.Models(llm, None, master=(llm, None), master_choice=choice),
    )
    windows: list[str] = []

    def confirm(question: str, *, default: bool) -> bool:
        assert not default
        windows.append(question)
        return answer

    monkeypatch.setattr(ui, "confirm", confirm)
    context = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    if person_master:
        context._slash("/master on")
    context._message("Please help")
    if expected is None:
        assert not windows
    else:
        [shown] = windows
        lines = shown.splitlines()
        assert lines[0] == expected
        assert lines[1] == "Title: [bold]Title[/bold]"
        preview = "\n".join(commands.task_preview("[bold]Title[/bold]", goal))
        assert shown.endswith(f"{preview}\nStart this task?")
    tasks = sessions.conn.execute("SELECT id FROM tasks").fetchall()
    if answer:
        [row] = tasks
        [subtask] = context.store.list_subtasks(row["id"])
        assert subtask.master == (person_master or flags.get("master", False))
        assert subtask.runs_code == flags.get("runs_code", False)
        if expected is not None:
            [journal] = sessions.conn.execute("SELECT action FROM operator_log").fetchall()
            assert journal["action"] == "operator_command"
    else:
        assert not tasks
        assert context.session_id is not None
        assert any(
            m.kind is Kind.EVENT and "Nothing started." in m.text
            for m in sessions.messages(context.session_id)
        )
        [journal] = sessions.conn.execute("SELECT action FROM operator_log").fetchall()
        assert journal["action"] == "operator_declined"


@pytest.mark.parametrize(
    "failure",
    ["command guard", "task guard", "typed guard", "plain guard", "master", "copy", "task copy"],
)
def test_failed_confirmed_start_is_journaled_and_shared(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, failure: str
) -> None:
    import json

    import click

    from desman import providers, runs, task_files
    from desman.interlocutor import CHAT
    from desman.llm.fake import FakeLLM
    from desman.llm.router import Choice
    from desman.planner import PLAN

    configured()
    args = {
        "title": "Title",
        "goal": "Goal",
        "runs_code": failure != "plain guard",
        "master": failure == "master",
    }
    turn: dict[str, object] = (
        {"type": "task", **args}
        if failure in ("task guard", "plain guard", "task copy")
        else {"type": "command", "name": "run", "args": args}
    )
    llm = (
        FakeLLM()
        .on(CHAT, json.dumps(turn))
        .on(PLAN, '{"subtasks":[{"id":"one","description":"Goal","acceptance_criteria":"Done"}]}')
    )
    choice = Choice(providers.find("groq"), "test-model")
    monkeypatch.setattr(
        runs, "models", lambda *_args, **_kwargs: runs.Models(llm, None, choice=choice)
    )
    reason = "The test stopped the start."
    confirmed = False
    guard_checks = 0

    def confirm(question: str, *, default: bool) -> bool:
        nonlocal confirmed
        assert not default
        assert guard_checks == 1
        confirmed = True
        return True

    def guard(*_args: object) -> None:
        nonlocal guard_checks
        guard_checks += 1
        if failure in ("typed guard", "plain guard") or (confirmed and failure.endswith("guard")):
            raise click.ClickException(reason)

    def unexpected_access(*_args: object, **_kwargs: object) -> None:
        pytest.fail("access was built before checking the guard")

    def cannot_copy(*_args: object, **_kwargs: object) -> str:
        raise OSError(reason)

    monkeypatch.setattr(ui, "confirm", confirm)
    monkeypatch.setattr(runs, "guard", guard)
    if failure.endswith("guard"):
        monkeypatch.setattr(runs, "executor_access", unexpected_access)
    context = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    if failure in ("copy", "task copy"):
        context.attach_file(task_files.Given("input.txt", "input", 5, "input.txt"))
        monkeypatch.setattr(task_files, "place", cannot_copy)
    if failure == "typed guard":
        context.session_id = sessions.add(None, Role.USER, "Please help").session_id
        context._typed("run Goal")
    else:
        context._message("Please help")
    assert confirmed == (failure not in ("typed guard", "plain guard"))
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    journal = sessions.conn.execute("SELECT action, details_json FROM operator_log").fetchall()
    if failure == "plain guard":
        assert not journal
    else:
        [decision] = journal
        assert decision["action"] == "operator_command"
        details = json.loads(decision["details_json"])
        assert details["started"] is False
        assert details["reason"] == {
            "master": "master_unavailable",
            "copy": "OSError",
            "task copy": "OSError",
        }.get(failure, "ClickException")
        assert details.get("typed", False) == (failure == "typed guard")
    assert context.session_id is not None
    wording = (
        "The task was not started:"
        if failure in ("task guard", "plain guard", "task copy")
        else "/run did not run:"
    )
    if failure == "master":
        reason = "No model ready for a master module."
    [event] = [
        message.text
        for message in sessions.messages(context.session_id)
        if message.kind is Kind.EVENT and wording in message.text and reason in message.text
    ]
    if failure == "task copy":
        assert event.count("task was not started") == 1


@pytest.mark.parametrize("via_command", [False, True])
@pytest.mark.parametrize("interruption", ["sqlite", "work sqlite", "work interrupt"])
def test_consent_is_journaled_if_start_raises(
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    interruption: str,
    via_command: bool,
) -> None:
    import json
    import sqlite3

    from desman import runs
    from desman.core.store import Store
    from desman.interlocutor import CHAT
    from desman.llm.fake import FakeLLM
    from desman.planner import PLAN

    configured()
    args = {"title": "Title", "goal": "Goal", "runs_code": True}
    turn = (
        {"type": "command", "name": "run", "args": args}
        if via_command
        else {"type": "task", **args}
    )
    llm = (
        FakeLLM()
        .on(CHAT, json.dumps(turn))
        .on(PLAN, '{"subtasks":[{"id":"one","description":"Goal","acceptance_criteria":"Done"}]}')
    )
    monkeypatch.setattr(runs, "models", lambda *_args, **_kwargs: runs.Models(llm, None))
    monkeypatch.setattr(ui, "confirm", lambda *_args, **_kwargs: True)
    error = KeyboardInterrupt if interruption == "work interrupt" else sqlite3.OperationalError

    def stop(*_args: object, **_kwargs: object) -> None:
        raise error()

    started = interruption.startswith("work")
    if started:
        monkeypatch.setattr(Chat, "_work", stop)
    else:
        monkeypatch.setattr(Store, "create_task", stop)

    with pytest.raises(error):
        Chat(sessions, sleep=clock.sleep)._message("Please help")

    assert bool(sessions.conn.execute("SELECT id FROM tasks").fetchall()) == started
    [journal] = sessions.conn.execute("SELECT action, details_json FROM operator_log").fetchall()
    assert journal["action"] == "operator_command"
    details = json.loads(journal["details_json"])
    if started:
        assert "started" not in details and "reason" not in details
    else:
        assert details["started"] is False and details["reason"] == error.__name__


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("plain", ["https://example.org/read"]),
        ("model-command", ["https://example.org/read"]),
        ("model-command-fetch-off", []),
        ("typed", ["https://example.org/read", "https://example.org/model"]),
        ("accept", ["https://example.org/read"]),
        ("decline", []),
    ],
)
def test_chat_prefetch_uses_written_or_explicitly_run_urls(
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    mode: str,
    expected: list[str],
) -> None:
    import json

    from desman import runs
    from desman.config import Permissions, open_config
    from desman.core.web import Web
    from desman.interlocutor import CHAT
    from desman.llm.fake import FakeLLM
    from desman.planner import PLAN

    permissions = Permissions(network_access=mode != "model-command-fetch-off")
    open_config().save(make_config(configured=True, permissions=permissions))
    goal = "Read https://example.org/read and https://example.org/model"
    turn: dict[str, object]
    if mode.startswith("model-command"):
        turn = {
            "type": "command",
            "name": "run",
            "args": {"title": "Read links", "goal": goal, "runs_code": True},
        }
    else:
        turn = {
            "type": "task",
            "title": "Read links",
            "goal": goal,
            "runs_code": mode in ("accept", "decline"),
        }
    llm = (
        FakeLLM()
        .on(CHAT, json.dumps(turn))
        .on(PLAN, '{"subtasks":[{"id":"one","description":"Read","acceptance_criteria":"Done"}]}')
    )
    monkeypatch.setattr(runs, "models", lambda *_args, **_kwargs: runs.Models(llm, None))
    requests: list[str] = []

    from unittest.mock import Mock

    access = Mock(wraps=runs.executor_access)
    monkeypatch.setattr(runs, "executor_access", access)

    def page(self: Web, url: str) -> dict[str, str]:
        requests.append(url)
        return {"url": url, "text": "Short document"}

    def confirm(question: str, *, default: bool) -> bool:
        assert not default
        assert not requests
        assert access.call_count == 0
        assert ("Fetch before starting: https://example.org/read" in question) == (
            mode != "model-command-fetch-off"
        )
        assert "Fetch before starting: https://example.org/model" not in question
        return mode != "decline"

    monkeypatch.setattr(Web, "page", page)
    monkeypatch.setattr(ui, "confirm", confirm)
    context = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    context.session_id = sessions.add(
        None,
        Role.USER,
        "Please help with https://example.org/read and https://example.org/model-longer",
    ).session_id
    if mode == "typed":
        context._typed(f'run --runs-code "{goal}"')
        [row] = sessions.conn.execute("SELECT id FROM tasks").fetchall()
        [subtask] = context.store.list_subtasks(row["id"])
        assert subtask.runs_code
    else:
        context._message("Please read that.")
    assert requests == expected
    assert access.call_count == (0 if mode == "decline" else 1)


def test_typed_permission_grant_runs_immediately(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured()

    def unexpected_confirmation(*_args: object, **_kwargs: object) -> bool:
        pytest.fail("A typed grant should run immediately.")

    monkeypatch.setattr(ui, "confirm", unexpected_confirmation)
    Chat(sessions)._typed("permissions --grant shell_execution")
    assert ConfigManager(default_config_path()).load().permissions.shell_execution


def test_model_run_window_shows_code_before_full_goal(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rich.text import Text

    from desman.config import open_config
    from desman.core.store import Store

    goal = "First line\n" + "long " * 100 + "[bold]ending[/bold]"
    context = commands.Context(
        Store(sessions.conn), open_config(), start_task=lambda *_: None, resume_task=lambda _: False
    )
    entry = commands.find("run")
    assert entry is not None
    proposal = entry.handler(
        context, commands.RunArgs(goal=goal, title="Line\nbreak", runs_code=True)
    )
    assert isinstance(proposal, commands.Proposal)
    warning, title, *preview = proposal.lines
    assert warning == "The work must run code."
    assert title == "Title: Line break"
    assert preview == commands.task_preview("Line break", goal)[1:]
    assert preview[0] == "Goal: First line"
    assert preview[-1].endswith("[bold]ending[/bold]") and len(preview) > 2
    shown: list[Text] = []
    monkeypatch.setattr(ui, "out", shown.append)
    monkeypatch.setattr(ui, "section", lambda _: None)
    monkeypatch.setattr(ui, "confirm", lambda *_args, **_kwargs: True)
    assert Chat(sessions)._confirmed(proposal)
    assert [line.plain for line in shown] == ["  " + line for line in proposal.lines]
    assert all(not line.spans for line in shown)
