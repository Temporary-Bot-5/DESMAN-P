"""ADR 0023: requests, accepted execution evidence and a person's file decisions."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO

import click
import pytest
from click.testing import CliRunner
from rich.text import Text

from conftest import FakeClock
from desman import agents, commands, handover, handover_cli, runs, ui
from desman.chat import Chat
from desman.cli import cli
from desman.config import ConfigError, Permissions, open_config
from desman.core import db, diag, effects, operator, protected, sessions
from desman.core.coordinator import Coordinator, Failure, Review, Success, Verdict, Work
from desman.core.models import Subtask, SubtaskSpec, TaskSpec
from desman.core.policy import (
    Access,
    Permission,
    Policy,
    Role,
    RolePolicy,
    default_policy,
    executor_access,
)
from desman.core.retry import FailureKind
from desman.core.sandbox import Sandbox
from desman.core.sessions import Sessions
from desman.core.states import Actor
from desman.core.states import SubtaskStatus as S
from desman.core.store import Store
from desman.core.tools import SANDBOX_NOTE, RunCommandArgs, Toolbox, ToolCall, run_command_tool
from desman.core.workspace import Workspace, workspace_root_for
from desman.interlocutor import CHAT, RETELL
from desman.llm.fake import FakeLLM
from desman.planner import LANGUAGE_RULES, PLAN, planner_system
from helpers import make_config


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path.resolve() / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # Use a fake known-folder service on Windows, even for integration tests.
    monkeypatch.setattr(handover, "_windows_folder", lambda root, name: root / name)
    return folder


def test_known_folders(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = Path(os.environ["XDG_CONFIG_HOME"])
    config.mkdir()
    (config / "user-dirs.dirs").write_text(
        'XDG_DESKTOP_DIR="$HOME/Bureau"\n'
        'XDG_DOCUMENTS_DIR="/outside"\n'
        'XDG_DOWNLOAD_DIR="$HOME/Telechargements"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="linux"))
    assert handover.resolve("Desktop/new", "make_folder") == home / "Bureau" / "new"
    assert handover.resolve("~/Desktop/new/", "make_folder") == home / "Bureau" / "new"
    assert handover.resolve("~/desktop/new", "make_folder") == home / "desktop" / "new"
    assert handover.resolve("Downloads/new", "make_folder") == home / "Telechargements" / "new"
    assert handover.resolve("Music/new", "make_folder") == home / "Music" / "new"
    with pytest.raises(handover.Refused, match="outside_home"):
        handover.resolve("Documents/new", "make_folder")

    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(handover, "_windows_folder", lambda root, name: root / "OneDrive" / name)
    assert handover.resolve("Desktop/new", "make_folder") == home / "OneDrive" / "Desktop" / "new"
    with pytest.raises(handover.Refused, match="bad_name"):
        handover.resolve("Desktop/file. ", "place_file")

    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="darwin"))
    assert handover.resolve("Desktop/new", "make_folder") == home / "Desktop" / "new"
    assert handover.resolve("~/new", "make_folder") == home / "new"
    assert handover.resolve("Videos/new", "make_folder") == home / "Movies" / "new"
    assert handover.resolve("~/Videos/new", "make_folder") == home / "Movies" / "new"


@pytest.mark.parametrize(
    "path",
    [
        "/absolute",
        "C:/absolute",
        "folder/x",
        "~/../outside",
        "~/.hidden/x",
        "Desktop/./x",
        "Desktop/new//",
        "Desktop/AppData/x",
        "~/LIBRARY/x",
        "~/Start Menu/x",
        "~/STARTUP/x",
        "~/PowerShell/profile.ps1",
        "~/WindowsPowerShell/profile.ps1",
        "~/python/SITE-PACKAGES/x",
        "~/python/Dist-Packages/x",
        "Desktop/SiteCustomize.Py",
        "Desktop/USERCUSTOMIZE.PY",
        "Desktop/imports.PTH",
        "Desktop/file:stream",
        "Desktop/x\\y",
    ],
)
def test_refused_path(path: str) -> None:
    with pytest.raises(handover.Refused):
        handover.resolve(path, "make_folder")


@pytest.mark.parametrize("protected", ["data", "config", "checkout", "package", "alternate-data"])
def test_desman_directories_are_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, protected: str
) -> None:
    directory = home / protected
    if protected == "data":
        monkeypatch.setenv("DESMAN_DATA_DIR", str(directory))
    elif protected == "config":
        monkeypatch.setenv("DESMAN_CONFIG_DIR", str(directory))
    elif protected == "checkout":
        monkeypatch.setattr(handover, "project_root", lambda: directory)
    elif protected == "package":
        monkeypatch.setattr(handover, "PACKAGE_DIR", directory)
    with pytest.raises(handover.Refused, match="desman_dir"):
        handover.resolve(
            f"~/{protected}/new",
            "make_folder",
            extra_data=directory if protected == "alternate-data" else None,
        )


def test_macos_protected_directory_spelling_variants(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(handover, "project_root", lambda: home / "Désman")
    with pytest.raises(handover.Refused, match="desman_dir"):
        handover.resolve("~/DE\u0301SMAN/new", "make_folder")


def test_link_created_after_request_is_refused(
    home: Path,
    store: Store,
) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "~/linked/new"))
    requests = handover.pending(store, task)
    actual = home / "real"
    actual.mkdir()
    try:
        (home / "linked").symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("This machine does not allow symlink creation")
    with pytest.raises(handover.Refused, match="link"):
        handover.resolve("~/linked/new", "place_file")
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.state == "refused" and not (actual / "new").exists()
    assert not handover.pending(store, task)
    assert store.conn.execute("SELECT reason FROM handovers").fetchone()[0] == "link"


@pytest.mark.parametrize(
    ("tag", "refused"),
    [(0xA000000C, True), (0xA0000003, True), (0x9000001A, False)],
)
def test_windows_reparse_tags(
    home: Path, monkeypatch: pytest.MonkeyPatch, tag: int, refused: bool
) -> None:
    from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_IFDIR

    lstat = Path.lstat

    def marked(path: Path) -> os.stat_result:
        if path == home / "OneDrive":
            return SimpleNamespace(  # type: ignore[return-value]
                st_mode=S_IFDIR, st_file_attributes=FILE_ATTRIBUTE_REPARSE_POINT, st_reparse_tag=tag
            )
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", marked)
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(handover, "_windows_folder", lambda root, name: root / "OneDrive" / name)
    if refused:
        with pytest.raises(handover.Refused, match="link"):
            handover.resolve("Desktop/new", "place_file")
    else:
        assert handover.resolve("Desktop/new", "place_file") == home / "OneDrive/Desktop/new"


def test_link_above_home_is_allowed(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alias = home / "parent-alias"
    try:
        alias.symlink_to(home.parent, target_is_directory=True)
    except OSError:
        pytest.skip("This machine does not allow symlink creation")
    monkeypatch.setenv("HOME", str(alias / home.name))
    monkeypatch.setenv("USERPROFILE", str(alias / home.name))
    task = _task(store)
    _accept(store, _request(store, task, "~/folder/new"))
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    target = home / "folder/new"
    assert item.resolved == str(target)
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.state == "applied" and target.is_dir()
    monkeypatch.setenv("DESMAN_DATA_DIR", str(home / "folder"))
    with pytest.raises(handover.Refused, match="desman_dir"):
        handover.resolve("~/folder/extra", "make_folder")


def test_existing_destinations(home: Path) -> None:
    actual = home / "real"
    actual.mkdir()
    with pytest.raises(handover.Refused, match="exists"):
        handover.resolve("~/real", "place_file")
    assert handover.resolve("~/real", "make_folder") == actual
    (actual / "file").touch()
    with pytest.raises(handover.Refused, match="exists"):
        handover.resolve("~/real/file", "make_folder")
    with pytest.raises(handover.Refused, match="not_folder"):
        handover.resolve("~/real/file/subdir", "make_folder")


def test_permission_and_audit(tmp_path: Path, home: Path) -> None:
    workspace = Workspace(tmp_path / "data" / "workspaces", "task")
    workspace.write("note", "hello")
    seen: list[tuple[str, dict[str, Any]]] = []
    off = Toolbox(workspace)
    assert not set(handover.TOOLS) & {tool.name for tool in off.available()}
    for role in Role:
        if role.value.startswith("network_"):
            access = Access(default_policy(), role, frozenset(Permission))
            assert not set(handover.TOOLS) & {
                tool.name for tool in Toolbox(workspace, access=access).available()
            }
            overridden = Policy(roles={role: RolePolicy(tools=list(handover.TOOLS))})
            access = Access(overridden, role, frozenset(Permission))
            assert not Toolbox(workspace, access=access).available()
    enabled = Toolbox(
        workspace,
        access=executor_access(frozenset({Permission.FS_OUTSIDE})),
        record=lambda action, details: seen.append((action, details)),
    )
    assert set(handover.TOOLS) <= {tool.name for tool in enabled.available()}
    result = enabled.call(
        ToolCall(tool="place_file", args={"source": "note", "path": "Desktop/note"})
    )
    assert result.ok and "waits" in result.output["note"]
    assert "after the last change" in result.output["note"]
    assert seen[-1] == (handover.REQUESTED, result.output)
    assert result.output["size"] == 5 and len(result.output["sha256"]) == 64
    assert set(result.output) == {"op", "path", "source", "size", "sha256", "note", "request_id"}
    assert result.output["path"] == "Desktop/note"
    assert not (home / "Desktop").exists()
    for i in range(19):
        assert enabled.call(ToolCall(tool="make_folder", args={"path": f"Desktop/{i}"})).ok
    capped = enabled.call(ToolCall(tool="make_folder", args={"path": "Desktop/overflow"}))
    assert not capped.ok
    assert capped.error == "make_folder and place_file together may be called 20 times per subtask"


def _task(store: Store, goal: str = "Deliver a file") -> str:
    return store.create_task(
        TaskSpec(
            goal=goal,
            subtasks=[SubtaskSpec(description=goal, acceptance_criteria="Requested")],
        )
    )


def _request(
    store: Store, task: str, dest: str, source: str | None = None, *, earlier: str | None = None
) -> Subtask:
    sub = store.claim("worker", task_id=task)
    assert sub and sub.lease_token
    journal = effects.Effects(store, sub.id, sub.lease_token)
    workspace = Workspace(workspace_root_for(store.conn), task)
    toolbox = Toolbox(
        workspace,
        access=executor_access(frozenset({Permission.FS_OUTSIDE})),
        journal=journal,
        record=lambda action, details: store.note(
            sub.id, Actor.EXECUTOR, action, {**details, "execution": journal.execution}
        ),
    )
    args = {"path": dest}
    tool = "make_folder"
    if source is not None:
        tool = "place_file"
        args["source"] = source
    if earlier is not None:
        result = toolbox.call(ToolCall(tool=tool, args={**args, "path": earlier}))
        assert result.ok, result.error
    result = toolbox.call(ToolCall(tool=tool, args=args))
    assert result.ok, result.error
    return store.submit(sub.id, sub.lease_token, {"summary": "Waiting for confirmation"})


def _accept(store: Store, sub: Subtask) -> None:
    store.transition(sub.id, S.REVIEW, S.DONE, Actor.REVIEWER, action="verdict")


def test_accepted_execution_and_decided_once(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[dict[str, Any]] = []

    def capture(name: str, **details: Any) -> None:
        if name == "handover_decided":
            events.append(details)

    monkeypatch.setattr(diag, "event", capture)
    task = _task(store)
    first = _request(store, task, "Desktop/rejected")
    assert not handover.pending(store, task)
    store.record_failure(first.id, S.REVIEW, Actor.REVIEWER, FailureKind.QUALITY, reason="retry")
    second = _request(store, task, "Desktop/approved")
    evidence = effects.evidence(store, second)["tool_results"]
    assert all(row["result"]["output"]["path"] == "Desktop/approved" for row in evidence)
    assert not handover.pending(store, task)
    (home / "Desktop" / "approved").mkdir(parents=True)
    _accept(store, second)
    requests = handover.pending(store, task)
    [request] = requests
    audits = [row for row in store.audit_log(task) if row["action"] == handover.REQUESTED]
    assert request.request_id == json.loads(audits[-1]["details_json"])["request_id"]
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.state == "applied"
    assert (home / "Desktop" / "approved").is_dir()
    assert not (home / "Desktop" / "rejected").exists()
    assert not handover.pending(store, task)
    assert handover.decide(store, requests, apply=False) == []
    [entry] = operator.entries(store.conn)
    assert entry.action == "handover_decided" and entry.details["state"] == "applied"
    assert events == [
        {
            "task_id": task,
            "op": "make_folder",
            "path": "Desktop/approved",
            "state": "applied",
            "reason": None,
        }
    ]
    assert entry.details == events[0]
    assert store.conn.execute("SELECT resolved FROM handovers").fetchone()[0] == str(
        home / "Desktop/approved"
    )


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("tool", handover.TOOLS)
def test_retry_must_request_handover_again(store: Store, repeat: bool, tool: str) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    source = "note.txt" if tool == "place_file" else None
    if source:
        workspace.write(source, "original")
    first = _request(store, task, "Desktop/new", source)
    previous = [effects._effect_ref(row) for row in store.effects(first.id, 0)]
    assert previous
    store.record_failure(first.id, S.REVIEW, Actor.REVIEWER, FailureKind.QUALITY, reason="retry")
    if repeat:
        second = _request(store, task, "Desktop/new", source)
    else:
        claimed = store.claim("worker", task_id=task)
        assert claimed and claimed.lease_token
        journal = effects.Effects(store, claimed.id, claimed.lease_token)
        assert not effects.earlier_results(journal, claimed, workspace, 10000)
        second = store.submit(claimed.id, claimed.lease_token, {"summary": "Finished"})
    # Older versions could record a reference to a handover in the continuation audit.
    store.note(second.id, Actor.EXECUTOR, "attempt_started", {"continuation": previous})
    calls = effects.evidence(store, second)["tool_results"]
    assert bool(calls) is repeat
    assert all(call["tool"] == tool and "earlier_attempt" not in call for call in calls)
    _accept(store, second)
    requests = handover.pending(store, task)
    assert bool(requests) is repeat
    if repeat:
        [request] = requests
        assert request.request_id == calls[-1]["result"]["output"]["request_id"]


@pytest.mark.parametrize("raw", ['{"ok":true,"output":{}}', '{"ok":true}', "null", "{"])
def test_pending_skips_invalid_effect(
    store: Store, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    task = _task(store)
    sub = _request(store, task, "Desktop/new", earlier="Desktop/bad")
    _accept(store, sub)
    store.conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        store.conn.execute(
            "UPDATE effects SET result_json = ? WHERE subtask_id = ? AND ordinal = 0",
            (raw, sub.id),
        )
    finally:
        store.conn.execute("PRAGMA ignore_check_constraints = OFF")
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(diag, "event", lambda name, **details: events.append((name, details)))
    [request] = handover.pending(store, task)
    assert request.path == "Desktop/new"
    assert events == [("invalid_handover_result", {})]


def _task_with_two_steps(store: Store) -> str:
    return store.create_task(
        TaskSpec(
            goal="two steps",
            subtasks=[
                SubtaskSpec(description="first", acceptance_criteria="Requested"),
                SubtaskSpec(description="second", acceptance_criteria="Requested", depends_on=[0]),
            ],
        )
    )


def test_ready_requests_wait_for_the_whole_task(store: Store) -> None:
    task = _task_with_two_steps(store)
    _accept(store, _request(store, task, "~/first"))
    assert not handover.pending(store, task)
    _accept(store, _request(store, task, "~/second"))
    assert [item.path for item in handover.pending(store, task)] == ["~/first", "~/second"]


@pytest.mark.parametrize("case", ["changed", "race", "normal", "appeared", "revoked"])
def test_apply_copy(store: Store, home: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("script.sh", "abc", executable=True)
    requested = _request(store, task, "Desktop/script.sh", "script.sh")
    _accept(store, requested)
    dest = home / "Desktop" / "script.sh"
    requests = handover.pending(store, task)
    if case != "appeared":
        requests = handover.prepare(store, requests)

    if case == "changed":
        workspace.write("script.sh", "xyz")
    if case in {"race", "appeared"}:
        dest.parent.mkdir()
        if case == "appeared":
            dest.write_bytes(b"existing")
        else:
            original = handover._publish

            def raced(temp: str, name: str, parent: int | None) -> None:
                dest.write_bytes(b"existing")
                original(temp, name, parent)

            monkeypatch.setattr(handover, "_publish", raced)
    results = handover.decide(store, requests, apply=True, allowed=case != "revoked")
    if case == "revoked":
        assert not results and not dest.exists()
        assert handover.pending(store, task)
        assert not operator.entries(store.conn)
        return
    [decision] = results
    if case == "normal":
        assert decision.state == "applied" and dest.read_bytes() == b"abc"
        if os.name != "nt":
            assert not dest.stat().st_mode & 0o111
    elif case in {"race", "appeared"}:
        assert (decision.state, decision.reason) == ("failed", "exists")
        assert dest.read_bytes() == b"existing"
        assert not list(dest.parent.glob(".desman-handover-*.part"))
    else:
        assert (decision.state, decision.reason) == ("refused", "source_changed")
        assert not dest.exists() and not handover.pending(store, task)
        assert store.conn.execute("SELECT reason FROM handovers").fetchone()[0] == "source_changed"
    if case in {"race", "appeared"}:
        assert handover.pending(store, task)
        assert not store.conn.execute("SELECT 1 FROM handovers").fetchone()
        assert operator.entries(store.conn)[-1].details["reason"] == decision.reason


def test_cli_lists_applies_and_declines(home: Path, clock: FakeClock) -> None:
    open_config().save(make_config(permissions=Permissions(fs_outside_access=True)))
    with closing(db.open_db(db.default_db_path())) as conn:
        store = Store(conn, clock=clock)
        yes = _task(store, "yes")
        no = _task(store, "no")
        _accept(store, _request(store, yes, "~/made"))
        _accept(store, _request(store, no, "~/declined"))
        refs = [store.short_id(task) for task in (yes, no)]
    runner = CliRunner()
    for args in (
        ["handover", "--json"],
        ["handover", "list", "--json"],
        ["handover", "--json", "list"],
    ):
        listed = runner.invoke(cli, args)
        assert listed.exit_code == 0, listed.output
        assert set(json.loads(listed.output)) == set(refs)
    bare = runner.invoke(cli, ["handover"])
    assert bare.exit_code == 0 and all(ref in bare.output for ref in refs)
    status = runner.invoke(cli, ["status", refs[0]])
    assert "Waiting for handover confirmation" in status.output
    assert status.output.count(f"desman handover apply {refs[0]}") == 1
    preview = runner.invoke(cli, ["handover", "apply", refs[0]])
    assert preview.exit_code == 0, preview.output
    assert f"Create folder {home / 'made'}" in preview.output
    assert "Your existing files are kept as they are." in preview.output
    assert "Add --yes" in preview.output and not (home / "made").exists()
    for action, ref in zip(("apply", "decline"), refs, strict=True):
        if action == "decline":
            open_config().save(make_config(permissions=Permissions()))
        args = ["handover", action, ref]
        if action == "apply":
            args.append("--yes")
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        if action == "apply":
            assert result.output.startswith(preview.output.split("Add --yes")[0])
    with closing(db.open_db(db.default_db_path())) as conn:
        assert [
            tuple(row)
            for row in conn.execute("SELECT state, resolved FROM handovers ORDER BY state")
        ] == [("applied", str(home / "made")), ("declined", None)]
    assert (home / "made").is_dir() and not (home / "declined").exists()


def test_cli_shows_latest_failure_and_can_retry_or_decline(home: Path, clock: FakeClock) -> None:
    open_config().save(make_config(permissions=Permissions(fs_outside_access=True)))
    runner = CliRunner()
    with closing(db.open_db(db.default_db_path())) as conn:
        store = Store(conn, clock=clock)
        task = store.create_task(
            TaskSpec(
                goal="Deliver",
                subtasks=[
                    SubtaskSpec(description="Copy a note", acceptance_criteria="Requested"),
                    SubtaskSpec(description="Make a folder", acceptance_criteria="Requested"),
                ],
            )
        )
        workspace = Workspace(workspace_root_for(conn), task)
        workspace.write("note.txt", "original")
        _accept(store, _request(store, task, "~/parent/note.txt", "note.txt"))
        _accept(store, _request(store, task, "~/other"))
        ref = store.short_id(task)
        blocker = home / "parent"
        blocker.write_bytes(b"existing")
        result = runner.invoke(cli, ["handover", "apply", ref, "--yes", "--json"])
        assert result.exit_code == 1
        assert [item["state"] for item in json.loads(result.stdout)] == ["failed", "applied"]
        assert handover.pending(store, task)[0].last_failure == "not_folder"
        blocker.unlink()
        (workspace.root / "note.txt").unlink()
        assert runner.invoke(cli, ["handover", "apply", ref, "--yes"]).exit_code == 1
        assert handover.pending(store, task)[0].last_failure == "source_missing"
        for args in (["handover", "list"], ["status", ref]):
            result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert "last attempt failed: The workspace source is missing." in result.output
            assert "Waiting for handover confirmation" not in result.output
        result = runner.invoke(cli, ["handover", "decline", ref])
        assert result.exit_code == 0, result.output
        assert not handover.pending(store, task)


@pytest.mark.parametrize(
    ("answer", "page", "temporary"),
    [
        (True, False, False),
        (False, False, False),
        (True, True, False),
        (True, False, True),
        ("eof", False, False),
        ("abort", False, False),
        ("blank", False, False),
        ("cancel", True, False),
        ("config", False, False),
        ("config", True, False),
        ("config_before_retelling", False, False),
        ("permission_off", False, False),
        ("permission_off", True, False),
        ("already_attempted", False, False),
        ("permission_revoked", True, False),
    ],
)
def test_chat_handover(
    home: Path,
    store: Store,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    answer: bool | str,
    page: bool,
    temporary: bool,
) -> None:
    open_config().save(
        make_config(language="en", configured=True, permissions=Permissions(fs_outside_access=True))
    )
    llm = (
        FakeLLM()
        .on(CHAT, '{"type":"task","title":"Deliver","goal":"Deliver script.sh to my Desktop"}')
        .on(PLAN, '{"subtasks":[{"description":"Deliver","acceptance_criteria":"Requested"}]}')
        .on(
            agents.EXECUTE,
            '{"tool_calls":[{"tool":"write_file","args":{"path":"script.sh","content":"echo hello"}},'
            '{"tool":"place_file","args":{"source":"script.sh","path":"Desktop/script.sh"}}]}',
            '{"summary":"Waiting for confirmation"}',
        )
        .on(agents.REVIEW, '{"verdict":"accept"}')
        .on(RETELL, '{"text":"The copy waits for your confirmation."}')
    )
    monkeypatch.setattr(runs, "models", lambda *_, **__: runs.Models(llm, None))

    def revoke() -> None:
        manager = open_config()
        manager.save(manager.load().model_copy(update={"permissions": Permissions()}))

    if answer == "permission_off":
        retell = Chat._retell_outcome

        def revoke_before_retelling(chat: Chat, task_id: str, ref: str, interlocutor: Any) -> None:
            revoke()
            retell(chat, task_id, ref, interlocutor)

        monkeypatch.setattr(Chat, "_retell_outcome", revoke_before_retelling)

    if answer == "config_before_retelling":
        retell = Chat._retell_outcome

        def break_config_before_retelling(
            chat: Chat, task_id: str, ref: str, interlocutor: Any
        ) -> None:
            open_config().config_path.write_text("{", encoding="utf-8")
            retell(chat, task_id, ref, interlocutor)

        monkeypatch.setattr(Chat, "_retell_outcome", break_config_before_retelling)

    dest = home / "Desktop" / "script.sh"
    if answer == "already_attempted":
        retell = Chat._retell_outcome

        def fail_before_retelling(chat: Chat, task_id: str, ref: str, interlocutor: Any) -> None:
            dest.parent.mkdir()
            dest.write_text("existing", encoding="utf-8")
            [failure] = handover.decide(
                store, handover.pending(store, task_id), apply=True, allowed=True
            )
            assert failure.reason == "exists"
            retell(chat, task_id, ref, interlocutor)

        monkeypatch.setattr(Chat, "_retell_outcome", fail_before_retelling)
    windows: list[str] = []

    def confirm(question: str, *, default: bool | None) -> bool:
        assert default is None and not dest.exists()
        assert any(call.prompt.startswith(RETELL) for call in llm.calls)
        windows.append(question)
        if answer == "eof":
            raise EOFError
        if answer == "abort":
            raise click.Abort
        if answer == "cancel":
            raise ui.Cancelled
        if answer == "blank":

            def blank(prompt: str, **kwargs: Any) -> str:
                assert prompt.endswith("(Y/N, Enter = later)")
                return ""

            monkeypatch.setattr(click, "prompt", blank)
            return ui._terminal_confirm(question, default)
        if answer == "permission_revoked":
            revoke()
            return True
        if answer == "config":

            def bad_config(*args: object) -> None:
                raise ConfigError(home / "config.json", "broken config")

            monkeypatch.setattr("desman.chat.open_config", bad_config)
            return True
        assert isinstance(answer, bool)
        return answer

    monkeypatch.setattr(ui, "confirm", confirm)
    chat = Chat(
        Sessions(store.conn, clock=clock),
        sleep=clock.sleep,
        background_tasks=page,
        temporary=temporary,
    )
    # The page's worker drives the same task and then asks the chat to retell it.
    chat._message("Deliver a script to my Desktop")
    if page:
        [row] = store.conn.execute("SELECT id FROM tasks")
        config = open_config().load()
        runs.coordinator(store, runs.Models(llm, None), runs.executor_access(config), config).run(
            row[0]
        )
        chat.background_outcomes()
    assert dest.exists() is (answer is True or answer == "already_attempted")
    if answer is True:
        assert dest.read_text(encoding="utf-8") == "echo hello"
    if answer in {"permission_off", "already_attempted", "config_before_retelling"}:
        assert not windows
    else:
        [window] = windows
        assert "Apply these handovers? (No declines them)" in window
        if page:
            assert str(dest) in window and "Script or program" in window
            assert sha256(b"echo hello").hexdigest() in window
    if answer in {"permission_off", "permission_revoked"}:
        assert chat.session_id
        text = "\n".join(
            message.text for message in chat.sessions.history(chat.session_id).messages
        )
        assert "/permissions --grant fs_outside_access" in text
        assert "/handover apply " in text
    [retelling] = [call for call in llm.calls if call.prompt.startswith(RETELL)]
    if answer == "already_attempted":
        assert '"waiting_for_your_confirmation"' not in retelling.prompt
        assert '"failed_handovers"' in retelling.prompt
        assert '"op": "place_file"' in retelling.prompt
        assert '"reason": "exists"' in retelling.prompt
        assert "last attempt failed:" not in retelling.prompt
        assert chat.session_id
        assert any(
            "last attempt failed: The destination already exists." in message.text
            for message in chat.sessions.history(chat.session_id).messages
        )
    elif answer == "config_before_retelling":
        assert '"waiting_for_your_confirmation"' not in retelling.prompt
        assert '"handover_needs_permission"' not in retelling.prompt
        assert json.loads(retelling.prompt.removeprefix(f"{RETELL}:").strip())[
            "handover_pending"
        ] == [{"op": "place_file", "path": "Desktop/script.sh"}]
    elif answer == "permission_off":
        assert '"waiting_for_your_confirmation"' not in retelling.prompt
        assert '"handover_needs_permission"' in retelling.prompt
        assert '"alias": "Desktop/script.sh"' in retelling.prompt
    else:
        assert '"waiting_for_your_confirmation"' in retelling.prompt
        assert '"handover_needs_permission"' not in retelling.prompt
    assert str(dest) not in retelling.prompt
    assert "Desktop/script.sh" in retelling.prompt
    assert '"place_file"' in next(
        call.prompt for call in llm.calls if call.prompt.startswith(agents.REVIEW)
    )
    decided = store.conn.execute("SELECT state, resolved FROM handovers").fetchone()
    if isinstance(answer, bool):
        assert tuple(decided) == ("applied" if answer is True else "declined", str(dest))
        if temporary:
            [entry] = [e for e in operator.entries(store.conn) if e.action == "handover_decided"]
            assert entry.details == {"op": "place_file", "state": "applied", "reason": None}
            assert chat.session_id
            chat.sessions.erase(chat.session_id)
            assert store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
            assert store.conn.execute("SELECT COUNT(*) FROM handovers").fetchone()[0] == 1
    else:
        assert decided is None
        [task] = store.conn.execute("SELECT id FROM tasks")
        assert handover.pending(store, task[0])
        if answer in {"eof", "abort", "blank", "cancel", "config_before_retelling"}:
            assert chat.session_id
            assert any(
                message.text == f"Postponed: /handover apply {store.short_id(task[0])}"
                for message in chat.sessions.history(chat.session_id).messages
            )


def test_run_result_and_honest_prompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = SimpleNamespace(
        exit_code=0,
        stdout="done",
        stderr="",
        timed_out=False,
        stdout_cut=False,
        stderr_cut=False,
        stopped=False,
        disk_low=False,
        workspace_full=False,
    )
    monkeypatch.setattr(Sandbox, "run", lambda *_, **__: outcome)
    tool = run_command_tool(Sandbox())
    assert (
        tool.run(RunCommandArgs(command=["python", "-V"]), Workspace(tmp_path, "id"))["where"]
        == SANDBOX_NOTE
    )
    assert SANDBOX_NOTE in tool.description
    for prompt in (
        agents.EXECUTOR_SYSTEM,
        agents.EXECUTOR_SYSTEM_REPHRASED,
        agents.REVIEWER_SYSTEM,
    ):
        assert "make_folder" in prompt and "place_file" in prompt and "confirmation" in prompt
    assert "printing success is no evidence" in agents.REVIEWER_SYSTEM
    assert agents.EXECUTOR_SYSTEM.count(agents.PERSON_FILES) == 1
    assert agents.PERSON_FILES not in agents.TOOLS_INSTRUCTIONS
    assert planner_system().endswith(LANGUAGE_RULES)
    assert "plan around make_folder and place_file" in planner_system()
    for prompt in (
        agents.EXECUTOR_SYSTEM,
        agents.EXECUTOR_SYSTEM_REPHRASED,
        agents.EXECUTOR_SYSTEM_COMBINE,
    ):
        assert prompt.count("Handover requests from earlier attempts are void.") == 1


def test_upgrade_previous_schema() -> None:
    with closing(db.connect(":memory:")) as conn:
        handovers = next(i for i, m in enumerate(db.MIGRATIONS) if "CREATE TABLE handovers" in m)
        db.migrate(conn, db.MIGRATIONS[:handovers])
        task = _task(Store(conn))
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            conn.execute("SELECT * FROM handovers")
        assert db.migrate(conn) == len(db.MIGRATIONS) - handovers
        assert conn.execute("SELECT COUNT(*) FROM handovers").fetchone()[0] == 0
        assert Store(conn).find_task(task)["id"] == task


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("failed", "io_error"),
        ("refused", "exists"),
        ("refused", "not_folder"),
        ("refused", "destination_changed"),
        ("refused", None),
        ("applied", "link"),
    ],
)
def test_handover_schema_rejects_nonfinal_outcomes(
    store: Store, state: str, reason: str | None
) -> None:
    task = _task(store)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        store.conn.execute(
            "INSERT INTO handovers VALUES (?, 'request', 'make_folder', '~/new', "
            "'~/new', ?, ?, 'now')",
            (task, state, reason),
        )


def test_not_folder_can_be_retried(store: Store, home: Path) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "~/parent/child"))
    parent = home / "parent"
    parent.write_bytes(b"existing")
    [result] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    assert result.reason == "not_folder"
    assert handover.pending(store, task)
    assert operator.entries(store.conn)[-1].details["reason"] == "not_folder"
    parent.unlink()
    [retried] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    assert retried.state == "applied" and (parent / "child").is_dir()


def test_request_does_not_inspect_destination(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note.txt", "hello")
    destination = home / "Desktop/note.txt"
    destination.parent.mkdir()
    destination.write_text("existing", encoding="utf-8")

    def unexpected_check(*args: object) -> None:
        pytest.fail("The tool inspected destination metadata")

    with monkeypatch.context() as scoped:
        scoped.setattr(handover, "_check_destination", unexpected_check)
        _accept(store, _request(store, task, "Desktop/note.txt", "note.txt"))
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    assert item.refusal == "exists"
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert (result.state, result.reason) == ("failed", "exists")
    assert result.resolved == str(destination)
    assert destination.read_text(encoding="utf-8") == "existing"


@pytest.mark.parametrize("decision", ["apply", "decline", "refuse"])
def test_latest_undecided_request_for_destination_wins(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    monkeypatch.setattr(handover, "_folder", lambda root, name: root / ("Redirected" + name))
    task = _task_with_two_steps(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("draft.txt", "old")
    workspace.write("corrected.txt", "new")
    _accept(store, _request(store, task, "Desktop/result.txt", "draft.txt"))
    _accept(store, _request(store, task, "~/Desktop/result.txt/", "corrected.txt"))
    [item] = requests = handover.pending(store, task)
    assert item.source == "corrected.txt"
    if decision == "refuse":
        workspace.write("corrected.txt", "changed after review")
    result, older = handover.decide(store, requests, apply=decision != "decline", allowed=True)
    assert (older.state, older.reason) == ("declined", "superseded")
    assert (
        "A newer handover to the same destination was decided."
        in (handover_cli.decision_lines([older])[0])
    )
    assert (
        result.state == {"apply": "applied", "decline": "declined", "refuse": "refused"}[decision]
    )
    if decision == "apply":
        assert (home / "RedirectedDesktop/result.txt").read_text(encoding="utf-8") == "new"
    assert not handover.pending(store, task)
    assert (
        store.conn.execute(
            "SELECT state FROM handovers WHERE path = 'Desktop/result.txt'"
        ).fetchone()[0]
        == "declined"
    )
    [superseded] = [
        entry.details
        for entry in operator.entries(store.conn)
        if entry.details["reason"] == "superseded"
    ]
    assert superseded["path"] == "Desktop/result.txt"
    assert superseded["state"] == "declined"


def test_decisions_survive_interruption_without_holding_db_lock(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task_with_two_steps(store)
    _accept(store, _request(store, task, "~/first"))
    _accept(store, _request(store, task, "~/second"))
    requests = handover.prepare(store, handover.pending(store, task))
    write = handover._write

    def interrupted(target: Path, source: BinaryIO | None, request: handover.Request) -> None:
        assert not store.conn.in_transaction
        if target.name == "second":
            raise KeyboardInterrupt
        write(target, source, request)

    with monkeypatch.context() as scoped:
        scoped.setattr(handover, "_write", interrupted)
        with pytest.raises(KeyboardInterrupt):
            handover.decide(store, requests, apply=True, allowed=True)
    assert (home / "first").is_dir()
    assert [entry.details["path"] for entry in operator.entries(store.conn)] == ["~/first"]
    assert [item.path for item in handover.pending(store, task)] == ["~/second"]
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.path == "~/second" and (home / "second").is_dir()
    assert store.conn.execute("SELECT COUNT(*) FROM handovers").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("name", "warns"),
    [
        ("note.TXT", False),
        ("photo.png", False),
        ("script", True),
        ("image.svg", True),
        ("program.exe", True),
        ("archive.zip", True),
        ("unfamiliar.ext", True),
    ],
)
def test_preview_warns_for_files_outside_data_allowlist(name: str, warns: bool) -> None:
    item = handover.Pending(
        request_id="0" * 32,
        task_id="task",
        op="place_file",
        path=f"Desktop/{name}",
        size=1,
        sha256="a" * 64,
    )
    _, warnings = handover_cli.preview([item])
    assert bool(warnings) is warns


def test_catalog_preserves_literal_handover_paths(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = open_config()
    manager.save(make_config(permissions=Permissions(fs_outside_access=True)))
    ctx = commands.Context(store, manager, lambda *_: None, lambda _: False)
    task = _task(store)
    alias = "~/prefix desman list"
    _accept(store, _request(store, task, alias))
    target = str(home / "prefix desman list")
    rendered: list[str] = []

    def capture(value: Text | str) -> None:
        shown = ui._chat_renderable(value)
        assert isinstance(shown, (Text, str))
        rendered.append(shown.plain if isinstance(shown, Text) else shown)

    monkeypatch.setattr(ui, "out", capture)
    with ui.chat_output():
        assert ui.chat_hint(target) != target
        listed = commands._handover_list(ctx, commands.NoArgs())
        proposal = commands._handover_apply(ctx, commands.TaskArgs(task=task))
        assert proposal.question == "Apply these handovers? (No keeps them waiting)"
        outcome = proposal.apply()
    assert sum(target in line for line in rendered) == 2
    assert target not in str(listed.data)
    assert outcome.data == [{"op": "make_folder", "path": alias, "state": "applied"}]


def test_legacy_handover_review_evidence_uses_alias(store: Store, home: Path) -> None:
    task = _task(store)
    sub = _request(store, task, "Desktop/new")
    store.conn.execute(
        """
        UPDATE effects SET result_json = json_set(result_json, '$.output.resolved', ?)
        WHERE subtask_id = ?
        """,
        (str(home / "Desktop/new"), sub.id),
    )
    review = effects.evidence(store, sub)["tool_results"]
    assert review
    assert all("resolved" not in row["result"]["output"] for row in review)
    _accept(store, sub)
    [item] = handover.pending(store, task)
    assert item.path == "Desktop/new" and item.resolved is None


def test_apply_refuses_changed_alias_after_confirmation_preview(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "Desktop/new"))
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    assert item.resolved == str(home / "Desktop/new")
    monkeypatch.setattr(handover, "_folder", lambda root, name: root / "RedirectedDesktop")
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.state == "failed" and result.reason == "destination_changed"
    assert handover.pending(store, task)
    assert not (home / "RedirectedDesktop").exists()


def test_cli_permission_off_keeps_pending(tmp_path: Path, home: Path) -> None:
    manager = open_config()
    manager.save(make_config(language="ru", permissions=Permissions()))
    db_path = tmp_path / "separate-db" / "other.db"
    with closing(db.open_db(db_path)) as conn:
        other = Store(conn)
        task = _task(other)
        ref = other.short_id(task)
        _accept(other, _request(other, task, "~/later"))
        runner = CliRunner()
        args = ["handover", "--db", str(db_path)]
        listed = runner.invoke(cli, [*args, "--json", "list"])
        assert listed.exit_code == 0, listed.output
        assert ref in json.loads(listed.output)
        blocked = runner.invoke(cli, [*args, "apply", ref, "--yes"])
        assert blocked.exit_code == 1
        assert "Задача запросила передачу" in blocked.output
        assert "desman permissions --grant fs_outside_access" in blocked.output
        assert f"desman handover apply {ref}" in blocked.output
        assert handover.pending(other, task) and not (home / "later").exists()
        manager.save(make_config(permissions=Permissions(fs_outside_access=True)))
        applied = runner.invoke(cli, [*args, "--json", "apply", ref, "--yes"])
        assert applied.exit_code == 0, applied.output
        assert json.loads(applied.stdout)[0]["state"] == "applied"


@pytest.mark.parametrize("replacement", ["new", "different length", None])
def test_preview_checks_recorded_workspace_source(
    store: Store, home: Path, replacement: str | None
) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note.txt", "old")
    _accept(store, _request(store, task, "Desktop/note.txt", "note.txt"))
    if replacement is None:
        (workspace.root / "note.txt").unlink()
        workspace.root.rmdir()
        listed = handover_cli.list_output(store, as_json=True)
        assert listed[store.short_id(task)][0]["refusal"] == "source_missing"
        assert not workspace.root.exists()
    else:
        workspace.write("note.txt", replacement)
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    [decision] = handover.decide(store, requests, apply=True, allowed=True)
    if replacement is None:
        assert item.refusal == "source_missing" and item.size is None and item.sha256 is None
        assert (decision.state, decision.reason) == ("failed", "source_missing")
        assert not (home / "Desktop/note.txt").exists()
        assert not workspace.root.exists()
        assert handover.pending(store, task)
        assert not store.conn.execute("SELECT 1 FROM handovers").fetchone()
        assert operator.entries(store.conn)[-1].details["reason"] == "source_missing"
        Workspace(workspace_root_for(store.conn), task).write("note.txt", "old")
        [retried] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
        assert retried.state == "applied"
        assert not handover.pending(store, task)
        assert [entry.details["state"] for entry in operator.entries(store.conn)] == [
            "failed",
            "applied",
        ]
    else:
        assert item.refusal == "source_changed"
        assert (decision.state, decision.reason) == ("refused", "source_changed")
        assert not (home / "Desktop/note.txt").exists()
        assert not handover.pending(store, task)
        assert store.conn.execute("SELECT reason FROM handovers").fetchone()[0] == "source_changed"
        assert operator.entries(store.conn)[-1].details["reason"] == "source_changed"
        assert "The workspace source changed." in handover_cli.decision_lines([decision])[0]


def test_source_replaced_after_missing_source_preview(store: Store, home: Path) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note.txt", "old")
    _accept(store, _request(store, task, "Desktop/note.txt", "note.txt"))
    (workspace.root / "note.txt").unlink()
    [preview] = requests = handover.prepare(store, handover.pending(store, task))
    assert preview.refusal == "source_missing"
    workspace.write("note.txt", "new")
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert (result.state, result.reason) == ("refused", "source_changed")
    assert not handover.pending(store, task)
    assert not (home / "Desktop/note.txt").exists()


def test_temporary_task_handover_failure_stays_retryable_without_paths(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chats = Sessions(store.conn)
    session_id = chats.add(None, sessions.Role.USER, "temporary", temporary=True).session_id
    task = store.create_task(
        TaskSpec(
            goal="Create a folder",
            subtasks=[SubtaskSpec(description="Request a folder", acceptance_criteria="Requested")],
        ),
        session_id=session_id,
    )
    _accept(store, _request(store, task, "Desktop/new"))
    desktop = home / "Desktop"
    desktop.write_bytes(b"existing")
    [result] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    [entry] = operator.entries(store.conn)
    assert entry.details == {"op": "make_folder", "state": "failed", "reason": "not_folder"}
    [pending] = handover.pending(store, task)
    assert result.reason == pending.last_failure == "not_folder"
    [declined] = handover.decide(store, [pending], apply=False)
    assert declined.state == "declined"

    monkeypatch.setattr(sessions, "owner_is_gone", lambda owner: True)
    assert chats.sweep() == 1
    assert chats.messages(session_id) == []
    assert store.find_task(task)["id"] == task
    assert store.conn.execute("SELECT state FROM handovers").fetchone()[0] == "declined"
    assert not handover.pending(store, task)


def test_file_publish_retry_after_interruption(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note.txt", "hello")
    _accept(store, _request(store, task, "~/note.txt", "note.txt"))
    write = handover._write

    def interrupt(target: Path, source: BinaryIO | None, request: handover.Request) -> None:
        write(target, source, request)
        raise KeyboardInterrupt

    with monkeypatch.context() as scoped:
        scoped.setattr(handover, "_write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    dest = home / "note.txt"
    original = dest.stat()
    assert dest.read_bytes() == b"hello"
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    assert item.refusal is None
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert result.state == "applied"
    assert dest.stat().st_mtime_ns == original.st_mtime_ns
    assert not list(home.glob(".desman-handover-*.part"))


def test_publish_error_cleans_temp_and_records_safe_reason(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note.txt", "hello")
    _accept(store, _request(store, task, "~/note.txt", "note.txt"))
    secret = str(home / "private-directory")

    def fail(*args: object) -> None:
        raise OSError(errno.ENOSPC, "Disk full", secret)

    monkeypatch.setattr(handover, "_publish", fail)
    [result] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    assert (result.state, result.reason) == ("failed", "io_error")
    assert handover.pending(store, task)
    assert not store.conn.execute("SELECT 1 FROM handovers").fetchone()
    assert operator.entries(store.conn)[-1].details["reason"] == "io_error"
    [line] = handover_cli.decision_lines([result], aliases_only=True)
    assert "A file operation failed." in line and secret not in line
    assert not list(home.iterdir())


@pytest.mark.parametrize("winerror", [None, 1, 50])
def test_windows_publish_falls_back_to_no_overwrite_rename(
    home: Path, monkeypatch: pytest.MonkeyPatch, winerror: int | None
) -> None:
    calls: list[tuple[str, str]] = []

    class UnsupportedLink(OSError):
        winerror: int

    def no_links(src: str, dst: str) -> None:
        if calls:
            Path(dst).write_bytes(b"existing")
        if winerror is None:
            raise OSError(errno.ENOTSUP, "No hard links")
        error = UnsupportedLink(errno.EINVAL, "No hard links")
        error.winerror = winerror
        raise error

    def windows_rename(src: str, dst: str) -> None:
        calls.append((src, dst))
        if Path(dst).exists():
            raise FileExistsError(dst)
        Path(dst).write_bytes(Path(src).read_bytes())
        Path(src).unlink()

    workspace = Workspace(home.parent / "data" / "workspaces", "task")
    workspace.write("hello", "hello")
    workspace.write("different", "different")
    first = handover.request("place_file", "~/note.txt", workspace, "hello")
    second = handover.request("place_file", "~/raced.txt", workspace, "different")
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "supports_dir_fd", set())
    monkeypatch.setattr(os, "link", no_links)
    monkeypatch.setattr(os, "rename", windows_rename)
    target = home / "note.txt"
    with workspace.open_read("hello") as source:
        handover._write(target, source, first)
    assert target.read_bytes() == b"hello"
    with (
        workspace.open_read("different") as source,
        pytest.raises(handover.Refused, match="exists"),
    ):
        handover._write(home / "raced.txt", source, second)
    assert (home / "raced.txt").read_bytes() == b"existing"
    assert len(calls) == 2 and not list(home.glob(".desman-handover-*.part"))


def test_catalog_decline_with_permission_off(store: Store, home: Path) -> None:
    manager = open_config()
    config = make_config(permissions=Permissions())
    manager.save(config)
    parsed = commands.parse_line("permissions --grant fs_outside_access", config)
    assert parsed is not None
    entry, args = parsed
    assert entry.name == "permissions" and args == commands.PermissionArgs(
        grant=["fs_outside_access"]
    )
    ctx = commands.Context(store, manager, lambda *_: None, lambda _: False)
    task = _task(store)
    _accept(store, _request(store, task, "~/later"))
    outcome = commands._handover_decline(ctx, commands.TaskArgs(task=task)).apply()
    assert outcome.data == [{"op": "make_folder", "path": "~/later", "state": "declined"}]
    assert not handover.pending(store, task)
    assert not (home / "later").exists()


@pytest.mark.parametrize(
    "error", [errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS]
)
def test_exclusive_publish_when_hard_links_are_unavailable(
    home: Path, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="linux"))
    temp, final = home / "temp", home / "final"
    temp.write_bytes(b"copy me")

    def no_link(*args: object, **kwargs: object) -> None:
        raise OSError(error, "No hard links")

    monkeypatch.setattr(os, "link", no_link)
    final.write_bytes(b"keep me")
    with pytest.raises(FileExistsError):
        handover._publish(str(temp), str(final), None)
    assert final.read_bytes() == b"keep me"
    assert temp.read_bytes() == b"copy me"
    final.unlink()
    handover._publish(str(temp), str(final), None)
    assert final.read_bytes() == b"copy me"
    assert not temp.exists()


def test_windows_reserved_prefers_isreserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handover, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os.path, "isreserved", lambda part: part == "CON", raising=False)
    with pytest.raises(handover.Refused, match="bad_name"):
        handover.resolve("~/CON", "make_folder")


@pytest.mark.parametrize("answer", [True, False, None])
@pytest.mark.parametrize("page", [True, False])
def test_typed_apply_shows_preview_before_copy(
    store: Store, home: Path, monkeypatch: pytest.MonkeyPatch, answer: bool | None, page: bool
) -> None:
    open_config().save(make_config(permissions=Permissions(fs_outside_access=True)))
    task = _task(store)
    Workspace(workspace_root_for(store.conn), task).write("script.sh", "echo hello")
    _accept(store, _request(store, task, "~/script.sh", "script.sh"))
    target = home / "script.sh"
    windows = []
    shown: list[str] = []

    def confirm(question: str, *, default: bool | None) -> bool:
        assert not target.exists()
        preview = "\n".join([*shown, question])
        assert "(10 bytes, SHA-256" in preview
        assert f"to {target}" in preview
        assert f"Script or program: {target}" in preview
        assert "Your existing files are kept as they are." in preview
        windows.append(question)
        assert default is None
        if answer is None:
            raise ui.Cancelled
        return answer

    def capture(*items: Text | str) -> None:
        shown.extend(item.plain if isinstance(item, Text) else item for item in items)

    monkeypatch.setattr(ui, "out", capture)
    monkeypatch.setattr(ui, "warn", shown.append)
    monkeypatch.setattr(ui, "confirm", confirm)
    chat = Chat(Sessions(store.conn), background_tasks=page)
    results: list[str] = []
    monkeypatch.setattr(chat, "_result", lambda said, data, config: results.append(said))
    monkeypatch.setattr(ui, "note", shown.append)
    chat._slash(f"/handover apply {store.short_id(task)}")
    assert len(windows) == 1
    assert target.exists() is (answer is True)
    if answer is None:
        assert handover.pending(store, task)
        assert all(e.action != "operator_declined" for e in operator.entries(store.conn))
        assert results == [handover_cli.postponed(store.short_id(task))]
        assert shown[-1] == handover_cli.postponed(store.short_id(task))


@pytest.mark.parametrize("stale_type", ["file", "link", "folder"])
def test_request_temp_reused_without_following_links(
    store: Store, home: Path, stale_type: str
) -> None:
    task = _task(store)
    Workspace(workspace_root_for(store.conn), task).write("note.txt", "hello")
    _accept(store, _request(store, task, "~/note.txt", "note.txt"))
    [item] = requests = handover.prepare(store, handover.pending(store, task))
    stale = home / f".desman-handover-{item.request_id}.part"
    other = home / ".desman-handover-other.part"
    other.write_bytes(b"keep")
    if stale_type == "file":
        stale.write_bytes(b"partial")
    elif stale_type == "link":
        try:
            stale.symlink_to(other)
        except OSError:
            pytest.skip("This machine does not allow symlink creation")
    else:
        stale.mkdir()
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert other.read_bytes() == b"keep"
    if stale_type == "file":
        assert (result.state, result.reason) == ("applied", None)
        assert not stale.exists() and (home / "note.txt").read_bytes() == b"hello"
    else:
        assert (result.state, result.reason) == (
            ("refused", "link") if stale_type == "link" else ("failed", "exists")
        )
        assert stale.exists() and not (home / "note.txt").exists()


@pytest.mark.parametrize(
    ("error", "winerror", "state", "reason"),
    [
        (errno.ELOOP, None, "refused", "link"),
        (errno.EINVAL, 681, "refused", "link"),
        (errno.EINVAL, 1921, "refused", "link"),
        (errno.EINVAL, 4395, "refused", "link"),
        (errno.ENOTDIR, None, "failed", "not_folder"),
    ],
)
def test_apply_maps_filesystem_errors(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    error: int,
    winerror: int | None,
    state: str,
    reason: str,
) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "~/new"))
    requests = handover.prepare(store, handover.pending(store, task))

    def fail(*args: object) -> None:
        class FilesystemError(OSError):
            winerror: int

        exc = FilesystemError(error, "destination changed")
        if winerror is not None:
            exc.winerror = winerror
        raise exc

    monkeypatch.setattr(handover, "_write", fail)
    [result] = handover.decide(store, requests, apply=True, allowed=True)
    assert (result.state, result.reason) == (state, reason)
    assert bool(handover.pending(store, task)) == (state == "failed")


def test_early_refusal_has_no_resolved_path(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "Desktop/new"))
    monkeypatch.setattr(handover, "_folder", lambda home, name: home.parent / name)
    [result] = handover.decide(store, handover.pending(store, task), apply=True, allowed=True)
    assert (result.state, result.reason, result.resolved) == ("refused", "outside_home", None)
    assert store.conn.execute("SELECT resolved FROM handovers").fetchone()[0] is None


def test_run_prints_one_handover_hint(home: Path, tmp_path: Path) -> None:
    open_config().save(make_config(permissions=Permissions(fs_outside_access=True)))
    fake = tmp_path / "fake.json"
    fake.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "match": PLAN,
                        "steps": [
                            '{"subtasks":[{"description":"Deliver","acceptance_criteria":"Requested"}]}'
                        ],
                    },
                    {
                        "match": agents.EXECUTE,
                        "steps": [
                            '{"tool_calls":[{"tool":"make_folder","args":{"path":"~/first"}},'
                            '{"tool":"make_folder","args":{"path":"~/second"}}]}',
                            '{"summary":"Waiting for confirmation"}',
                        ],
                    },
                    {"match": agents.REVIEW, "steps": ['{"verdict":"accept"}']},
                ]
            }
        ),
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli, ["run", "Create folders", "--fake-llm", str(fake)])
    assert result.exit_code == 0, result.output
    with closing(db.open_db(db.default_db_path())) as conn:
        [row] = conn.execute("SELECT id FROM tasks")
        ref = Store(conn).short_id(row["id"])
    assert result.output.count("Waiting for handover confirmation:") == 2
    assert result.output.count(f"desman handover apply {ref}") == 1
    assert not (home / "first").exists() and not (home / "second").exists()


@pytest.mark.parametrize(
    "source, error",
    [
        ("missing", "source_missing"),
        ("folder", "source_invalid"),
        ("link", "source_invalid"),
    ],
)
def test_place_file_source_errors(store: Store, home: Path, source: str, error: str) -> None:
    workspace = Workspace(workspace_root_for(store.conn), _task(store))
    workspace.write("folder/note", "hello")
    workspace.write("file", "hello")
    if source == "link":
        try:
            (workspace.root / "link").symlink_to(workspace.root / "file")
        except OSError:
            pytest.skip("symlinks unavailable")
    toolbox = Toolbox(workspace, access=executor_access(frozenset({Permission.FS_OUTSIDE})))
    result = toolbox.call(ToolCall(tool="place_file", args={"path": "~/new", "source": source}))
    assert not result.ok and result.error == f"ToolError: {error}"


def test_reviewer_marks_changed_source_void(store: Store, home: Path) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note", "first")
    sub = _request(store, task, "~/note", "note")
    for row in effects.evidence(store, sub)["tool_results"]:
        assert "void" not in row["result"]["output"]
    workspace.write("note", "other")  # Same length, different digest.
    rows = effects.evidence(store, sub)["tool_results"]
    assert rows
    for row in rows:
        assert row["result"]["output"]["void"] == "source changed after the request"


@pytest.mark.parametrize("op", ["make_folder", "place_file"])
@pytest.mark.parametrize(
    "result", ["null", "{}", '{"ok": true, "output": {}}', '{"ok": true, "output": []}']
)
def test_reviewer_marks_malformed_handover_void(store: Store, op: str, result: str) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note", "hello")
    sub = _request(store, task, "~/note", "note" if op == "place_file" else None)
    store.conn.execute(
        "UPDATE effects SET result_json = ? WHERE subtask_id = ? AND tool = ?",
        (result, sub.id, op),
    )
    [call] = effects.evidence(store, sub)["tool_results"]
    assert call["result"]["output"] == {"void": "malformed request"}


def test_pending_without_home(store: Store, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task = _task(store)
    _accept(store, _request(store, task, "Desktop/new"))

    def no_home() -> Path:
        raise RuntimeError("no home")

    monkeypatch.setattr(Path, "home", no_home)
    [item] = handover.pending(store, task)
    assert item.path == "Desktop/new"


@pytest.mark.parametrize("retry", [False, True])
def test_master_requests_before_a_delegation_are_void(
    store: Store,
    home: Path,
    retry: bool,
) -> None:
    task = store.create_task(
        TaskSpec(
            goal="Deliver",
            subtasks=[
                SubtaskSpec(description="Deliver", acceptance_criteria="Requested", master=True)
            ],
        )
    )
    sub = store.claim("worker", task_id=task)
    assert sub and sub.lease_token
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note", "hello")
    journal = effects.Effects(store, sub.id, sub.lease_token)
    toolbox = Toolbox(
        workspace,
        access=executor_access(frozenset({Permission.FS_OUTSIDE})),
        journal=journal,
        record=lambda action, details: store.note(sub.id, Actor.EXECUTOR, action, details),
    )
    assert toolbox.call(ToolCall(tool="place_file", args={"path": "~/note", "source": "note"})).ok
    parts = store.delegate(
        sub.id,
        sub.lease_token,
        [SubtaskSpec(description=name, acceptance_criteria="Done") for name in ("A", "B")],
        "Do the parts",
    )
    for _ in parts:
        part = store.claim("worker", task_id=task)
        assert part and part.lease_token
        _accept(store, store.submit(part.id, part.lease_token, {"text": "Done"}))

    def submit_master() -> Subtask:
        resumed = store.claim("worker", task_id=task)
        assert resumed and resumed.id == sub.id and resumed.lease_token
        return store.submit(resumed.id, resumed.lease_token, {"text": "Pending confirmation"})

    reviewed = submit_master()
    # The resumed master never saw its earlier request, so it does not count (ADR 0023).
    assert not effects.evidence(store, reviewed)["tool_results"]
    if retry:
        store.record_failure(
            reviewed.id, S.REVIEW, Actor.REVIEWER, FailureKind.QUALITY, reason="retry"
        )
        reviewed = submit_master()
        assert not effects.evidence(store, reviewed)["tool_results"]
    _accept(store, reviewed)
    assert handover.pending(store, task) == []


@pytest.mark.parametrize("op", ["make_folder", "place_file"])
@pytest.mark.parametrize("path", ["~", "~/", "Desktop", "Desktop/", "~/Desktop", "~/Desktop/"])
def test_bare_alias_needs_a_name(op: handover.Operation, path: str) -> None:
    with pytest.raises(handover.Refused, match="bad_name"):
        handover.resolve(path, op)


@pytest.mark.parametrize("part", ["x" * 256, "é" * 128])
def test_long_component_is_refused(home: Path, part: str) -> None:
    with pytest.raises(handover.Refused, match="bad_name"):
        handover._destination(f"~/{part}", home)
    valid = "é" * 127 + "x"
    assert handover._destination(f"~/{valid}", home) == home / valid


def test_resolved_path_length_includes_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alias_home = home / "alias"
    real_home = home.joinpath(*(["x" * 230] * 4))
    resolve = Path.resolve
    monkeypatch.setattr(Path, "home", lambda: alias_home)
    monkeypatch.setattr(Path, "resolve", lambda p: real_home if p == alias_home else resolve(p))
    with pytest.raises(handover.Refused, match="bad_name"):
        handover.resolve(f"~/{'x' * 180}", "make_folder")


@pytest.mark.parametrize("create", [False, True])
def test_parent_fallback_refuses_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    monkeypatch.setattr(os, "supports_dir_fd", set())
    (home / "parent").write_text("existing", encoding="utf-8")
    with (
        pytest.raises(handover.Refused, match="not_folder"),
        handover._parent(home / "parent/child", create=create),
    ):
        pytest.fail("A file cannot be used as a parent")


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("tool", handover.TOOLS)
def test_diverged_resume_excludes_discarded_handovers(
    store: Store, repeat: bool, tool: str
) -> None:
    task = _task(store)
    claimed = store.claim("worker", task_id=task)
    assert claimed and claimed.lease_token
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("note", "hello")
    args = {"path": "~/current"}
    if tool == "place_file":
        args["source"] = "note"
    request = ToolCall(tool=tool, args=args)

    def toolbox(sub: Subtask, journal: effects.Effects) -> Toolbox:
        return Toolbox(
            workspace,
            access=executor_access(frozenset({Permission.FS_OUTSIDE})),
            journal=journal,
            record=lambda action, details: store.note(sub.id, Actor.EXECUTOR, action, details),
        )

    journal = effects.Effects(store, claimed.id, claimed.lease_token)
    original = toolbox(claimed, journal).call(request)
    assert original.ok
    [ref] = [effects._effect_ref(row) for row in store.effects(claimed.id, journal.execution)]
    store.recover_expired(abandoned=lambda _: True)
    resumed = store.claim("worker", task_id=task)
    assert resumed and resumed.lease_token
    journal = effects.Effects(store, resumed.id, resumed.lease_token)
    assert not effects.earlier_results(journal, resumed, workspace, 10000)
    # A continuation written by an older version could refer to the discarded call.
    store.note(resumed.id, Actor.EXECUTOR, "attempt_started", {"continuation": [ref]})
    tools = toolbox(resumed, journal)
    assert tools.call(
        ToolCall(tool="write_file", args={"path": "other", "content": "first call"})
    ).ok
    assert store.conn.execute("SELECT tool FROM discarded_effects").fetchone()[0] == tool
    assert all(
        item["tool"] != tool for item in effects.earlier_results(journal, resumed, workspace, 10000)
    )
    if repeat:
        assert tools.call(request).ok
    submitted = store.submit(resumed.id, resumed.lease_token, {"summary": "Finished"})
    calls = [
        call for call in effects.evidence(store, submitted)["tool_results"] if call["tool"] == tool
    ]
    _accept(store, submitted)
    requests = handover.pending(store, task)
    if repeat:
        [call] = calls
        [pending] = requests
        assert pending.request_id == call["result"]["output"]["request_id"]
        assert pending.request_id != original.output["request_id"]
    else:
        assert not calls and not requests


@pytest.mark.parametrize("entry", ["cli", "catalog", "chat"])
def test_protected_guard_blocks_handover_apply(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    manager = open_config()
    manager.save(make_config(permissions=Permissions(fs_outside_access=True)))
    data = tmp_path / "guard-data"
    data.mkdir()
    db_path = data / "guard.db"
    with closing(db.open_db(db_path)) as conn:
        store = Store(conn)
        task = _task(store)
        _accept(store, _request(store, task, "~/blocked"))
        ref = store.short_id(task)
        requests = handover.pending(store, task)
        changes = [
            protected.Change(
                path="handover.py", kind=protected.Kind.CHANGED, approved="a", current="b"
            )
        ]

        def block(*args: object) -> None:
            raise protected.Blocked(changes)

        shown = []
        if entry == "cli":
            monkeypatch.setattr(protected, "require", block)
            response = CliRunner().invoke(
                cli, ["handover", "apply", ref, "--db", str(db_path), "--yes"]
            )
            assert response.exit_code == 1
            shown.append(response.output)
        elif entry == "catalog":
            ctx = commands.Context(store, manager, lambda *_: None, lambda _: False)
            proposal = commands._handover_apply(ctx, commands.TaskArgs(task=ref))
            monkeypatch.setattr(protected, "require", block)
            with pytest.raises(click.ClickException) as error:
                proposal.apply()
            shown.append(error.value.format_message())
        else:
            chat = Chat(Sessions(conn))
            monkeypatch.setattr(chat, "_event", lambda message, _: shown.append(message))

            def confirm(*args: object, **kwargs: object) -> bool:
                monkeypatch.setattr(protected, "require", block)
                return True

            monkeypatch.setattr(chat, "_confirmed", confirm)
            chat._confirm_handovers(task, ref, requests)
        assert runs.blocked(changes) in shown[0]
        assert handover.pending(store, task) == requests
        assert not (home / "blocked").exists()
        [declined] = handover_cli.settle(store, requests, apply=False)
        assert declined.state == "declined"


def test_submit_after_replaying_only_prefix_discards_handover_tail(store: Store) -> None:
    task = _task(store)
    claimed = store.claim("worker", task_id=task)
    assert claimed and claimed.lease_token
    journal = effects.Effects(store, claimed.id, claimed.lease_token)
    access = executor_access(frozenset({Permission.FS_OUTSIDE}))
    tools = Toolbox(Workspace(workspace_root_for(store.conn), task), access=access, journal=journal)
    write = ToolCall(tool="write_file", args={"path": "note", "content": "hello"})
    assert tools.call(write).ok
    assert tools.call(ToolCall(tool="place_file", args={"path": "~/note", "source": "note"})).ok
    store.recover_expired(abandoned=lambda _: True)

    def resume(work: Work) -> Success:
        assert work.tools is not None
        assert work.tools.call(write).ok
        return Success(content={"text": "finished"})

    def review(submitted: Subtask, result: dict[str, Any] | None) -> Review:
        assert [row["tool"] for row in effects.evidence(store, submitted)["tool_results"]] == [
            "write_file"
        ]
        return Review(verdict=Verdict.ACCEPT)

    Coordinator(store, resume, review, access=access).run(task)
    assert store.get_subtask(claimed.id).status is S.DONE
    assert handover.pending(store, task) == []
    assert store.conn.execute("SELECT tool FROM discarded_effects").fetchone()[0] == "place_file"


def test_handover_hashes_sources_in_chunks_and_checks_size_first(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _task(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    content = "x" * (3 * 64 * 1024)
    workspace.write("note", content)
    open_read = Workspace.open_read
    reads = []

    class BoundedReader:
        def __init__(self, source: BinaryIO) -> None:
            self.source = source

        def fileno(self) -> int:
            return self.source.fileno()

        def read(self, size: int) -> bytes:
            assert 0 < size <= 64 * 1024
            reads.append(size)
            return self.source.read(size)

    @contextmanager
    def bounded(workspace: Workspace, path: str) -> Iterator[BoundedReader]:
        with open_read(workspace, path) as source:
            yield BoundedReader(source)

    monkeypatch.setattr(Workspace, "open_read", bounded)
    sub = _request(store, task, "~/note", "note")
    assert len(reads) >= 3
    _accept(store, sub)
    pending = handover.pending(store, task)
    reads.clear()
    [prepared] = handover.prepare(store, pending)
    assert prepared.sha256 == sha256(content.encode()).hexdigest()
    assert len(reads) >= 3
    workspace.write("note", "different size")
    reads.clear()
    [changed] = handover.prepare(store, pending)
    assert changed.refusal == "source_changed"
    assert reads == []


def test_cli_handover_preview_uses_literal_ui_output(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_config().save(make_config(permissions=Permissions(fs_outside_access=True)))
    with closing(db.open_db(db.default_db_path())) as conn:
        store = Store(conn, clock=clock)
        task = _task(store)
        _accept(store, _request(store, task, "~/made"))
    literal = "desman handover list"
    monkeypatch.setattr(handover_cli, "preview", lambda requests: ([literal], [literal]))
    monkeypatch.setattr(handover_cli, "t", lambda message: literal)
    shown = []
    monkeypatch.setattr(ui, "out", lambda item: shown.append(("out", ui.chat_hint(item.plain))))
    monkeypatch.setattr(ui, "warn", lambda text: shown.append(("warn", ui.chat_hint(text))))
    monkeypatch.setattr(ui, "note", lambda text: shown.append(("note", ui.chat_hint(text))))

    with ui.chat_output():
        assert ui.chat_hint(literal) != literal
        handover_cli._decide(task, None, apply=True, as_json=False)
    assert shown == [("out", literal), ("warn", literal), ("note", literal)]


def test_yes_looks_again_after_the_person_fixed_what_the_window_warned_of(
    store: Store, home: Path
) -> None:
    task = _task(store)
    Workspace(workspace_root_for(store.conn), task).write("note.txt", "new")
    _accept(store, _request(store, task, "~/note.txt", "note.txt"))
    target = home / "note.txt"
    target.write_text("old")
    [shown] = handover.prepare(store, handover.pending(store, task))
    assert shown.refusal == "exists"  # what the window warned of
    target.unlink()  # the person moves the old file away, then says yes
    [decision] = handover.decide(store, [shown], apply=True, allowed=True)
    assert decision.state == "applied"
    assert target.read_text() == "new"


@pytest.mark.parametrize("allowed", [True, False])
def test_folder_task_reaches_confirmation(store: Store, home: Path, allowed: bool) -> None:
    task = store.create_task(
        TaskSpec(
            goal="Make a folder",
            subtasks=[
                SubtaskSpec(
                    description="Make a folder",
                    acceptance_criteria="It exists on the desktop",
                    runs_code=allowed,
                )
            ],
        )
    )

    def execute(work: Work) -> Success | Failure:
        if not allowed:
            return Failure(
                kind=FailureKind.QUALITY, reason="needs the fs_outside_access permission"
            )
        assert work.tools is not None
        assert work.tools.call(ToolCall(tool="make_folder", args={"path": "Desktop/x"})).ok
        return Success(content={"summary": "Waiting for confirmation"})

    def review(submitted: Subtask, result: dict[str, Any] | None) -> Review:
        raise AssertionError("a folder request needs no model review")

    granted = {Permission.FS_OUTSIDE} if allowed else set()
    access = executor_access(frozenset(granted | {Permission.SHELL}))
    Coordinator(store, execute, review, access=access).run(task)
    [sub] = store.list_subtasks(task)
    if allowed:
        assert sub.status is S.DONE
        assert [r.path for r in handover.pending(store, task)] == ["Desktop/x"]
    else:
        assert sub.status is S.NEEDS_HUMAN and sub.attempts.quality == 0
    assert store.find_subtask(f"{task}/1").id == sub.id


@pytest.mark.parametrize("extra", ["bad_folder", "file"])
def test_folder_with_other_work_is_reviewed(store: Store, home: Path, extra: str) -> None:
    task = _task(store)
    reviewed: list[str] = []

    def execute(work: Work) -> Success:
        assert work.tools is not None
        assert work.tools.call(ToolCall(tool="make_folder", args={"path": "Desktop/x"})).ok
        if extra == "file":
            call = ToolCall(tool="write_file", args={"path": "n", "content": "1"})
        else:
            call = ToolCall(tool="make_folder", args={"path": "Desktop/.hidden"})
        work.tools.call(call)
        return Success(content={"summary": "Waiting for confirmation"})

    def review(submitted: Subtask, result: dict[str, Any] | None) -> Review:
        reviewed.append(submitted.id)
        return Review(verdict=Verdict.ACCEPT)

    access = executor_access(frozenset({Permission.FS_OUTSIDE}))
    Coordinator(store, execute, review, access=access).run(task)
    assert reviewed
