"""A change to DESMAN's own code asked in the chat (ROADMAP SC.3, ADR 0025 §3): the window built
by code (what changes, from which commit, which models), the task on a copy, and what code says
after the retelling (the checks on the copy, the proposal and how to evaluate and apply it)."""

# ruff: noqa: F811  (the fixture of test_selfcode, imported, is the tests' argument)

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import FakeClock
from desman import commands, providers, runs, selfcode, ui
from desman.chat import Chat
from desman.config import ConfigManager, default_config_path
from desman.core import db
from desman.core.sessions import Kind, Role, Sessions
from desman.core.states import TaskStatus
from desman.core.store import Store
from desman.core.workspace import workspace_root_for
from desman.interlocutor import CHAT, RETELL, Interlocutor
from desman.llm.fake import FakeLLM
from desman.llm.router import Choice
from helpers import make_config
from test_selfcode import _git, _run, repo  # noqa: F401

GOAL = "Make the greeting say Hi instead of Hello"
GREET = 'def greet(name: str) -> str:\n    return f"Hi, {name}"\n'


@pytest.fixture
def sessions(clock: FakeClock) -> Sessions:
    conn = db.open_db(db.default_db_path())
    return Sessions(conn, clock=clock)


@pytest.fixture(autouse=True)
def checks_run_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """DESMAN's checks need Linux with bubblewrap; the chat's part is tested anywhere."""
    import desman.chat

    monkeypatch.setattr(desman.chat, "self_checks_unavailable", lambda _sandbox: None)


def configured() -> None:
    ConfigManager(default_config_path()).save(make_config(language="en", configured=True))


def asking(
    llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
    *,
    master: bool = True,
    kinds: dict[Any, Any] | None = None,
) -> None:
    choice = Choice(providers.find("groq"), "free-model")
    strong = Choice(providers.find("groq"), "strong-model")
    llm.choices = [choice]  # type: ignore[attr-defined]  # as a router's lineup has
    monkeypatch.setattr(
        runs,
        "models",
        lambda *_args, **_kwargs: runs.Models(
            llm,
            None,
            choice=choice,
            master=(llm, None) if master else None,
            master_choice=strong if master else None,
            no_master=None if master else "no model qualifies",
            kinds=kinds or {},
        ),
    )


def the_turn(**flags: Any) -> FakeLLM:
    turn = {"type": "task", "title": "Greeting", "goal": GOAL, "self_change": True, **flags}
    return FakeLLM().on(CHAT, json.dumps(turn))


def window(monkeypatch: pytest.MonkeyPatch, answer: str) -> list[tuple[str, list[Any]]]:
    shown: list[tuple[str, list[Any]]] = []

    def select(question: str, items: Sequence[ui.Choice | ui.Heading], default: Any = None) -> Any:
        assert default == "cancel"  # Enter alone starts nothing
        shown.append((question, [i.value for i in items if isinstance(i, ui.Choice)]))
        return answer

    monkeypatch.setattr(ui, "select", select)
    monkeypatch.setattr(ui, "confirm", lambda *a, **k: pytest.fail("not a yes/no window"))
    return shown


