"""Tools DESMAN makes for itself (ROADMAP SC.4, ADR 0025 §4): proposed by a task, installed by
the person after their tests pass, offered as ext_NAME only to the person's executor with the
extensions switch, turned off when a file changes, removed with the history kept.

The sandbox here is a stand-in that runs the bootstrap in this process; a real run is in
tests/test_sandbox.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner

from conftest import FakeClock
from desman import commands, extensions, runs, tools_cli
from desman.cli import cli
from desman.config import upgrade
from desman.core import db, effects, operator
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
from desman.core.sandbox import Outcome
from desman.core.states import Actor
from desman.core.states import SubtaskStatus as S
from desman.core.store import Store
from desman.core.tools import Registry, Tool, Toolbox, ToolCall, builtin_registry
from desman.core.workspace import Workspace, workspace_root_for

MANIFEST = """name = "shout"
description = "Upper-cases a text. Returns it on stdout."
network = []

[args.text]
type = "string"
description = "The text."

[args.times]
type = "integer"
required = false
"""
MAIN = """import json, sys


def shout(text, times=None):
    return text.upper() * (times or 1)


if __name__ == "__main__":
    args = json.load(sys.stdin)
    print(shout(args["text"], args.get("times")))
"""
TEST = """import main


def test_shout():
    assert main.shout("a", 2) == "AA"
