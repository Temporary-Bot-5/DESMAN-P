"""Tests for protected files (ROADMAP 5.3): a change nobody approved blocks every run."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import FakeClock
from desman import runs
from desman.cli import cli
from desman.config import ConfigManager, default_config_path
from desman.core import db, operator, protected
from desman.core.protected import Blocked, Change, Kind, Layout, ProtectedError
from desman.core.sessions import Sessions
from desman.interlocutor import CHAT
from desman.llm.fake import FakeLLM
from helpers import make_config

ROOT = Path(__file__).parent.parent


def sha(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


# ── The shipped list ─────────────────────────────────────────────────────────


def test_the_shipped_hashes_match_the_files() -> None:
    """A commit that changes a protected file updates its hash in protected.toml too: the
    change is then visible in review, and a fresh database takes the release as approved."""
    layout = protected.here()
    assert layout.checkout == ROOT  # the tests run from a source checkout
    manifest = protected.load_manifest(layout)
    stale = [
        f'"{path.removeprefix(protected.PREFIX)}" = "{now}"'
        for path, shipped in manifest.expected(layout).items()
        if (now := protected.sha256(protected.content(layout.file(path)))) != shipped
    ]
    assert stale == [], "update src/desman/protected.toml:\n" + "\n".join(stale)


def test_manifest_covers_the_minimum_protected_set() -> None:
    """Audit finding 3: add a new security file here and to the protected manifest."""
    manifest = protected.load_manifest(protected.here())
    for path in (
        "policy.toml",
        "core/policy.py",
        "agents.py",
        "core/sandbox.py",
        "core/seccomp.py",
        "core/wasi_runner.py",
        "core/workspace.py",
        "core/atomic.py",
        "core/states.py",
        "core/protected.py",
        "bench.py",
        "evaluation.py",
        "applying.py",
        "handover.py",
        "handover_cli.py",
        "net/root.pub",
        "net/sign.py",
        "net/request.py",
        "net/catalog.py",
        "llm/fake.py",
        "core/tools.py",
        "core/coordinator.py",
        "runs.py",
        "core/web.py",
        "core/webguard.py",
        "docker_cli.py",
        "sandbox_cli.py",
    ):
        assert path in manifest.package, path
    for path in (
        "tests/conftest.py",
        "tests/faults.py",
        "tests/helpers.py",
    ):
        assert path in manifest.checkout, path


# ── A package of our own ─────────────────────────────────────────────────────


class Package:
    """A package and a checkout in tmp_path, with a manifest that matches them."""

    def __init__(self, root: Path, *, checkout: bool = True) -> None:
        self.package = root / "src" / "desman"
        self.root = root
        self.package.mkdir(parents=True)
        (root / "tests").mkdir()
        self.files = {"policy.toml": b"[roles]\n", "agents.py": b"REVIEW = 1\n"}
        self.tests = {"tests/conftest.py": b"# harness\n"}
        for name, data in self.files.items():
            (self.package / name).write_bytes(data)
        for name, data in self.tests.items():
            (root / name).write_bytes(data)
        self.write_manifest()
        self.layout = Layout(self.package, root if checkout else None)

    def write_manifest(self, extra: str = "") -> None:
        lines = ["[package]"]
        lines += [f'"{n}" = "{sha(d)}"' for n, d in self.files.items()]
        lines += ["[checkout]"]
        lines += [f'"{n}" = "{sha(d)}"' for n, d in self.tests.items()]
        (self.package / "protected.toml").write_text(
            "\n".join(lines) + "\n" + extra, encoding="utf-8"
        )

    def edit(self, name: str, data: bytes) -> None:
        (self.package / name).write_bytes(data)


@pytest.fixture
def pkg(tmp_path: Path) -> Package:
    return Package(tmp_path / "install")


@pytest.fixture
def conn() -> sqlite3.Connection:
    return db.open_db(":memory:")


def approvals(conn: sqlite3.Connection) -> list[tuple[str, str | None]]:
    rows = conn.execute("SELECT source, note FROM protected_approvals ORDER BY id").fetchall()
    return [(r["source"], r["note"]) for r in rows]


def test_a_fresh_database_takes_the_release_as_approved(
    pkg: Package, conn: sqlite3.Connection
) -> None:
    assert protected.changes(conn, pkg.layout) == []
    assert approvals(conn) == [("release", None)]
    paths = {r["path"] for r in conn.execute("SELECT path FROM protected_files")}
    assert paths == {
        "desman/protected.toml",
        "desman/policy.toml",
        "desman/agents.py",
        "tests/conftest.py",
    }
    protected.changes(conn, pkg.layout)
    assert len(approvals(conn)) == 1  # recorded once


def test_guard_rehashes_files_after_in_place_edit(
    pkg: Package, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from unittest.mock import Mock

    protected.require(conn, pkg.layout)
    read = Mock(wraps=protected.content)
    monkeypatch.setattr(protected, "content", read)
    path = pkg.package / "agents.py"
    protected.require(conn, pkg.layout)
    assert any(call.args == (path,) for call in read.call_args_list)

    before = path.stat()
    path.write_bytes(b"REVIEW = 0\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_mtime_ns, after.st_size, after.st_ino) == (
        before.st_mtime_ns,
        before.st_size,
        before.st_ino,
    )
    with pytest.raises(Blocked) as blocked:
        protected.require(conn, pkg.layout)
    assert [change.path for change in blocked.value.changes] == ["desman/agents.py"]


def test_a_release_that_does_not_match_its_hashes_is_not_taken(
    pkg: Package, conn: sqlite3.Connection
) -> None:
    pkg.edit("agents.py", b"REVIEW = 0\n")
    [change] = protected.changes(conn, pkg.layout)
    assert (change.path, change.kind) == ("desman/agents.py", Kind.CHANGED)
    assert change.approved == sha(b"REVIEW = 1\n")
    assert approvals(conn) == []
    assert protected.diff(conn, change, pkg.layout) is None  # no approved content to show
    with pytest.raises(Blocked, match="desman/agents.py"):
        protected.require(conn, pkg.layout)


def test_a_change_blocks_until_the_person_approves_it(
    pkg: Package, conn: sqlite3.Connection
) -> None:
    protected.require(conn, pkg.layout)
    pkg.edit("policy.toml", b"[roles]\nexecutor = ['everything']\n")
    with pytest.raises(Blocked) as blocked:
        protected.require(conn, pkg.layout)
    [change] = blocked.value.changes
    assert change.kind is Kind.CHANGED
    shown = protected.diff(conn, change, pkg.layout)
    assert shown is not None and "+executor = ['everything']" in shown
    assert "desman/policy.toml (approved)" in shown

    done = protected.approve(conn, "reviewed it", layout=pkg.layout)
    assert done == [change]
    protected.require(conn, pkg.layout)
    assert approvals(conn) == [("release", None), ("operator", "reviewed it")]
    [entry] = operator.entries(conn)
    assert entry.action == "operator_protected_approved"
    assert entry.details["note"] == "reviewed it"
    assert entry.details["changes"][0]["path"] == "desman/policy.toml"
    assert protected.approve(conn, layout=pkg.layout) == []  # nothing more to approve
    assert len(operator.entries(conn)) == 1


def test_a_missing_file_and_a_shortened_list_block_too(
    pkg: Package, conn: sqlite3.Connection
) -> None:
    protected.require(conn, pkg.layout)
    (pkg.package / "agents.py").unlink()
    assert [(c.path, c.kind) for c in protected.changes(conn, pkg.layout)] == [
        ("desman/agents.py", Kind.MISSING)
    ]
    pkg.edit("agents.py", b"REVIEW = 1\n")
    del pkg.files["agents.py"]  # taken off the list: the manifest changes as well
    pkg.write_manifest()
    assert {(c.path, c.kind) for c in protected.changes(conn, pkg.layout)} == {
        ("desman/agents.py", Kind.REMOVED),
        ("desman/protected.toml", Kind.CHANGED),
    }


def test_a_file_put_on_the_list_needs_approval(pkg: Package, conn: sqlite3.Connection) -> None:
    protected.require(conn, pkg.layout)
    pkg.files["sandbox.py"] = b"NETWORK = False\n"
    pkg.edit("sandbox.py", b"NETWORK = False\n")
    pkg.write_manifest()
    kinds = {c.path: c.kind for c in protected.changes(conn, pkg.layout)}
    assert kinds == {"desman/sandbox.py": Kind.ADDED, "desman/protected.toml": Kind.CHANGED}


def test_line_endings_are_not_a_change(pkg: Package, conn: sqlite3.Connection) -> None:
    protected.require(conn, pkg.layout)
    pkg.edit("agents.py", b"REVIEW = 1\r\n")
    assert protected.changes(conn, pkg.layout) == []


def test_what_was_shown_is_what_gets_approved(pkg: Package, conn: sqlite3.Connection) -> None:
    protected.require(conn, pkg.layout)
    pkg.edit("agents.py", b"REVIEW = 2\n")
    shown = protected.changes(conn, pkg.layout)
    pkg.edit("agents.py", b"REVIEW = 3\n")  # changed again after the person looked
    with pytest.raises(ProtectedError, match="changed since they were shown"):
        protected.approve(conn, expected=shown, layout=pkg.layout)
    assert approvals(conn) == [("release", None)]
    assert operator.entries(conn) == []


def test_an_installed_package_does_not_check_the_harness(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    installed = Package(tmp_path / "site", checkout=False)
    (installed.root / "tests" / "conftest.py").unlink()
    assert protected.changes(conn, installed.layout) == []
    # A checkout's approval, harness included, holds for the package without it as well.
    with_tests = Layout(installed.package, installed.root)
    (installed.root / "tests" / "conftest.py").write_bytes(b"# harness\n")
    assert protected.changes(conn, with_tests) == [
        Change(
            path="tests/conftest.py",
            kind=Kind.ADDED,
            approved=None,
            current=sha(b"# harness\n"),
        )
    ]


@pytest.mark.parametrize(
    "manifest",
    [
        "",
        "[package]\n",
        '[package]\n"../outside.py" = "' + "0" * 64 + '"\n',
        '[package]\n"protected.toml" = "' + "0" * 64 + '"\n',
        '[package]\n"agents.py" = "not a hash"\n',
        '[package]\n"agents.py" = "' + "0" * 64 + '"\n[elsewhere]\n',
        "not toml at all [",
    ],
)
def test_a_manifest_that_cannot_be_used_blocks_everything(
    pkg: Package, conn: sqlite3.Connection, manifest: str
) -> None:
    (pkg.package / "protected.toml").write_text(manifest, encoding="utf-8")
    with pytest.raises(ProtectedError):
        protected.require(conn, pkg.layout)
    with pytest.raises(ProtectedError):
        protected.approve(conn, layout=pkg.layout)
    assert approvals(conn) == []


def test_a_missing_manifest_blocks_everything(pkg: Package, conn: sqlite3.Connection) -> None:
    (pkg.package / "protected.toml").unlink()
    with pytest.raises(ProtectedError, match="missing"):
        protected.require(conn, pkg.layout)


def test_approvals_are_append_only(pkg: Package, conn: sqlite3.Connection) -> None:
    protected.require(conn, pkg.layout)
    for statement in (
        "UPDATE protected_approvals SET note = 'x'",
        "DELETE FROM protected_approvals",
        "UPDATE protected_files SET sha256 = NULL, content = NULL",
        "DELETE FROM protected_files",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(statement)


# ── The commands ─────────────────────────────────────────────────────────────


@pytest.fixture
def here(pkg: Package, monkeypatch: pytest.MonkeyPatch) -> Package:
    """The installation is `pkg`: what the commands check."""
    monkeypatch.setattr(protected, "here", lambda: pkg.layout)
    return pkg


def desman(*args: str | Path, input: str | None = None) -> Result:
    return CliRunner().invoke(cli, [str(a) for a in args], input=input)


def fake_script(tmp_path: Path) -> Path:
    path = tmp_path / "script.json"
    routes = [
        {"match": "Execute", "steps": ['{"text": "done"}']},
        {"match": "Review", "steps": ['{"verdict": "accept"}']},
    ]
    path.write_text(json.dumps({"routes": routes}), encoding="utf-8")
    return path


def tasks() -> int:
    conn = db.open_db()
    try:
        return int(conn.execute("SELECT count(*) FROM tasks").fetchone()[0])
    finally:
        conn.close()


def test_run_resume_and_worker_refuse_until_approved(here: Package, tmp_path: Path) -> None:
    fake = fake_script(tmp_path)
    assert desman("protected").exit_code == 0  # the release is approved
    here.edit("agents.py", b"REVIEW = 'always accept'\n")
    for args in (
        ("run", "g", "--fake-llm", fake),
        ("worker", "--until-idle", "--fake-llm", fake),
        ("resume", "abc", "--fake-llm", fake),
    ):
        result = desman(*args)
        assert result.exit_code == 1, result.output
        assert "Protected files changed without your approval: desman/agents.py" in result.output
        assert "desman protected show --diff" in result.output
    assert tasks() == 0  # refused before a task was made

    shown = desman("protected", "show", "--diff")
    assert shown.exit_code == 0, shown.output
    assert "1 protected file changed without your approval" in shown.output
    assert "desman/agents.py: changed" in shown.output
    assert "+REVIEW = 'always accept'" in shown.output

    approved = desman("protected", "approve", "--note", "I wrote it")
    assert approved.exit_code == 0, approved.output
    assert "Approved 1 change: tasks run again." in approved.output
    assert desman("run", "g", "--fake-llm", fake).exit_code == 0
    assert tasks() == 1


def test_protected_json(here: Package) -> None:
    out = json.loads(desman("protected", "show", "--json").output)
    assert out["approved"]["source"] == "release" and out["changes"] == []
    here.edit("policy.toml", b"")
    out = json.loads(desman("protected", "show", "--json").output)
    [change] = out["changes"]
    assert change["path"] == "desman/policy.toml" and change["kind"] == "changed"
    out = json.loads(desman("protected", "approve", "--json").output)
    assert [c["path"] for c in out["approved"]] == ["desman/policy.toml"]
    assert json.loads(desman("protected", "approve", "--json").output) == {"approved": []}


def test_a_broken_manifest_is_said_plainly(here: Package, tmp_path: Path) -> None:
    (here.package / "protected.toml").write_text("[", encoding="utf-8")
    for args in (
        ("protected",),
        ("protected", "approve"),
        ("run", "g", "--fake-llm", fake_script(tmp_path)),
    ):
        result = desman(*args)
        assert result.exit_code == 1
        assert "Cannot check the protected files" in result.output


def test_a_coordinator_cannot_be_put_together_while_blocked(here: Package) -> None:
    from desman.core.store import Store

    store = Store(db.open_db(":memory:"))
    here.edit("agents.py", b"")
    with pytest.raises(Exception, match="Protected files changed"):
        runs.summarizer(store, runs.Models(FakeLLM(), None))


@pytest.mark.parametrize(
    ("worker", "when"),
    [
        (True, "execution"),
        (False, "execution"),
        (True, "review"),
        (False, "review"),
        (True, "preemption"),
        (True, "preparation"),
    ],
)
def test_a_running_worker_stops_at_a_later_change(
    here: Package, worker: bool, when: str, clock: FakeClock
) -> None:
    """A change made while a worker runs stops it before its next step, holding nothing: the
    rest of the work waits for the approval."""
    import functools

    from desman.core.coordinator import Coordinator, Review, Success, Verdict, Work
    from desman.core.models import Priority, SubtaskSpec, TaskSpec
    from desman.core.states import SubtaskStatus
    from desman.core.store import Store

    store = Store(db.open_db(":memory:"), clock=clock)
    task_id = store.create_task(
        TaskSpec(
            goal="g",
            subtasks=[
                SubtaskSpec(description="first", acceptance_criteria="ok"),
                SubtaskSpec(description="second", acceptance_criteria="ok"),
            ],
        )
    )

    critical: str | None = None

    def execute(work: Work) -> Success:
        nonlocal critical
        if when != "review":
            here.edit("agents.py", b"REVIEW = 'changed while executing'\n")
        if when == "preemption":
            critical = store.create_task(
                TaskSpec(
                    goal="urgent",
                    priority=Priority.CRITICAL,
                    subtasks=[SubtaskSpec(description="urgent", acceptance_criteria="ok")],
                )
            )
            work.heartbeat(None)
        return Success(content={"done": work.subtask.description})

    def review(*_args: Any) -> Review:
        if when == "review":
            here.edit("agents.py", b"REVIEW = 'changed while reviewing'\n")
        return Review(verdict=Verdict.ACCEPT)

    def prepare() -> None:
        here.edit("agents.py", b"REVIEW = 'changed while preparing'\n")

    coordinator = Coordinator(
        store,
        execute,
        review,
        gate=functools.partial(runs.guard, store),
        sleep=clock.sleep,
    )
    with pytest.raises(Exception, match="Protected files changed"):
        if worker:
            coordinator.work(
                until_idle=True, before_tick=prepare if when == "preparation" else None
            )
        else:
            coordinator.run(task_id)
    statuses = sorted(s.status for s in store.list_subtasks(task_id))
    assert coordinator.executed == (0 if when == "preparation" else 1)
    assert SubtaskStatus.READY in statuses  # the second was never claimed
    assert all(s.lease_owner is None for s in store.list_subtasks(task_id))
    if when == "preemption":
        assert critical is not None
        [urgent] = store.list_subtasks(critical)
        assert urgent.status is SubtaskStatus.READY
        assert urgent.lease_owner is None


# ── The chat ─────────────────────────────────────────────────────────────────


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, here: Package) -> FakeLLM:
    llm = FakeLLM()
    monkeypatch.setattr(runs, "models", lambda config, conn, **_: runs.Models(llm, None))
    ConfigManager(default_config_path()).save(make_config(language="en", configured=True))
    return llm


def chat(*lines: str) -> Result:
    result = CliRunner().invoke(cli, [], input="".join(f"{line}\n" for line in lines))
    assert result.exit_code == 0, result.output
    return result


def asks(name: str, **args: Any) -> str:
    return json.dumps({"type": "command", "name": name, "args": args})


def test_the_chat_says_tasks_are_blocked_and_runs_none(fake: FakeLLM, here: Package) -> None:
    desman("protected")
    here.edit("agents.py", b"")
    fake.on(CHAT, json.dumps({"type": "task", "title": "Haiku", "goal": "Write a haiku"}))
    result = chat("write me a haiku")
    # The failed conversation turn explains its refusal; the startup notice stays in the console.
    assert result.output.count("Protected files changed without your approval") == 1
    assert "1 new in General Terminal (/terminal)" in result.output
    assert (
        "Type `/protected show` to see the change and `/protected approve` to approve it."
        not in result.output
    )
    conn = db.open_db()
    try:
        sessions = Sessions(conn)
        events = sessions.messages(sessions.terminal())
        assert len(events) == 1
        assert "Protected files changed without your approval" in events[0].text
        assert (
            "Type `/protected show` to see the change and `/protected approve` to approve it."
            in events[0].text
        )
    finally:
        conn.close()
    assert "Planning…" not in result.output
    assert tasks() == 0


def test_the_chat_approves_only_after_the_window(fake: FakeLLM, here: Package) -> None:
    desman("protected")
    here.edit("agents.py", b"")
    fake.on(CHAT, asks("protected approve"), asks("protected approve"))
    declined = chat("approve it", "n")
    assert "desman/agents.py: changed" in declined.output
    assert "approve only a change you have looked at" in declined.output
    assert protected.changes(db.open_db()) != []

    accepted = chat("approve it", "y")
    assert "Approved 1 change: tasks run again." in accepted.output
    conn = db.open_db()
    assert protected.changes(conn) == []
    [approval] = [e for e in operator.entries(conn) if e.action == "operator_protected_approved"]
    assert approval.session_id is not None  # the session the person said yes in
    actions = [e.action for e in operator.entries(conn)]
    assert actions == [
        "operator_declined",
        "operator_protected_approved",
        "operator_command",
    ]


def test_page_protected_approval_requires_confirmation(
    here: Package, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman import ui
    from desman.chat import Chat
    from desman.config import open_config

    open_config().save(make_config())
    assert protected.changes(conn) == []
    here.edit("agents.py", b"")
    windows: list[str] = []

    def decline(question: str, *, default: bool) -> bool:
        assert not default
        windows.append(question)
        return False

    monkeypatch.setattr(ui, "confirm", decline)
    action = ui.SettingsAction.model_validate(
        {
            "type": "settings",
            "id": "test",
            "change": {"section": "protected", "operation": "approve"},
        }
    )
    Chat(Sessions(conn))._settings_action(action)
    [window] = windows
    assert "desman/agents.py: changed" in window
    assert protected.changes(conn) != []
    assert approvals(conn) == [("release", None)]


def test_typed_chat_protected_approval_runs_immediately(fake: FakeLLM, here: Package) -> None:
    desman("protected")
    here.edit("agents.py", b"")
    result = chat("/protected approve", "/exit")
    assert "Approved 1 change" in result.output
    assert protected.changes(db.open_db()) == []


def test_an_unreadable_protected_file_is_the_guard_s_error_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from desman.core import protected as protected_module

    path = tmp_path / "f.py"
    path.write_text("x")

    def refuse(self: Path) -> bytes:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    with pytest.raises(protected_module.ProtectedError, match="cannot read it"):
        protected_module.content(path)


def test_a_folder_in_place_of_a_protected_file_counts_as_missing(tmp_path: Path) -> None:
    (tmp_path / "f.py").mkdir()
    (tmp_path / "plain").write_text("x")
    assert protected.content(tmp_path / "f.py") is None
    assert protected.content(tmp_path / "plain" / "f.py") is None  # NotADirectoryError