@pytest.mark.parametrize("answer", ["free", "master"])
def test_the_interlocutor_s_self_change_starts_after_the_person_s_choice(
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    repo: Path,
    answer: str,
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch)
    shown = window(monkeypatch, answer)
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")

    [(question, values)] = shown
    base = selfcode.head(repo)
    lines = question.splitlines()
    assert lines[0] == commands.self_change_line()
    assert lines[1] == f"From commit {base[:12]}."
    assert lines[2] == "Code will be run for this task."
    models = [line for line in lines if "models do the work" in line or "master model" in line]
    assert models == [
        "The usual models do the work, first groq/free-model.",
        "Or one master model does it whole: groq/strong-model",
    ]
    permission = any("shell_execution" in line for line in lines)
    config = ConfigManager(default_config_path()).load()
    assert permission == (not config.permissions.shell_execution)
    assert "\n".join(commands.task_preview("Greeting", GOAL)) in question
    assert lines[-1] == "Start this change of DESMAN?"
    assert values == ["free", "master", "cancel"]

    [row] = sessions.conn.execute("SELECT id, self_base, goal FROM tasks").fetchall()
    assert row["self_base"] == base and row["goal"] == GOAL  # the proposal's summary
    [subtask] = chat.store.list_subtasks(row["id"])
    assert subtask.master == (answer == "master")
    assert GOAL in subtask.description
    root = workspace_root_for(sessions.conn)
    copy = root / row["id"] / selfcode.FOLDER
    assert (copy / "src/desman/greet.py").is_file() and not (copy / ".git").exists()
    assert [p.name for p in root.iterdir()] == [row["id"]]  # the staging folder is gone
    [journal] = sessions.conn.execute("SELECT action, details_json FROM operator_log").fetchall()
    assert journal["action"] == "operator_command"
    args = json.loads(journal["details_json"])["args"]
    assert args["self_change"] is True and args["master"] == (answer == "master")
    assert chat.session_id is not None
    events = [m.text for m in sessions.messages(chat.session_id) if m.kind is Kind.EVENT]
    assert any("a change to DESMAN's own code" in text for text in events)
    assert any(f"a copy of DESMAN at {base[:12]}" in text for text in events)