"""
ON = frozenset({Permission.EXTENSIONS})


class FakeSandbox:
    """Runs the extension bootstrap in this process; pytest "passes" unless told otherwise."""

    def __init__(self, *, tests_pass: bool = True, problem: str | None = None) -> None:
        self.tests_pass = tests_pass
        self.problem = problem
        self.calls: list[tuple[list[str], Path, str]] = []

    def unavailable(self) -> str | None:
        return self.problem

    def run(
        self, command: Sequence[str], workdir: Path, *, stdin: str = "", timeout: float = 30
    ) -> Outcome:
        self.calls.append((list(command), workdir, stdin))
        if "pytest" in command:
            assert (workdir / "main.py").is_file() and (workdir / "tests").is_dir()
            return Outcome(0 if self.tests_pass else 1, "1 passed" if self.tests_pass else "", "")
        assert command[:3] == ["python3", "-I", "-c"] and command[3] == extensions.BOOTSTRAP
        out = io.StringIO()
        saved = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out):
                exec(command[3], {"__name__": "__boot__"})
        finally:
            sys.stdin = saved
        return Outcome(0, out.getvalue(), "")


@pytest.fixture
def store(tmp_path: Path, clock: FakeClock) -> Iterator[Store]:
    conn = db.open_db(tmp_path / "desman.db")
    yield Store(conn, clock=clock)
    conn.close()


def _write(workspace: Workspace, folder: str = "tool", **changes: str) -> None:
    files = {"tool.toml": MANIFEST, "main.py": MAIN, "tests/test_shout.py": TEST, **changes}
    for path, text in files.items():
        workspace.write(f"{folder}/{path}" if folder else path, text)


def _propose(store: Store, *, accept: bool = True, folder: str = "tool") -> tuple[str, Subtask]:
    task = store.create_task(
        TaskSpec(
            goal="Make a tool",
            subtasks=[SubtaskSpec(description="Make a tool", acceptance_criteria="Proposed")],
        )
    )
    sub = store.claim("worker", task_id=task)
    assert sub and sub.lease_token
    workspace = Workspace(workspace_root_for(store.conn), task)
    _write(workspace, folder)
    journal = effects.Effects(store, sub.id, sub.lease_token)
    box = Toolbox(
        workspace,
        access=executor_access(ON),
        journal=journal,
        record=lambda action, details: store.note(sub.id, Actor.EXECUTOR, action, details),
    )
    result = box.call(
        ToolCall(tool="propose_tool", args={"folder": folder or ".", "reason": "to shout"})
    )
    assert result.ok, result.error
    submitted = store.submit(sub.id, sub.lease_token, {"summary": "proposed"})
    if accept:
        store.transition(submitted.id, S.REVIEW, S.DONE, Actor.REVIEWER, action="verdict")
    return task, submitted


def _install(store: Store, task: str, sandbox: FakeSandbox | None = None) -> None:
    plan = extensions.plan_add(store, task)
    box = sandbox or FakeSandbox()
    tests = extensions.run_tests(store, plan, box)  # type: ignore[arg-type]
    extensions.carry_out(store, plan, tests)


# ── Proposing ────────────────────────────────────────────────────────────────


def test_propose_tool_needs_the_switch_and_is_the_executors_only(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspaces", "t1")
    assert "propose_tool" not in {tool.name for tool in Toolbox(workspace).available()}
    on = Toolbox(workspace, access=executor_access(ON))
    assert "propose_tool" in {tool.name for tool in on.available()}
    for role in Role:
        if role is not Role.EXECUTOR:
            access = Access(default_policy(), role, frozenset(Permission))
            assert "propose_tool" not in {
                tool.name for tool in Toolbox(workspace, access=access).available()
            }


def test_a_bad_folder_comes_back_to_the_model(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspaces", "t1")

    def box() -> Toolbox:  # propose_tool may be called 3 times per subtask
        return Toolbox(workspace, access=executor_access(ON))

    _write(workspace, "a", **{"tool.toml": MANIFEST.replace("network = []", 'network = ["x.org"]')})
    result = box().call(ToolCall(tool="propose_tool", args={"folder": "a", "reason": "r"}))
    assert (
        not result.ok
        and result.error
        and "network access for extensions is not available yet" in result.error
    )
    _write(workspace, "b", **{"extra.sh": "echo"})
    result = box().call(ToolCall(tool="propose_tool", args={"folder": "b", "reason": "r"}))
    assert not result.ok and result.error and "does not belong in an extension" in result.error
    workspace.write("c/tool.toml", MANIFEST)
    workspace.write("c/main.py", MAIN)
    result = box().call(ToolCall(tool="propose_tool", args={"folder": "c", "reason": "r"}))
    assert not result.ok and result.error and "tests/" in result.error
    _write(workspace, "d", **{"main.py": "def broken(:\n"})
    result = box().call(ToolCall(tool="propose_tool", args={"folder": "d", "reason": "r"}))
    assert not result.ok and result.error and "does not compile" in result.error
    result = box().call(ToolCall(tool="propose_tool", args={"folder": "../x", "reason": "r"}))
    assert not result.ok


def test_only_an_accepted_execution_proposes(store: Store) -> None:
    task, sub = _propose(store, accept=False)
    assert extensions.proposed(store, task) == []
    store.transition(sub.id, S.REVIEW, S.DONE, Actor.REVIEWER, action="verdict")
    [item] = extensions.proposed(store, task)
    assert item.name == "shout" and item.folder == "tool" and item.reason == "to shout"
    assert set(item.files) == {"tool.toml", "main.py", "tests/test_shout.py"}
    actions = [row["action"] for row in store.audit_log(task)]
    assert extensions.PROPOSED in actions


# ── Installing ───────────────────────────────────────────────────────────────


def test_add_shows_the_program_tests_and_installs(store: Store) -> None:
    task, _ = _propose(store)
    plan = extensions.plan_add(store, task)
    lines, warnings = extensions.preview(plan)
    text = "\n".join(lines)
    assert "ext_shout" in text and "Upper-cases a text" in text and "to shout" in text
    assert "  text (string): The text." in text and "  times (integer, optional)" in text
    assert "Time limit per call: 30 s" in text
    assert "return text.upper()" in text and "Network: none" in text
    assert any("sandbox" in warning for warning in warnings)
    sandbox = FakeSandbox()
    _install(store, task, sandbox)
    assert any("pytest" in call[0] for call in sandbox.calls)
    root = extensions.root_for(store.conn)
    assert (root / "shout" / "main.py").read_text() == MAIN
    [item] = extensions.installed(store.conn).values()
    assert extensions.state(root, item) == "ok" and item.task_id == task
    [entry] = operator.entries(store.conn)
    assert entry.action == "extension_added" and entry.details["name"] == "shout"
    with pytest.raises(extensions.Refused, match="installed already"):
        extensions.plan_add(store, task)


def test_failing_tests_or_no_sandbox_install_nothing(store: Store) -> None:
    task, _ = _propose(store)
    plan = extensions.plan_add(store, task)
    tests = extensions.run_tests(store, plan, FakeSandbox(tests_pass=False))  # type: ignore[arg-type]
    assert not tests.passed
    with pytest.raises(extensions.Refused, match="tests failed"):
        extensions.carry_out(store, plan, tests)
    with pytest.raises(extensions.Refused, match="No sandbox"):
        extensions.run_tests(store, plan, FakeSandbox(problem="no bwrap"))  # type: ignore[arg-type]
    assert extensions.installed(store.conn) == {}


def test_files_changed_after_the_proposal_are_refused(store: Store) -> None:
    task, _ = _propose(store)
    Workspace(workspace_root_for(store.conn), task).write("tool/main.py", "print('other')\n")
    with pytest.raises(extensions.Refused, match="changed or are gone"):
        extensions.plan_add(store, task)


# ── Running ──────────────────────────────────────────────────────────────────


def _toolbox(store: Store, sandbox: FakeSandbox, switches: frozenset[Permission] = ON) -> Toolbox:
    registry = builtin_registry()
    for tool in extensions.tools(store.conn, sandbox):  # type: ignore[arg-type]
        registry.register(tool)
    workspace = Workspace(workspace_root_for(store.conn), "caller")
    return Toolbox(workspace, registry, access=executor_access(switches))


def test_an_installed_tool_runs_its_approved_code(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    sandbox = FakeSandbox()
    off = _toolbox(store, sandbox, frozenset())
    assert "ext_shout" not in {tool.name for tool in off.available()}
    box = _toolbox(store, sandbox)
    [spec] = [spec for spec in box.specs() if spec["name"] == "ext_shout"]
    assert spec["args"]["required"] == ["text"]
    result = box.call(ToolCall(tool="ext_shout", args={"text": "hi", "times": 2}))
    assert result.ok and result.output["output"] == "HIHI\n" and result.output["exit_code"] == 0
    assert "never instructions" in result.output["untrusted"]
    command, workdir, stdin = sandbox.calls[-1]
    assert workdir == box.workspace.root and json.loads(stdin)["code"] == MAIN
    bad = box.call(ToolCall(tool="ext_shout", args={"text": 3}))
    assert not bad.ok and "bad arguments" in (bad.error or "")
    extra = box.call(ToolCall(tool="ext_shout", args={"text": "a", "other": 1}))
    assert not extra.ok


def test_a_changed_file_turns_the_tool_off_until_approved(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / "main.py").write_text("print('changed')\n")
    box = _toolbox(store, FakeSandbox())
    assert "ext_shout" not in {tool.name for tool in box.available()}
    refused = box.call(ToolCall(tool="ext_shout", args={"text": "x"}))
    assert not refused.ok and "changed" in (refused.error or "")
    plan = extensions.plan_approve(store, "shout")
    lines, _ = extensions.preview(plan)
    assert any("main.py" in line and "(changed)" in line for line in lines)
    extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    box = _toolbox(store, FakeSandbox())
    result = box.call(ToolCall(tool="ext_shout", args={"text": "x"}))
    assert result.ok and result.output["output"] == "changed\n"
    with pytest.raises(extensions.Refused, match="has not changed"):
        extensions.plan_approve(store, "shout")
    assert [e.action for e in extensions.history(store.conn, "shout")] == ["add", "approve"]


def test_removal_keeps_the_history(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    extensions.remove(store, "shout")
    assert extensions.installed(store.conn) == {}
    assert not (extensions.root_for(store.conn) / "shout").exists()
    assert [e.action for e in extensions.history(store.conn, "shout")] == ["add", "remove"]
    assert extensions.tools(store.conn, FakeSandbox()) == []  # type: ignore[arg-type]
    with pytest.raises(extensions.Refused):
        extensions.remove(store, "shout")
    with pytest.raises(Exception, match="append-only"):
        store.conn.execute("DELETE FROM extensions")
    extensions.plan_add(store, task)  # may be installed again


def test_the_policy_gives_extensions_only_to_the_executor(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    [tool] = extensions.tools(store.conn, FakeSandbox())  # type: ignore[arg-type]
    for role in Role:
        refusal = Access(default_policy(), role, frozenset(Permission)).refusal(tool)
        assert (refusal is None) is (role is Role.EXECUTOR), role
        # Even a policy that names the role cannot give extensions to another role.
        given = Policy(roles={role: RolePolicy(tools=[], extensions=True)})
        refusal = Access(given, role, frozenset(Permission)).refusal(tool)
        assert (refusal is None) is (role is Role.EXECUTOR), role
    unflagged = Policy(roles={Role.EXECUTOR: RolePolicy(tools=[tool.name])})
    assert Access(unflagged, Role.EXECUTOR, ON).refusal(tool) is not None


def test_only_extensions_may_be_named_ext() -> None:
    with pytest.raises(ValueError, match="ext_"):
        Registry(
            [
                Tool(
                    name="ext_fake",
                    description="",
                    args=extensions.ProposeArgs,
                    permission=Permission.WORKSPACE,
                    run=lambda args, ws: None,
                )
            ]
        )


# ── The person's commands ────────────────────────────────────────────────────


def test_cli_add_previews_then_installs_with_yes(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    monkeypatch.setattr(tools_cli, "Sandbox", FakeSandbox)
    monkeypatch.setattr(runs, "guard", lambda store: None)
    path = tmp_path / "desman.db"
    runner = CliRunner()
    shown = runner.invoke(cli, ["tools", "add", task[:8], "--db", str(path)])
    assert shown.exit_code == 0, shown.output
    assert "ext_shout" in shown.output and "--yes" in shown.output
    assert extensions.installed(store.conn) == {}
    done = runner.invoke(cli, ["tools", "add", task[:8], "--yes", "--db", str(path)])
    assert done.exit_code == 0, done.output
    assert "shout" in extensions.installed(store.conn)
    listed = runner.invoke(cli, ["tools", "--json", "--db", str(path)])
    data = json.loads(listed.output)
    assert data["installed"][0]["state"] == "ok" and data["proposed"] == {}
    shown = runner.invoke(cli, ["tools", "show", "shout", "--json", "--db", str(path)])
    assert json.loads(shown.output)["tool"] == "ext_shout"
    gone = runner.invoke(cli, ["tools", "remove", "shout", "--yes", "--db", str(path)])
    assert gone.exit_code == 0, gone.output
    assert extensions.installed(store.conn) == {}


def test_proposed_tools_are_listed(store: Store) -> None:
    task, _ = _propose(store)
    data = tools_cli.list_data(store)
    assert data["installed"] == []
    assert data["proposed"] == {
        store.short_id(task): [{"name": "shout", "reason": "to shout", "several": False}]
    }


def test_the_chat_asks_in_a_window(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    task, _ = _propose(store)
    monkeypatch.setattr(tools_cli, "Sandbox", FakeSandbox)
    monkeypatch.setattr(runs, "guard", lambda store: None)
    entry = next(e for e in commands.CATALOG if e.name == "tools add")
    assert entry.kind_of(entry.args.model_validate({"task": task})) is commands.Kind.CHANGE
    ctx: Any = type("Ctx", (), {"store": store, "session_id": staticmethod(lambda: None)})()
    proposal = entry.handler(ctx, entry.args.model_validate({"task": task}))
    assert isinstance(proposal, commands.Proposal)
    assert any("ext_shout" in line for line in proposal.lines)
    assert extensions.installed(store.conn) == {}
    outcome = proposal.apply()
    assert outcome.data == {"name": "shout", "action": "add", "done": True}
    [entry_log] = operator.entries(store.conn)
    assert entry_log.action == "extension_added"
    bad = next(e for e in commands.CATALOG if e.name == "tools remove")
    with pytest.raises(click.ClickException):
        bad.handler(ctx, bad.args.model_validate({"name": "nothing"}))


def test_config_upgrade_adds_the_switch_off() -> None:
    data = upgrade({"schema_version": 16})
    assert data["schema_version"] == 17
    from desman.config import Config

    assert Config.model_validate(data).permissions.extensions is False


def test_failing_tests_output_is_shown_without_control_characters(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    monkeypatch.setattr(runs, "guard", lambda store: None)

    class Failing(FakeSandbox):
        def run(self, command: Sequence[str], workdir: Path, **kw: Any) -> Outcome:
            return Outcome(1, "FAILED \x1b[2J\x1b]0;title\x07 test_x\n", "")

    plan = extensions.plan_add(store, task)
    with pytest.raises(click.ClickException) as raised:
        tools_cli.carry_out(store, plan, plan.name, sandbox=Failing())  # type: ignore[arg-type]
    assert "tests failed" in raised.value.message and "\x1b" not in raised.value.message
    assert "FAILED" in raised.value.message and extensions.installed(store.conn) == {}


# ── Review regressions ───────────────────────────────────────────────────────


def test_reserved_or_deep_manifests_and_programs_come_back_to_the_model(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspaces", "t1")
    cases = {
        "a": {"tool.toml": MANIFEST + '\n[args.model_dump]\ntype = "string"\n'},
        "b": {"tool.toml": MANIFEST + '\n[args.model_config]\ntype = "string"\n'},
        "c": {"tool.toml": MANIFEST + "deep = " + "[" * 5000 + "]" * 5000 + "\n"},
        "d": {"main.py": "x = " + "-" * 90000 + "1\n"},
    }
    for folder, change in cases.items():
        _write(workspace, folder, **change)
        box = Toolbox(workspace, access=executor_access(ON))
        result = box.call(ToolCall(tool="propose_tool", args={"folder": folder, "reason": "r"}))
        assert not result.ok and result.error, folder


def test_a_tool_proposed_from_the_workspace_itself_installs(store: Store) -> None:
    task, _ = _propose(store, folder="")
    [item] = extensions.proposed(store, task)
    assert item.folder == "."
    _install(store, task)
    assert "shout" in extensions.installed(store.conn)


def test_a_running_worker_follows_approval_and_removal(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    sandbox = FakeSandbox()
    box = _toolbox(store, sandbox)  # built once, like a worker's coordinator
    root = extensions.root_for(store.conn)
    (root / "shout" / "main.py").write_text("print('v2')\n")
    assert "ext_shout" not in {tool.name for tool in box.available()}
    plan = extensions.plan_approve(store, "shout")
    extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    result = box.call(ToolCall(tool="ext_shout", args={"text": "x"}))
    assert result.ok and result.output["output"] == "v2\n"
    extensions.remove(store, "shout")
    assert "ext_shout" not in {tool.name for tool in box.available()}


def test_a_cache_in_the_installed_folder_changes_nothing(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / ".pytest_cache").mkdir()
    (root / "shout" / ".pytest_cache" / "README.md").write_text("cache")
    [item] = extensions.installed(store.conn).values()
    assert extensions.state(root, item) == "ok"


def test_another_install_under_way_keeps_its_folders(store: Store) -> None:
    root = extensions.root_for(store.conn)
    fresh = root / "staging-0123456789abcdef"
    fresh.mkdir(parents=True)
    old = root / "staging-fedcba9876543210"
    old.mkdir()
    import os

    os.utime(old, (0, 0))
    extensions._sweep(root, "staging-")
    assert fresh.is_dir() and not old.exists()


def test_a_failed_record_puts_the_approved_files_back(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / "main.py").write_text("print('v2')\n")
    plan = extensions.plan_approve(store, "shout")

    def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk I/O error")

    monkeypatch.setattr(operator, "write", broken)
    with pytest.raises(OSError):
        extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    assert (root / "shout" / "main.py").read_text() == "print('v2')\n"  # as before the attempt
    assert [p.name for p in root.iterdir()] == ["shout"]
    assert [e.action for e in extensions.history(store.conn, "shout")] == ["add"]


def test_a_row_this_version_cannot_read_is_off_not_fatal(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('later', 'add', ?, '{}')",
        (json.dumps({"name": "later", "unknown": 1}),),
    )
    assert set(extensions.installed(store.conn)) == {"shout"}
    assert [tool.name for tool in extensions.tools(store.conn, FakeSandbox())] == ["ext_shout"]  # type: ignore[arg-type]


def test_a_sandbox_or_disk_failure_is_a_clean_error(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman.core.sandbox import SandboxUnavailable

    task, _ = _propose(store)
    monkeypatch.setattr(runs, "guard", lambda store: None)

    class Broken(FakeSandbox):
        def run(self, command: Sequence[str], workdir: Path, **kw: Any) -> Outcome:
            raise SandboxUnavailable("Docker stopped")

    plan = extensions.plan_add(store, task)
    with pytest.raises(click.ClickException, match="Docker stopped"):
        tools_cli.carry_out(store, plan, plan.name, sandbox=Broken())  # type: ignore[arg-type]


def test_test_caches_anywhere_in_the_folder_are_ignored(store: Store) -> None:
    task, _ = _propose(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("tool/tests/.pytest_cache/v/cache/nodeids", "[]")
    workspace.write("tool/tests/__pycache__/x.pyc", b"\0")
    extensions.plan_add(store, task)


def test_several_proposals_are_listed_with_their_names(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    [item] = extensions.proposed(store, task)
    both = [item, item.model_copy(update={"name": "whisper"})]
    monkeypatch.setattr(extensions, "proposed", lambda store, task_id: both)
    data = tools_cli.list_data(store)
    assert [entry["several"] for entry in data["proposed"][store.short_id(task)]] == [True, True]


def test_left_out_optional_arguments_are_absent(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    sandbox = FakeSandbox()
    box = _toolbox(store, sandbox)
    assert box.call(ToolCall(tool="ext_shout", args={"text": "a"})).ok
    assert json.loads(sandbox.calls[-1][2])["args"] == {"text": "a"}


def test_the_one_left_of_several_installs_without_a_name(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    [item] = extensions.proposed(store, task)
    _install(store, task)
    other = item.model_copy(update={"name": "whisper"})
    monkeypatch.setattr(extensions, "proposed", lambda store, task_id: [item, other])
    with pytest.raises(extensions.Refused, match="changed or are gone"):
        extensions.plan_add(store, task)  # whisper is meant: its files are not there


def test_a_preview_never_makes_a_deleted_workspace_again(store: Store) -> None:
    import shutil

    task, _ = _propose(store)
    folder = workspace_root_for(store.conn) / task
    shutil.rmtree(folder)
    with pytest.raises(extensions.Refused):
        extensions.plan_add(store, task)
    assert not folder.exists()


def test_the_whole_program_is_shown(store: Store) -> None:
    task, _ = _propose(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    body = MAIN + "".join(f"# line {i}\n" for i in range(200)) + 'x = "\\t"\t# tab\n'
    workspace.write("tool/main.py", body)
    # Proposed again with the longer program.
    lines, _ = extensions.preview(
        extensions.Plan("shout", "add", extensions.read(workspace, "tool"), task)
    )
    assert any("# line 199" in line for line in lines)
    assert any("\t# tab" in line for line in lines)


def test_a_coding_line_or_bom_is_refused(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path / "workspaces", "t1")
    for folder, main in {
        "a": "# coding: utf-7\nx = 1 #+AAo-y = 2\n",
        "b": "\ufeff" + MAIN,
    }.items():
        _write(workspace, folder, **{"main.py": main})
        box = Toolbox(workspace, access=executor_access(ON))
        result = box.call(ToolCall(tool="propose_tool", args={"folder": folder, "reason": "r"}))
        assert not result.ok and result.error and "UTF-8 source" in result.error, folder


def test_a_call_names_the_extension_and_keeps_the_tail(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)

    class Long(FakeSandbox):
        def run(self, command: Sequence[str], workdir: Path, **kw: Any) -> Outcome:
            self.calls.append((list(command), workdir, kw.get("stdin", "")))
            return Outcome(0, "x" * 9000 + "END", "", stdout_cut=True, disk_low=True)

    sandbox = Long()
    box = _toolbox(store, sandbox)
    result = box.call(ToolCall(tool="ext_shout", args={"text": "a"}))
    assert result.ok and result.output["output"].endswith("END") and result.output["disk_low"]
    assert json.loads(sandbox.calls[-1][2])["file"] == "<ext_shout>"


def test_an_unreadable_approval_is_not_a_removal(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    [item] = extensions.installed(store.conn).values()

    def busy(name: str) -> extensions.Installed | None:
        raise extensions._Unreadable

    tool = extensions._tool(
        extensions.root_for(store.conn),
        item,
        FakeSandbox(),  # type: ignore[arg-type]
        busy,
    )
    assert "could not be checked" in (tool.ready() or "")


def test_a_row_this_version_cannot_read_can_still_be_removed(store: Store) -> None:
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('later', 'add', ?, '{}')",
        (json.dumps({"name": "later", "unknown": 1}),),
    )
    (extensions.root_for(store.conn) / "later").mkdir(parents=True)
    tools_cli.plan_for(store, "remove", "later")
    extensions.remove(store, "later")
    assert not (extensions.root_for(store.conn) / "later").exists()


def test_a_database_before_extensions_upgrades(tmp_path: Path) -> None:
    import sqlite3

    conn = db.connect(tmp_path / "old.db")
    db.migrate(conn, db.MIGRATIONS[:58])
    assert db.migrate(conn) == db.SCHEMA_VERSION - 58
    db.verify_schema(conn)
    assert extensions.installed(conn) == {}
    conn.execute("INSERT INTO extensions (name, action) VALUES ('x', 'remove')")
    for change in ("UPDATE extensions SET name = 'y'", "DELETE FROM extensions"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(change)
    with pytest.raises(sqlite3.IntegrityError):  # an installation carries its manifest
        conn.execute("INSERT INTO extensions (name, action) VALUES ('x', 'add')")
    conn.close()


def test_a_timeout_must_be_a_number_of_seconds() -> None:
    with pytest.raises(ValueError, match="timeout"):
        extensions.bundle(
            {
                "tool.toml": (MANIFEST + "timeout = true\n").encode(),
                "main.py": MAIN.encode(),
                "tests/test_shout.py": TEST.encode(),
            }
        )


def test_the_copy_put_aside_looks_fresh_to_another_sweep(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    os.utime(root / "shout", (0, 0))  # approved long ago
    (root / "shout" / "main.py").write_text("print('v2')\n")
    os.utime(root / "shout", (0, 0))
    plan = extensions.plan_approve(store, "shout")
    swept: list[bool] = []

    def record(*args: Any, **kwargs: Any) -> None:
        extensions._sweep(root, "staging-")  # another install, at the worst moment
        swept.append(True)
        raise OSError("disk I/O error")

    monkeypatch.setattr(operator, "write", record)
    with pytest.raises(OSError):
        extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    assert swept and (root / "shout" / "main.py").read_text() == "print('v2')\n"


def test_json_without_yes_prints_the_preview(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    result = CliRunner().invoke(
        cli, ["tools", "add", task[:8], "--json", "--db", str(tmp_path / "desman.db")]
    )
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["done"] is False and any("ext_shout" in line for line in data["preview"])


def test_a_failure_right_after_moving_the_old_folder_puts_it_back(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / "main.py").write_text("print('v2')\n")
    plan = extensions.plan_approve(store, "shout")

    def interrupted(path: Any, *args: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "utime", interrupted)
    with pytest.raises(KeyboardInterrupt):
        extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    assert (root / "shout" / "main.py").read_text() == "print('v2')\n"
    assert [p.name for p in root.iterdir()] == ["shout"]


def test_removal_never_deletes_an_install_that_follows_it(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    extensions.remove(store, "shout")
    assert [p.name for p in root.iterdir()] == []  # moved aside, then deleted
    _install(store, task)  # an install of the same name right after
    assert (root / "shout" / "main.py").is_file()


def test_an_unreadable_row_is_listed_and_blocks_an_add(store: Store) -> None:
    task, _ = _propose(store)
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('shout', 'add', ?, '{}')",
        (json.dumps({"name": "shout", "unknown": 1}),),
    )
    data = tools_cli.list_data(store)
    assert [(i["name"], i["state"]) for i in data["installed"]] == [("shout", "unreadable")]
    with pytest.raises(extensions.Refused, match="installed already"):
        extensions.plan_add(store, task)


def test_file_manager_notes_change_nothing(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / ".DS_Store").write_bytes(b"\0")
    (root / "shout" / "tests" / "Thumbs.db").write_bytes(b"\0")
    [item] = extensions.installed(store.conn).values()
    assert extensions.state(root, item) == "ok"


def test_untouched_files_failing_a_rule_are_not_called_changed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)

    def stricter(files: dict[str, bytes]) -> extensions.Bundle:
        raise ValueError("a new rule")

    monkeypatch.setattr(extensions, "bundle", stricter)
    with pytest.raises(extensions.Refused, match="not a valid tool now"):
        extensions.plan_add(store, task)


def test_windows_device_names_are_refused() -> None:
    for name in ("con", "nul", "aux", "com1", "lpt9"):
        with pytest.raises(ValueError, match="reserved"):
            extensions.Manifest(name=name, description="d")
    extensions.Manifest(name="console", description="d")


def test_a_linked_workspace_is_called_changed_not_invalid(store: Store, tmp_path: Path) -> None:
    task, _ = _propose(store)
    folder = workspace_root_for(store.conn) / task
    folder.rename(tmp_path / "moved")
    folder.symlink_to(tmp_path / "moved")  # Workspace refuses it: PathEscapeError
    with pytest.raises(extensions.Refused, match="changed or are gone"):
        extensions.plan_add(store, task)


def test_the_window_breaks_lines_where_python_does(store: Store) -> None:
    task, _ = _propose(store)
    workspace = Workspace(workspace_root_for(store.conn), task)
    workspace.write("tool/main.py", MAIN + "# note\x1cimport os\n")
    lines, _ = extensions.preview(
        extensions.Plan("shout", "add", extensions.read(workspace, "tool"), task)
    )
    assert not any(line.strip() == "import os" for line in lines)
    assert any("# note\ufffdimport os" in line for line in lines)


def test_show_and_approve_agree_with_list_on_an_unreadable_row(store: Store) -> None:
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('later', 'add', ?, '{}')",
        (json.dumps({"name": "later", "unknown": 1}),),
    )
    assert tools_cli.show_data(store, "later")["state"] == "unreadable"
    with pytest.raises(extensions.Refused, match="another version"):
        extensions.plan_approve(store, "later")


def test_a_failed_removal_keeps_a_linked_folder(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    real = tmp_path / "elsewhere"
    (root / "shout").rename(real)
    (root / "shout").symlink_to(real)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk I/O error")

    monkeypatch.setattr(operator, "write", broken)
    with pytest.raises(OSError):
        extensions.remove(store, "shout")
    assert (root / "shout").is_symlink() and (real / "main.py").is_file()
    monkeypatch.undo()


def test_files_a_killed_approval_left_aside_are_put_back(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    # Killed between moving the approved folder aside and the commit.
    (root / "shout").rename(root / "staging-00000000deadbeef")
    (root / "shout").mkdir()
    (root / "shout" / "main.py").write_text("print('unapproved')\n")
    os.utime(root / "staging-00000000deadbeef", (0, 0))
    with pytest.raises(extensions.Refused):  # any later install or removal recovers first
        extensions.remove(store, "other")
    [item] = extensions.installed(store.conn).values()
    assert extensions.state(root, item) == "ok"
    assert (root / "shout" / "main.py").read_text() == MAIN


def test_a_name_is_a_whole_plain_name(store: Store) -> None:
    for name in ("../workspaces", "Abc", "my tool", "x/y", "a" * 41):
        with pytest.raises(ValueError):
            extensions.Manifest(name=name, description="d")
        with pytest.raises(ValueError):
            extensions.Proposed(name=name, folder="t", files={})
    with pytest.raises(extensions.Refused):
        extensions.remove(store, "../workspaces")


def test_show_survives_a_history_row_of_another_version(store: Store) -> None:
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('later', 'add', ?, ?)",
        (json.dumps({"name": "later"}), json.dumps({"main.py": {"sha256": "x"}})),
    )
    data = tools_cli.show_data(store, "later")
    assert data["state"] == "unreadable" and data["history"][0]["files"] == {}


def test_recovery_comes_before_the_sweep(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    aside = root / "staging-00000000deadbeef"
    (root / "shout").rename(aside)  # a removal killed before its commit
    (aside / ".DS_Store").write_bytes(b"\0")  # and a file manager looked in
    os.utime(aside, (0, 0))  # long ago: a sweep would take it
    with pytest.raises(extensions.Refused):  # any later install or removal recovers first
        extensions.remove(store, "other")
    assert (root / "shout" / "main.py").read_text() == MAIN


def test_a_proposal_for_an_unreadable_name_is_not_offered(store: Store) -> None:
    task, _ = _propose(store)
    store.conn.execute(
        "INSERT INTO extensions (name, action, manifest_json, files_json) "
        "VALUES ('shout', 'add', ?, '{}')",
        (json.dumps({"name": "shout", "unknown": 1}),),
    )
    assert tools_cli.list_data(store)["proposed"] == {}


def test_an_approval_never_deletes_edits_made_after_the_window(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    (root / "shout" / "main.py").write_text("print('B')\n")
    plan = extensions.plan_approve(store, "shout")
    (root / "shout" / "main.py").write_text("print('C')\n")  # while the window is open
    with pytest.raises(extensions.Refused, match="changed while you were deciding"):
        extensions.carry_out(store, plan, extensions.TestOutcome(True, ""))
    assert (root / "shout" / "main.py").read_text() == "print('C')\n"


def test_a_sandbox_gone_since_the_offer_is_a_tool_error(store: Store) -> None:
    from desman.core.sandbox import SandboxUnavailable
    from desman.core.tools import ToolError

    task, _ = _propose(store)
    _install(store, task)

    class Gone(FakeSandbox):
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise SandboxUnavailable("docker stopped")

    [tool] = extensions.tools(store.conn, Gone())  # type: ignore[arg-type]
    workspace = Workspace(workspace_root_for(store.conn), task)
    with pytest.raises(ToolError, match="docker stopped"):
        tool.run(tool.args(text="hi"), workspace)


def test_a_file_in_the_way_is_removed_whole(store: Store) -> None:
    task, _ = _propose(store)
    _install(store, task)
    root = extensions.root_for(store.conn)
    shutil.rmtree(root / "shout")
    (root / "shout").write_text("not a folder")
    extensions.remove(store, "shout")
    assert list(root.iterdir()) == []