def test_the_window_names_the_code_lineup_s_first_model(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    from desman.core.models import Kind as WorkKind

    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    coder = FakeLLM()
    coder.choices = [Choice(providers.find("groq"), "coder-model")]  # type: ignore[attr-defined]
    asking(the_turn(), monkeypatch, kinds={WorkKind.CODE: (coder, None)})
    shown = window(monkeypatch, "cancel")
    Chat(sessions, background_tasks=True, sleep=clock.sleep)._message("Fix it in DESMAN")
    [(question, _)] = shown
    assert "The usual models do the work, first groq/coder-model." in question.splitlines()


def test_where_the_checks_cannot_run_nothing_starts(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    import desman.chat

    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    monkeypatch.setattr(desman.chat, "self_checks_unavailable", lambda _sandbox: "win32")
    asking(the_turn(), monkeypatch)
    shown = window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    assert not shown
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    assert chat.session_id is not None
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert any("only on Linux with bubblewrap" in text and "win32" in text for text in said)


def test_cancelling_the_window_starts_nothing(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch, master=False)
    shown = window(monkeypatch, "cancel")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    [(question, values)] = shown
    assert values == ["free", "cancel"]  # no master module is ready: none offered
    assert "master model" not in question
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    [journal] = sessions.conn.execute("SELECT action FROM operator_log").fetchall()
    assert journal["action"] == "operator_declined"
    assert chat.session_id is not None
    assert any(
        m.kind is Kind.EVENT and "Nothing started." in m.text
        for m in sessions.messages(chat.session_id)
    )


def test_a_master_session_is_offered_only_the_master(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch)
    shown = window(monkeypatch, "master")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._slash("/master on")
    chat._message("Fix the greeting in DESMAN")
    [(question, values)] = shown
    assert values == ["master", "cancel"]
    assert "usual models" not in question  # not offered, so not described
    assert "One master model does the whole task: groq/strong-model" in question.splitlines()
    [row] = sessions.conn.execute("SELECT id FROM tasks").fetchall()
    [subtask] = chat.store.list_subtasks(row["id"])
    assert subtask.master


def test_without_a_checkout_nothing_starts_and_the_reason_is_said(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    configured()

    def no_checkout() -> Path:
        raise selfcode.SelfCodeError("DESMAN does not run from a git checkout: none")

    monkeypatch.setattr(selfcode, "checkout", no_checkout)
    asking(the_turn(), monkeypatch)
    shown = window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    assert not shown
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    assert chat.session_id is not None
    said = [m.text for m in sessions.messages(chat.session_id) if m.kind is Kind.EVENT]
    assert any("DESMAN's own code cannot be changed from here" in text for text in said)


def test_a_long_attachment_adds_no_digest_steps(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    from desman import documents, task_files

    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch)
    window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    text = "spec line\n" * (documents.LONG_CHARS // 5)
    chat.attach_file(task_files.Given("spec.txt", text, len(text), "spec.txt"))
    chat._message("Change DESMAN as the file says")
    [row] = sessions.conn.execute("SELECT id FROM tasks").fetchall()
    [subtask] = chat.store.list_subtasks(row["id"])  # only the change, on the copy
    assert "spec.txt" in subtask.description
    assert (workspace_root_for(sessions.conn) / row["id"] / "spec.txt").is_file()


def test_the_copy_is_neither_retold_nor_handed_over(tmp_path: Path) -> None:
    from desman import task_files
    from desman.core.workspace import Workspace

    workspace = Workspace(tmp_path, "task1")
    workspace.write("repo/src/desman/greet.py", b"x = 1\n")
    workspace.write("change.diff", b"--- a\n")
    told = task_files.for_retelling(tmp_path, "task1", without_copy=True)
    assert [f["path"] for f in told] == ["change.diff"]
    given = task_files.handover(tmp_path, "task1", "task1", without_copy=True)
    assert [f.path for f in given.taken] == ["change.diff"] and not given.left
    assert len(task_files.for_retelling(tmp_path, "task1")) == 2


def test_a_typed_run_self_starts_without_a_window(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(FakeLLM(), monkeypatch)
    shown = window(monkeypatch, "cancel")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat.session_id = sessions.add(None, Role.USER, "start it").session_id
    chat._slash(f'/run --self "{GOAL}"')
    assert not shown
    [row] = sessions.conn.execute("SELECT id, self_base FROM tasks").fetchall()
    assert row["self_base"] == selfcode.head(repo)


def test_the_model_s_run_command_goes_through_the_change_s_window(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    turn = {"type": "command", "name": "run", "args": {"goal": GOAL, "self_change": True}}
    asking(FakeLLM().on(CHAT, json.dumps(turn)), monkeypatch)
    shown = window(monkeypatch, "cancel")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    [(question, _)] = shown
    assert question.splitlines()[0] == commands.self_change_line()
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()


def test_the_model_s_runs_code_on_a_self_change_changes_nothing(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    args = {"goal": GOAL, "self_change": True, "runs_code": True}
    turn = {"type": "command", "name": "run", "args": args}
    asking(FakeLLM().on(CHAT, json.dumps(turn), repeat_last=True), monkeypatch)
    shown = window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    assert len(shown) == 1  # the change's own window; its checks are run anyway
    [row] = sessions.conn.execute("SELECT id FROM tasks").fetchall()
    [subtask] = chat.store.list_subtasks(row["id"])
    assert not subtask.runs_code


def test_the_model_s_run_self_with_an_empty_goal_does_not_fit(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    turn = {"type": "command", "name": "run", "args": {"goal": "   ", "self_change": True}}
    asking(FakeLLM().on(CHAT, json.dumps(turn), '{"type": "reply", "text": "ok"}'), monkeypatch)
    shown = window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat._message("Fix the greeting in DESMAN")
    assert not shown
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    assert chat.session_id is not None
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert any("with arguments that do not fit" in text for text in said)


def test_the_run_command_s_window_names_a_self_change() -> None:
    args = commands.RunArgs(goal=GOAL, self_change=True)
    ctx = SimpleNamespace(run_urls=())
    proposal = commands._run(ctx, args)  # type: ignore[arg-type]
    assert isinstance(proposal, commands.Proposal)
    assert proposal.lines[0] == commands.self_change_line()
    with pytest.raises(Exception, match="--self cannot be used with --runs-code"):
        commands._run(ctx, commands.RunArgs(goal=GOAL, self_change=True, runs_code=True))  # type: ignore[arg-type]


def test_the_command_list_never_offers_run_self() -> None:
    listing = commands.for_model()
    run_line = next(line for line in listing.splitlines() if line.startswith("- run "))
    assert "self_change" not in run_line


# ── After the work ───────────────────────────────────────────────────────────


def _checked(store: Store, task: str, outcomes: list[tuple[str, bool]], execution: int = 0) -> None:
    """Journal check_desman calls of the task's subtask, in order, as the toolbox does."""
    [sub] = store.list_subtasks(task)
    for ordinal, (check, passed) in enumerate(outcomes, start=100 + 10 * execution):
        result = {"ok": True, "output": {"check": check, "passed": passed, "exit_code": 0}}
        store.conn.execute(
            """INSERT INTO effects (subtask_id, execution, ordinal, tool, key, lease_token,
                                    state, result_json, started_at, finished_at)
               VALUES (?, ?, ?, 'check_desman', ?, 'lease', 'done', ?, ?, ?)""",
            (
                sub.id,
                execution,
                ordinal,
                f"key{ordinal}",
                json.dumps(result),
                f"2026-12-07T00:00:{ordinal - 100:02d}Z",
                f"2026-12-07T00:00:{ordinal - 100:02d}Z",
            ),
        )


def test_the_retelling_of_a_done_change_names_its_proposal_and_checks(
    sessions: Sessions, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})
    assert store.task_status(task) is TaskStatus.DONE
    _checked(store, task, [("pytest", False), ("ruff", True), ("pytest", True)])
    _checked(store, task, [("mypy", False)], execution=1)  # not the accepted execution
    chat = Chat(sessions)
    chat.session_id = sessions.add(None, Role.USER, "Fix the greeting").session_id
    reteller = FakeLLM().on(
        RETELL, '{"text": "The greeting now says Hi.", "continue_with": "Also say Hey."}'
    )
    chat._outcome(task, task[:8], Interlocutor(reteller, "en"))
    assert len(reteller.calls) == 1  # its proposal holds its diff: never continued

    [request] = reteller.calls
    payload = json.loads(request.messages[-1].content.removeprefix(RETELL + ":\n"))
    change = payload["desman_change"]
    proposal = change["proposal"]
    assert change["files"] == ["src/desman/greet.py"]
    # which files a run covered is not known: a pass after a failure is told as such
    assert change["checks_on_the_copy"] == {"pytest": "passed after failing", "ruff": "passed"}
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert "The greeting now says Hi." in said
    [after] = [text for text in said if text.startswith("Checks the accepted work")]
    assert after.splitlines() == [
        "Checks the accepted work ran last on its copy, on the files it chose: pytest passed "
        "after failing (perhaps on other files), ruff passed.",
        f"Proposal {proposal} holds this change of DESMAN's code (src/desman/greet.py). Nothing "
        f"is applied until you apply it: /proposals show {proposal} shows the diff, /proposals "
        f"evaluate {proposal} runs the whole test suite and the benchmark on it, /proposals "
        f"apply {proposal} applies it.",
    ]


def test_without_an_interlocutor_code_still_names_the_proposal(
    sessions: Sessions,
    clock: FakeClock,
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})
    finished = SimpleNamespace(run=lambda *_a, **_k: None)  # the work is already done
    monkeypatch.setattr(runs, "coordinator", lambda *_a, **_k: finished)
    chat = Chat(sessions)
    chat.session_id = sessions.add(None, Role.USER, "/run --self fix it").session_id
    config = make_config(language="en", configured=True)
    chat._work(task, task[:8], config, None, None, None, None)  # type: ignore[arg-type]
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert any(text.startswith("Proposal ") and "/proposals apply" in text for text in said)


def test_a_failed_copy_leaves_no_folder_behind(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    from desman import task_files

    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch)
    window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    chat.attach_file(task_files.Given("repo", "not the copy", 12, "repo"))
    chat._message("Fix the greeting in DESMAN")
    assert not sessions.conn.execute("SELECT id FROM tasks").fetchall()
    root = workspace_root_for(sessions.conn)
    assert not root.exists() or not any(root.iterdir())
    assert chat.session_id is not None
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert any("The attached files could not be saved" in text for text in said)


def test_a_change_that_did_not_finish_has_no_proposal(
    sessions: Sessions, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, None)  # changed nothing: not done
    assert store.task_status(task) is not TaskStatus.DONE
    _checked(store, task, [("mypy", True)])  # no accepted result: its checks are not told
    chat = Chat(sessions)
    change = chat._self_change(task, TaskStatus.FAILED)
    assert change == {"checks_on_the_copy": {}}
    assert chat._self_change_text(task[:8], change) == (
        f"Task {task[:8]} left no change of DESMAN's code to apply, so there is no proposal."
    )


@pytest.mark.parametrize("status", [TaskStatus.ACTIVE, TaskStatus.NEEDS_HUMAN])
def test_a_change_still_going_is_told_nothing_of_a_proposal(
    sessions: Sessions, clock: FakeClock, tmp_path: Path, repo: Path, status: TaskStatus
) -> None:
    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, None)
    assert Chat(sessions)._self_change(task, status) is None


def test_other_tasks_say_nothing_of_code(sessions: Sessions, clock: FakeClock) -> None:
    from desman.core.models import SubtaskSpec, TaskSpec

    store = Store(sessions.conn, clock=clock)
    task = store.create_task(
        TaskSpec(goal="g", subtasks=[SubtaskSpec(description="d", acceptance_criteria="a")])
    )
    assert Chat(sessions)._self_change(task, TaskStatus.DONE) is None


def test_a_proposal_not_recorded_yet_is_not_told_as_no_change(
    sessions: Sessions,
    clock: FakeClock,
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    from desman import code_proposals

    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})

    def locked(_store: Store) -> list[Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(code_proposals, "adopt", locked)
    chat = Chat(sessions)
    change = chat._self_change(task, TaskStatus.DONE)
    assert change is not None and change["not_recorded"] is True and "proposal" not in change
    text = chat._self_change_text(task[:8], change)
    assert "could not be recorded yet: /proposals list" in text
    assert "no proposal" not in text


def test_a_copy_left_by_a_killed_start_is_swept(tmp_path: Path) -> None:
    import os
    import time

    from desman.chat import STAGING_PREFIX, _sweep_staging

    old = tmp_path / f"{STAGING_PREFIX}old"
    new = tmp_path / f"{STAGING_PREFIX}new"
    task = tmp_path / "sometask"
    for folder in (old, new, task):
        (folder / "repo").mkdir(parents=True)
    hours_ago = time.time() - 2 * 3_600
    for folder in (old, task):
        os.utime(folder, (hours_ago, hours_ago))
    _sweep_staging(tmp_path)
    assert not old.exists() and new.exists() and task.exists()


def test_a_done_change_without_a_proposal_may_be_continued(
    sessions: Sessions,
    clock: FakeClock,
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})
    chat = Chat(sessions)
    chat.session_id = sessions.add(None, Role.USER, "Fix the greeting").session_id
    monkeypatch.setattr(chat, "_self_change", lambda *_a: {"checks_on_the_copy": {}})
    offered: list[str] = []
    monkeypatch.setattr(
        chat, "_propose_continuation", lambda _t, _r, proposal, _i: offered.append(proposal)
    )
    reteller = FakeLLM().on(RETELL, '{"text": "Not fixed.", "continue_with": "Fix it."}')
    chat._outcome(task, task[:8], Interlocutor(reteller, "en"))
    assert offered == ["Fix it."]


def test_an_interrupt_after_the_commit_keeps_the_task_s_copy(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, repo: Path
) -> None:
    configured()
    monkeypatch.setattr(selfcode, "checkout", lambda: repo)
    asking(the_turn(), monkeypatch)
    window(monkeypatch, "free")
    chat = Chat(sessions, background_tasks=True, sleep=clock.sleep)
    create = chat.store.create_task

    def committed_then_interrupted(*args: Any, **kwargs: Any) -> str:
        create(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(chat.store, "create_task", committed_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        chat._message("Fix the greeting in DESMAN")
    [row] = sessions.conn.execute("SELECT id FROM tasks").fetchall()
    copy = workspace_root_for(sessions.conn) / row["id"] / selfcode.FOLDER
    assert (copy / "src/desman/greet.py").is_file()


def test_a_retelling_may_quote_the_changed_code(
    sessions: Sessions, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    from desman.core.workspace import Workspace

    store = Store(sessions.conn, clock=clock)
    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})
    # the chat's own workspace of the task holds the copy as the work left it
    Workspace(workspace_root_for(sessions.conn), task).write("repo/src/desman/greet.py", GREET)
    chat = Chat(sessions)
    chat.session_id = sessions.add(None, Role.USER, "Fix the greeting").session_id
    retold = "Now it says Hi:\n```python\n" + GREET + "```"
    reteller = FakeLLM().on(RETELL, json.dumps({"text": retold}))
    chat._outcome(task, task[:8], Interlocutor(reteller, "en"))
    said = [m.text for m in sessions.messages(chat.session_id)]
    assert retold in said
    assert not any("did not produce" in text for text in said)
