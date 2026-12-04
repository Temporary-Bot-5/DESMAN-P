"""G.8: local bare remotes, signed releases, manual installation and safe rollback."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner

from desman import applying, commands, evaluation, global_cli
from desman.cli import cli
from desman.core import db, netlog, operator, proposals
from desman.net import sign, updates
from test_evaluation import git

real_reinstall = applying._reinstall


@pytest.fixture(autouse=True)
def fake_installer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(applying, "_reinstall", lambda repo, runner: True)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = db.open_db(":memory:")
    yield c
    c.close()


@pytest.fixture
def release_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    git(source, "config", "user.name", "Test")
    git(source, "config", "user.email", "test@example.com")
    (source / "src/desman").mkdir(parents=True)
    (source / "src/desman/protected.toml").write_text(
        '[package]\n"agents.py" = "hash"\n', encoding="utf-8"
    )
    (source / "src/desman/agents.py").write_text("old\n", encoding="utf-8")
    (source / "pyproject.toml").write_text("old\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-m", "base")
    base = git(source, "rev-parse", "HEAD").strip()
    remote = tmp_path / "remote.git"
    git(source, "clone", "--bare", str(source), str(remote))
    node = tmp_path / "node"
    git(source, "clone", str(remote), str(node))
    git(source, "remote", "add", "origin", str(remote))
    (source / "src/desman/agents.py").write_text("new\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-m", "intermediate")
    parent = git(source, "rev-parse", "HEAD").strip()
    (source / "pyproject.toml").write_text("new\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-m", "release")
    commit = git(source, "rev-parse", "HEAD").strip()
    git(source, "push", "origin", "main")
    assert base != parent
    return node, source, parent, commit


def envelope(root: sign.NodeKey, parent: str, commit: str, /, **changes: object) -> sign.Signed:
    body = dict(
        number=1,
        commit=commit,
        parent=parent,
        branch="main",
        proposal="a" * 32,
        submission="b" * 64,
        checks=["c" * 32],
        summary="A release",
        files=["pyproject.toml"],
    )
    body.update(changes)
    return sign.sign(
        root,
        sign.RecordKind.RELEASE,
        body,
        issued_at=datetime.now(UTC),
        lifetime=timedelta(days=10),
    )


def receive(
    conn: sqlite3.Connection, tmp_path: Path, parent: str, commit: str, /, **changes: object
) -> tuple[Path, sign.NodeKey]:
    root = sign.NodeKey.generate()
    pub = tmp_path / "root.pub"
    pub.write_bytes(sign.public_pem(root.public))
    updates.keep(conn, sign.Trust(root.public), envelope(root, parent, commit, **changes))
    return pub, root


def test_apply_revert_reapply(
    conn: sqlite3.Connection, tmp_path: Path, release_repo: tuple[Path, Path, str, str]
) -> None:
    repo, source, parent, commit = release_repo
    pub, root = receive(conn, tmp_path, parent, commit)
    base = git(repo, "rev-parse", "HEAD").strip()
    plan = applying.plan_update(conn, 1, repo=repo, root=pub)
    assert plan.commit_count == 2
    assert len(plan.commits) == 2
    assert plan.files == ["pyproject.toml", "src/desman/agents.py"]
    assert plan.protected == ["src/desman/agents.py"]
    assert plan.dependencies
    assert "A release" in "\n".join(global_cli.update_lines(plan))
    applying.carry_out_update(conn, plan)
    assert git(repo, "rev-parse", "HEAD").strip() == commit
    assert proposals.last_update(conn).details["schema"] == db.SCHEMA_VERSION  # type: ignore[union-attr]
    with pytest.raises(applying.ApplyError, match="already installed"):
        applying.plan_update(conn, 1, repo=repo, root=pub)
    applying.carry_out_update(conn, applying.plan_update_revert(conn, repo=repo))
    assert git(repo, "rev-parse", "HEAD").strip() == base
    applying.carry_out_update(conn, applying.plan_update(conn, 1, repo=repo, root=pub))
    assert [u.action for u in proposals.updates(conn)] == ["applied", "reverted", "applied"]
    assert [e.action for e in netlog.entries(conn)] == [
        "release_received",
        "update_applied",
        "update_reverted",
        "update_applied",
    ]
    assert len(operator.entries(conn)) == 3
    signed = envelope(root, parent, commit, number=2)
    assert updates.keep(conn, sign.Trust(root.public), signed)
    with pytest.raises(sqlite3.IntegrityError, match="in turn"):
        proposals.record_update(
            conn, 1, "applied", commit=commit, base=base, branch="main", details={}
        )
    applying.carry_out_update(conn, applying.plan_update_revert(conn, repo=repo))
    assert git(repo, "rev-parse", "HEAD").strip() == base
    assert proposals.installed_update(conn) is None


@pytest.mark.parametrize(
    "case",
    ["parent", "files", "root", "forged", "dirty", "diverged", "detached", "installed", "expired"],
)
def test_apply_refusals(
    case: str, conn: sqlite3.Connection, tmp_path: Path, release_repo: tuple[Path, Path, str, str]
) -> None:
    repo, source, parent, commit = release_repo
    extra: dict[str, object] = {}
    if case == "parent":
        extra["parent"] = "0" * 40
    if case == "files":
        extra["files"] = ["other.py"]
    pub, root = receive(conn, tmp_path, parent, commit, **extra)
    if case == "root":
        pub.write_bytes(sign.public_pem(sign.NodeKey.generate().public))
    if case in ("forged", "expired"):
        signed = envelope(root, parent, commit)
        if case == "forged":
            signed = signed.model_copy(update={"signature": "A" * 86 + "=="})
        else:
            signed = sign.sign(
                root,
                sign.RecordKind.RELEASE,
                signed.record.body,
                issued_at=datetime.now(UTC) - timedelta(days=5),
                lifetime=timedelta(days=1),
            )
        # Deliberately bypass append-only protection to model tampered on-disk storage.
        conn.execute("DROP TRIGGER releases_no_update")
        conn.execute("UPDATE releases SET signed_json = ?", (signed.model_dump_json(),))
    if case == "dirty":
        (repo / "src/desman/agents.py").write_text("mine", encoding="utf-8")
    if case == "diverged":
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@x",
            "commit",
            "--allow-empty",
            "-m",
            "own",
        )
    if case == "detached":
        git(repo, "checkout", "--detach")
    if case == "installed":
        git(repo, "fetch")
        git(repo, "merge", "--ff-only", commit)
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(applying.ApplyError):
        applying.plan_update(conn, 1, repo=repo, root=pub)
    assert git(repo, "rev-parse", "HEAD") == before
    assert proposals.updates(conn) == []


@pytest.mark.parametrize(
    "case", ["head", "schema", "dirty", "plan_head", "plan_schema", "plan_record"]
)
def test_revert_refusals(
    case: str, conn: sqlite3.Connection, tmp_path: Path, release_repo: tuple[Path, Path, str, str]
) -> None:
    repo, _, parent, commit = release_repo
    pub, _ = receive(conn, tmp_path, parent, commit)
    applying.carry_out_update(conn, applying.plan_update(conn, 1, repo=repo, root=pub))
    plan = applying.plan_update_revert(conn, repo=repo)
    if case in ("head", "plan_head"):
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@x",
            "commit",
            "--allow-empty",
            "-m",
            "own",
        )
    if case in ("schema", "plan_schema"):
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    if case == "dirty":
        (repo / "pyproject.toml").write_text("mine", encoding="utf-8")
    if case == "plan_record":
        applying.carry_out_update(conn, plan)
    with pytest.raises(applying.ApplyError):
        if case.startswith("plan_"):
            applying.carry_out_update(conn, plan)
        else:
            applying.plan_update_revert(conn, repo=repo)


def test_keep_and_conflict(conn: sqlite3.Connection) -> None:
    root = sign.NodeKey.generate()
    trust = sign.Trust(root.public)
    signed = envelope(root, "a" * 40, "b" * 40)
    assert updates.keep(conn, trust, signed)
    assert not updates.keep(conn, trust, signed)
    assert not updates.keep(conn, sign.Trust(root.public), signed)
    with pytest.raises(sign.Refused, match="another release"):
        updates.keep(conn, trust, envelope(root, "a" * 40, "c" * 40))
    assert [e.action for e in netlog.entries(conn)] == ["release_received", "release_conflict"]
    for sql in ("UPDATE releases SET branch = 'evil'", "DELETE FROM releases"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def test_cli_and_catalog(
    conn: sqlite3.Connection,
    tmp_path: Path,
    release_repo: tuple[Path, Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, parent, commit = release_repo
    pub, _ = receive(conn, tmp_path, parent, commit)
    original = applying.plan_update
    monkeypatch.setattr(evaluation, "repository", lambda: repo)
    monkeypatch.setattr(
        applying, "plan_update", lambda c, number=None: original(c, number, repo=repo, root=pub)
    )
    from contextlib import contextmanager

    @contextmanager
    def journal(c: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        yield conn

    monkeypatch.setattr(global_cli, "journal", journal)
    runner = CliRunner()
    for args in (["--show", "1"], ["--show", "1", "--json"]):
        result = runner.invoke(cli, ["global", "update", *args])
        assert result.exit_code == 0, result.output
    for args in (["--show", "--revert"], ["--apply", "1", "--show"], ["--show", "0"]):
        assert runner.invoke(cli, ["global", "update", *args]).exit_code == 2
    for args in (["--apply", "1", "--json"], ["--revert", "--json"]):
        result = runner.invoke(cli, ["global", "update", *args])
        assert result.exit_code == 0, result.output
    entry = commands.find("global update")
    assert entry is not None
    assert entry.kind_of(commands.UpdateArgs()) is commands.Kind.READ
    assert entry.kind_of(commands.UpdateArgs(action="apply", release=1)) is commands.Kind.CHANGE


@pytest.mark.parametrize("answer", ["n", "y"])
@pytest.mark.parametrize("use_tag", [False, True])
def test_chat_update_window(
    answer: str,
    use_tag: bool,
    conn: sqlite3.Connection,
    tmp_path: Path,
    release_repo: tuple[Path, Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman import runs
    from desman.config import open_config
    from desman.interlocutor import CHAT
    from desman.llm.fake import FakeLLM
    from helpers import make_config
    from test_commands import asks, chat

    repo, source, parent, commit = release_repo
    pub, root = receive(conn, tmp_path, parent, commit)
    target: int | str = "v1.0" if use_tag else 1
    if use_tag:
        git(source, "push", "origin", "main:master")
        signed_tag(source, root, "v1.0", commit)
    opened = db.open_db()
    conn.backup(opened)
    opened.close()
    llm = FakeLLM()
    llm.on(CHAT, asks("global update", action="apply", release=target))
    monkeypatch.setattr(runs, "models", lambda config, c, **kwargs: runs.Models(llm, None))
    open_config().save(make_config(language="en", configured=True))
    original = applying.plan_update
    monkeypatch.setattr(
        applying, "plan_update", lambda c, number=None: original(c, number, repo=repo, root=pub)
    )
    result = chat(f"install release {target}", answer)
    assert ("Release v1.0" if use_tag else "Release 1: A release") in result.output
    assert "Protected files" in result.output
    assert "Restart running workers" in result.output
    assert (git(repo, "rev-parse", "HEAD").strip() == commit) is (answer == "y")
    opened = db.open_db()
    try:
        assert len(proposals.updates(opened)) == (1 if answer == "y" else 0)
        actions = [e.action for e in operator.entries(opened)]
        assert ("operator_update_applied" in actions) is (answer == "y")
        assert ("operator_declined" in actions) is (answer == "n")
    finally:
        opened.close()


def test_apply_older_stored_release(
    conn: sqlite3.Connection,
    tmp_path: Path,
    release_repo: tuple[Path, Path, str, str],
) -> None:
    repo, _, parent, commit = release_repo
    pub, root = receive(conn, tmp_path, parent, commit)
    assert updates.keep(conn, sign.Trust(root.public), envelope(root, parent, "a" * 40, number=2))
    assert updates.latest(conn).record.body["number"] == 2  # type: ignore[union-attr]
    plan = applying.plan_update(conn, 1, repo=repo, root=pub)
    applying.carry_out_update(conn, plan)
    assert git(repo, "rev-parse", "HEAD").strip() == commit


def test_release_state_does_not_use_replay_journal() -> None:
    root = sign.NodeKey.generate()
    signed = envelope(root, "a" * 40, "b" * 40)

    class NoSeen:
        def add(self, id: str, expires_at: datetime, now: datetime) -> bool:
            pytest.fail("release is state, not a one-shot record")

    for _ in range(2):
        trust = sign.Trust(root.public, seen=NoSeen())
        trust.receive(signed.model_dump(mode="json"))
        trust.receive(signed.model_dump(mode="json"))


def test_stacked_updates(
    conn: sqlite3.Connection, tmp_path: Path, release_repo: tuple[Path, Path, str, str]
) -> None:
    repo, source, parent, first = release_repo
    base = git(repo, "rev-parse", "HEAD").strip()
    pub, root = receive(conn, tmp_path, parent, first)
    applying.carry_out_update(conn, applying.plan_update(conn, 1, repo=repo, root=pub))
    (source / "src/desman/protected.toml").write_text(
        '[package]\n"new.py" = "hash"\n', encoding="utf-8"
    )
    (source / "src/desman/new.py").write_text("new\n", encoding="utf-8")
    (source / "src/desman/agents.py").write_text("newer\n", encoding="utf-8")
    git(source, "add", ".")
    git(source, "commit", "-m", "second release")
    second = git(source, "rev-parse", "HEAD").strip()
    git(source, "push", "origin", "main")
    updates.keep(
        conn,
        sign.Trust(root.public),
        envelope(
            root,
            first,
            second,
            number=2,
            files=["src/desman/agents.py", "src/desman/new.py", "src/desman/protected.toml"],
        ),
    )
    plan = applying.plan_update(conn, 2, repo=repo, root=pub)
    assert plan.protected == [
        "src/desman/agents.py",
        "src/desman/new.py",
        "src/desman/protected.toml",
    ]
    applying.carry_out_update(conn, plan)
    for target, release in ((first, 2), (base, 1)):
        revert = applying.plan_update_revert(conn, repo=repo)
        assert revert.release is not None and revert.release.number == release
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
        with pytest.raises(applying.ApplyError, match="schema grew"):
            applying.carry_out_update(conn, revert)
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION}")
        applying.carry_out_update(conn, revert)
        assert git(repo, "rev-parse", "HEAD").strip() == target
    applying.carry_out_update(conn, applying.plan_update(conn, 2, repo=repo, root=pub))
    assert git(repo, "rev-parse", "HEAD").strip() == second
    assert [(u.release, u.action) for u in reversed(proposals.updates(conn))] == [
        (1, "applied"),
        (2, "applied"),
        (2, "reverted"),
        (1, "reverted"),
        (2, "applied"),
    ]


def test_revert_missing_release(
    conn: sqlite3.Connection, tmp_path: Path, release_repo: tuple[Path, Path, str, str]
) -> None:
    repo, _, parent, commit = release_repo
    pub, _ = receive(conn, tmp_path, parent, commit)
    applying.carry_out_update(conn, applying.plan_update(conn, 1, repo=repo, root=pub))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TRIGGER releases_no_delete")
    conn.execute("DELETE FROM releases")
    with pytest.raises(applying.ApplyError, match="No release 1"):
        applying.plan_update_revert(conn, repo=repo)


def signed_tag(source: Path, root: sign.NodeKey, name: str, commit: str) -> None:
    signature = root.sign(sign.release_message(name, commit)).hex()
    git(source, "tag", "-fa", name, commit, "-m", signature)
    git(source, "push", "--force", "origin", f"refs/tags/{name}")


@pytest.fixture
def tag_repo(
    release_repo: tuple[Path, Path, str, str], tmp_path: Path
) -> tuple[Path, Path, str, str, Path, sign.NodeKey]:
    repo, source, parent, commit = release_repo
    git(source, "push", "origin", "main:master")
    git(repo, "checkout", "-b", "desman-installed")
    root = sign.NodeKey.generate()
    pub = tmp_path / "root.pub"
    pub.write_bytes(sign.public_pem(root.public))
    signed_tag(source, root, "v1.2.0", parent)
    signed_tag(source, root, "v1.10.0", commit)
    return repo, source, parent, commit, pub, root


def test_tag_cli_and_revert(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    @contextmanager
    def journal(c: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        yield conn

    repo, source, parent, commit, pub, root = tag_repo
    base = git(repo, "rev-parse", "HEAD").strip()
    git(source, "commit", "--allow-empty", "-m", "unreleased")
    signed_tag(source, root, "v99.0.0", git(source, "rev-parse", "HEAD").strip())
    monkeypatch.setattr(evaluation, "repository", lambda: repo)
    monkeypatch.setattr(sign, "ROOT_PUB", pub)
    monkeypatch.setattr(global_cli, "journal", journal)
    runner = CliRunner()
    unshown = runner.invoke(cli, ["global", "update", "--apply", "v1.10.0"])
    assert unshown.exit_code == 1
    assert "Inspect that tag with --show first." in unshown.output
    for args in ([], ["--show"], ["--show", "v1.10.0"]):
        result = runner.invoke(cli, ["global", "update", *args, "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["tag"] == "v1.10.0"
    older = runner.invoke(cli, ["global", "update", "--show", "v1.2.0", "--json"])
    assert older.exit_code == 0, older.output
    assert json.loads(older.output)["target"] == parent
    assert proposals.updates(conn) == []
    signed_tag(source, root, "v1.10.0", parent)
    moved = runner.invoke(cli, ["global", "update", "--apply", "v1.10.0"])
    assert moved.exit_code == 1
    assert "tag moved since" in moved.output
    assert proposals.updates(conn) == []
    signed_tag(source, root, "v1.10.0", commit)
    typed = commands.parse_line("global update --apply v1.10.0", None)
    assert typed is not None
    assert typed[1] == commands.UpdateArgs(action="apply", release="v1.10.0")
    monkeypatch.setattr(applying, "_reinstall", lambda repo, runner: False)
    result = runner.invoke(cli, ["global", "update", "--apply", "v1.10.0", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["application"]["tag"] == "v1.10.0"
    previews = git(
        repo, "for-each-ref", "--format=%(refname)", "refs/desman/update-preview"
    ).split()
    assert previews == ["refs/desman/update-preview/v1.2.0"]  # the applied one is forgotten
    assert report["warning"] == "Dependency installation failed. Re-run the installer."
    assert git(repo, "rev-parse", "HEAD").strip() == commit
    with pytest.raises(applying.UpToDate, match=r"up to date \(v1\.10\.0\)"):
        applying.plan_update(conn)
    current = runner.invoke(cli, ["global", "update", "--json"])
    assert current.exit_code == 0, current.output
    assert json.loads(current.output) == {"up_to_date": True, "tag": "v1.10.0"}
    with pytest.raises(applying.ApplyError, match="already installed") as named:
        applying.plan_update(conn, "v1.10.0")
    assert not isinstance(named.value, applying.UpToDate)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(applying.ApplyError, match="schema grew"):
        applying.plan_update_revert(conn)
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION}")
    result = runner.invoke(cli, ["global", "update", "--revert", "--json"])
    assert result.exit_code == 0, result.output
    assert git(repo, "rev-parse", "HEAD").strip() == base
    assert [(u.tag, u.release, u.action) for u in proposals.updates(conn)] == [
        ("v1.10.0", None, "reverted"),
        ("v1.10.0", None, "applied"),
    ]
    assert proposals.installed_update(conn) is None


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("unsigned", "no valid registry root signature"),
        ("wrong_key", "no valid registry root signature"),
        ("moved", "tag moved since"),
        ("dirty", "uncommitted changes"),
        ("diverged", "update it with git by hand"),
        ("no_origin", "Could not fetch release tags"),
    ],
)
def test_tag_refusals(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    case: str,
    message: str,
) -> None:
    repo, source, parent, commit, pub, root = tag_repo
    plan = applying.plan_update(conn, repo=repo, root=pub)
    if case == "unsigned":
        git(source, "tag", "v2.0.0", commit)
        git(source, "push", "origin", "v2.0.0")
    elif case == "wrong_key":
        signed_tag(source, sign.NodeKey.generate(), "v2.0.0", commit)
    elif case == "moved":
        signed_tag(source, root, "v1.10.0", parent)
    elif case == "dirty":
        (repo / "src/desman/agents.py").write_text("mine", encoding="utf-8")
    elif case == "diverged":
        git(repo, "commit", "--allow-empty", "-m", "own")
    else:
        git(repo, "remote", "remove", "origin")
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(applying.ApplyError, match=message):
        if case == "moved":
            applying.carry_out_update(conn, plan)
        else:
            applying.plan_update(conn, repo=repo, root=pub)
    assert git(repo, "rev-parse", "HEAD") == head
    assert proposals.updates(conn) == []


@pytest.mark.parametrize(
    ("uv", "status", "nt"),
    [("path", 0, False), ("home", 1, True), (None, 0, False), (None, 0, True)],
)
def test_tag_installer_after_record_on_apply_and_revert(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    uv: str | None,
    status: int,
    nt: bool,
) -> None:
    repo, _, _, commit, pub, _ = tag_repo
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(applying, "_reinstall", real_reinstall)
    monkeypatch.setattr(applying, "_windows", lambda: nt)
    name = "uv.exe" if nt else "uv"
    home, on_path = tmp_path / "home", tmp_path / "bin"
    (home / ".local" / "bin").mkdir(parents=True)
    on_path.mkdir()
    # A uv in the current directory is never used; a relative PATH entry neither.
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_text("", encoding="utf-8")
    real = [p for p in os.environ["PATH"].split(os.pathsep) if p and not (Path(p) / name).exists()]
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(on_path), *real]))
    monkeypatch.setattr(Path, "home", lambda: home)
    found = None
    if uv == "path":
        found = on_path / name
    elif uv == "home":
        found = home / ".local" / "bin" / name
    if found is not None:
        found.write_text("", encoding="utf-8")
    # uv installs only the dependencies, never the running package's launcher.
    expected = [str(found), "pip", "install", "--no-config", "--python", sys.executable, "-r"]
    expected.append(str(repo / "pyproject.toml"))
    seen: list[tuple[str, int]] = []

    def runner(
        args: list[str], *, cwd: Path, capture_output: bool, timeout: int, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        assert capture_output and timeout > 0 and not check
        assert args == expected
        assert cwd == repo  # never the person's current directory's uv config
        # The move is recorded before the slow install starts.
        seen.append((git(repo, "rev-parse", "HEAD").strip(), len(proposals.updates(conn))))
        return subprocess.CompletedProcess(args, status)

    plan = applying.plan_update(conn, repo=repo, root=pub)
    done = applying.carry_out_update(conn, plan, runner=runner)
    revert = applying.plan_update_revert(conn, repo=repo)
    undone = applying.carry_out_update(conn, revert, runner=runner)
    # Without uv nothing runs (the installer's environment has no pip).
    assert seen == ([] if uv is None else [(commit, 1), (base, 2)])
    failed = bool(status) or uv is None
    assert [u.id for u in proposals.updates(conn)] == [undone.id, done.id]
    for entry in (done, undone):
        assert entry.details.get("dependencies_failed", False) is failed
        assert bool(global_cli.update_warning(entry)) is failed
    journaled = [
        e for e in operator.entries(conn) if e.action == "operator_update_dependencies_failed"
    ]
    assert [e.details["application"] for e in journaled] == ([done.id, undone.id] if failed else [])


def test_tag_reapply_after_manual_reset_is_refused_before_moving(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, _, _, commit, pub, _ = tag_repo
    base = git(repo, "rev-parse", "HEAD").strip()
    applying.carry_out_update(conn, applying.plan_update(conn, repo=repo, root=pub))
    git(repo, "reset", "--hard", base)  # an installer run with an older tag
    with pytest.raises(applying.ApplyError, match="moved back by hand"):
        applying.plan_update(conn, repo=repo, root=pub)
    assert git(repo, "rev-parse", "HEAD").strip() == base
    assert len(proposals.updates(conn)) == 1


def test_update_window_caps_files(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    from dataclasses import replace

    repo, _, _, _, pub, _ = tag_repo
    plan = applying.plan_update(conn, repo=repo, root=pub)
    many = replace(plan, files=[f"f{i}" for i in range(global_cli.UPDATE_FILES_SHOWN + 7)])
    lines = global_cli.update_lines(many)
    assert "More files: 7" in lines
    (files,) = [line for line in lines if line.startswith("Files: ")]
    # Exact names: commit hashes elsewhere in the window may contain any short string.
    assert files.removeprefix("Files: ").split(", ") == many.files[: global_cli.UPDATE_FILES_SHOWN]


def test_application_history_survives_tag_migration(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with db.connect(path) as old:
        db.migrate(old, db.MIGRATIONS[:-1])
        receive(old, tmp_path, "a" * 40, "b" * 40)
        old.execute(
            "INSERT INTO applications (release, action, git_commit, base_commit, branch) "
            "VALUES (1, 'applied', ?, ?, 'main')",
            ("b" * 40, "a" * 40),
        )
        old.execute("INSERT INTO tasks (id, goal) VALUES ('task', 'goal')")
        old.execute(
            "INSERT INTO proposals (task_id, status, settled_at, diff) "
            "VALUES ('task', 'proposed', '2026-01-01', 'diff')"
        )
        old.execute("INSERT INTO applications (proposal_id, action) VALUES (1, 'applied')")
        previous = [
            tuple(r)
            for r in old.execute(
                "SELECT id, proposal_id, release, created_at, action, git_commit, "
                "base_commit, branch, details_json FROM applications ORDER BY id"
            )
        ]
    old.close()
    with db.open_db(path) as upgraded:
        assert db.schema_version(upgraded) == db.SCHEMA_VERSION
        assert all(r["tag"] is None for r in upgraded.execute("SELECT tag FROM applications"))
        assert [
            tuple(r)
            for r in upgraded.execute(
                "SELECT id, proposal_id, release, created_at, action, git_commit, "
                "base_commit, branch, details_json FROM applications ORDER BY id"
            )
        ] == previous
        tag = proposals.record_update(
            upgraded,
            None,
            "applied",
            tag="v1.0",
            commit="c" * 40,
            base="b" * 40,
            branch="main",
            details={},
        )
        assert proposals.installed_update(upgraded) == tag
        for sql in (
            "UPDATE applications SET tag = 'v3'",
            "DELETE FROM applications",
            "INSERT INTO applications (tag, action) VALUES ('v2', 'applied')",
            "INSERT INTO applications (proposal_id, release, action) VALUES (1, 1, 'reverted')",
            "INSERT INTO applications (action) VALUES ('applied')",
            "INSERT INTO applications (tag, action, git_commit, base_commit, branch) "
            "VALUES ('v1.0', 'applied', '" + "c" * 40 + "', '" + "b" * 40 + "', 'main')",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute(sql)
    upgraded.close()


def test_clean_checks_paths_in_portions(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tag_repo[0]
    monkeypatch.setattr(applying, "CLEAN_BATCH", 2)
    files = ["a", "b", "c", "src/desman/agents.py", "e"]
    applying.clean(repo, files)
    (repo / "src/desman/agents.py").write_text("mine", encoding="utf-8")
    with pytest.raises(applying.ApplyError, match="uncommitted changes"):
        applying.clean(repo, files)


def test_chat_says_up_to_date(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman.config import open_config
    from helpers import make_config
    from test_commands import chat

    repo, _, _, commit, pub, _ = tag_repo
    git(repo, "fetch", "origin")
    git(repo, "reset", "--hard", commit)
    original = applying.plan_update
    monkeypatch.setattr(
        applying, "plan_update", lambda c, number=None: original(c, number, repo=repo, root=pub)
    )
    open_config().save(make_config(language="en", configured=True))
    result = chat("/global update")
    assert "DESMAN is up to date (v1.10.0)." in result.output
    assert "✗" not in result.output


def test_reapply_of_an_older_installed_tag_is_refused_before_moving(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, source, parent, commit, pub, root = tag_repo
    base = git(repo, "rev-parse", "HEAD").strip()
    applying.carry_out_update(conn, applying.plan_update(conn, repo=repo, root=pub))
    git(source, "commit", "--allow-empty", "-m", "next")
    git(source, "push", "origin", "main:master")
    signed_tag(source, root, "v2.0.0", git(source, "rev-parse", "HEAD").strip())
    applying.carry_out_update(conn, applying.plan_update(conn, repo=repo, root=pub))
    git(repo, "reset", "--hard", base)
    with pytest.raises(applying.ApplyError, match="moved back by hand"):
        applying.plan_update(conn, "v1.10.0", repo=repo, root=pub)
    assert git(repo, "rev-parse", "HEAD").strip() == base


def test_dirty_message_names_only_what_git_reported(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo = tag_repo[0]
    (repo / "src/desman/agents.py").write_text("mine", encoding="utf-8")
    with pytest.raises(applying.ApplyError) as refused:
        applying.clean(repo, ["a", "b", "src/desman/agents.py"])
    assert "src/desman/agents.py" in str(refused.value)
    assert "a, b" not in str(refused.value)
    git(repo, "checkout", "--", "src/desman/agents.py")
    git(repo, "mv", "src/desman/agents.py", "moved.py")
    with pytest.raises(applying.ApplyError) as renamed:
        applying.clean(repo, ["src/desman/agents.py", "moved.py"])
    assert "uncommitted changes in moved.py, src/desman/agents.py:" in str(renamed.value)
    assert "->" not in str(renamed.value)


def test_update_target_messages() -> None:
    import click

    with pytest.raises(click.BadParameter, match="positive"):
        global_cli.update_target("0")
    with pytest.raises(click.BadParameter, match="number or a version tag"):
        global_cli.update_target("9999999999999999999")


def test_missing_local_tag_is_not_called_a_forgery(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, _, _, _, pub, _ = tag_repo
    with pytest.raises(applying.ApplyError, match=r"Could not read release tag v9\.9\.9\."):
        applying._read_release_tag(repo, "v9.9.9", pub)


def test_tag_updates_stay_out_of_the_network_log(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, _, _, _, pub, _ = tag_repo
    applying.carry_out_update(conn, applying.plan_update(conn, repo=repo, root=pub))
    assert not [e for e in netlog.entries(conn) if e.action.startswith("update_")]
    assert [e.action for e in operator.entries(conn)][-1] == "operator_update_applied"


def test_command_hints_with_tag_placeholders_parse() -> None:
    for line in ("global update --apply TAG", "global update --show N|TAG"):
        assert commands.parse_line(line, None, dry_run=True) is not None


def test_git_never_prompts_and_names_the_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    env = applying._git_env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # Ordinary git calls keep the person's ssh setup (core.sshCommand) untouched.
    assert "GIT_SSH_COMMAND" not in env
    assert applying._subcommand(("-c", "versionsort.suffix=-", "tag", "--merged")) == "tag"
    assert applying._subcommand(("--literal-pathspecs", "status")) == "status"


def test_chat_apply_forgets_the_cli_preview(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, _, _, _, pub, _ = tag_repo
    plan = applying.plan_update(conn, repo=repo, root=pub)
    applying.remember_tag_preview(plan)
    applying.carry_out_update(conn, plan)
    assert git(repo, "for-each-ref", "refs/desman/update-preview").strip() == ""


def test_the_persons_own_tags_are_left_alone(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, _, _, commit, pub, _ = tag_repo
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "tag", "-f", "v1.10.0", head)  # the person's own tag, same name
    git(repo, "tag", "v0.0.1-mine", head)
    plan = applying.plan_update(conn, repo=repo, root=pub)
    assert plan.tag == applying.ReleaseTag("v1.10.0", commit)
    assert git(repo, "rev-parse", "refs/tags/v1.10.0").strip() == head
    assert git(repo, "rev-parse", "refs/tags/v0.0.1-mine").strip() == head


def test_fetch_failure_says_why_without_credentials(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo = tag_repo[0]
    git(repo, "remote", "set-url", "origin", "https://user:secret@127.0.0.1:9/none.git")
    with pytest.raises(applying.ApplyError) as failed:
        applying._fetch_release_tags(repo)
    assert "Could not fetch release tags from git origin: git fetch:" in str(failed.value)
    assert "secret" not in str(failed.value)


def test_fetch_keeps_the_persons_ssh_command(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tag_repo[0]
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    git(repo, "config", "core.sshCommand", "ssh -i deploy_key")
    seen: list[str] = []
    original = applying._git

    def spy(where: Path, *args: str, **kwargs: object) -> str:
        if args and args[0] == "fetch":
            env = kwargs["env"]
            assert isinstance(env, dict)
            seen.append(env["GIT_SSH_COMMAND"])
        return original(where, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(applying, "_git", spy)
    applying._fetch_release_tags(repo)
    assert seen == ["ssh -i deploy_key -o BatchMode=yes"]
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i key")
    assert applying._fetch_env(repo)["GIT_SSH_COMMAND"] == "ssh -i key -o BatchMode=yes"
    monkeypatch.setenv("GIT_SSH_COMMAND", "plink -batch")
    assert applying._fetch_env(repo)["GIT_SSH_COMMAND"] == "plink -batch"
    monkeypatch.setenv("GIT_SSH_COMMAND", "~/bin/ssh-via-bastion.sh")
    assert applying._fetch_env(repo)["GIT_SSH_COMMAND"] == "~/bin/ssh-via-bastion.sh"
    monkeypatch.setenv("GIT_SSH_COMMAND", "C:\\Windows\\System32\\OpenSSH\\ssh.exe")
    assert applying._fetch_env(repo)["GIT_SSH_COMMAND"].endswith("ssh.exe -o BatchMode=yes")
    monkeypatch.delenv("GIT_SSH_COMMAND")
    monkeypatch.setenv("GIT_SSH", "plink.exe")
    assert "GIT_SSH_COMMAND" not in applying._fetch_env(repo)


def test_malformed_origin_tag_is_skipped_and_chat_show_remembers_preview(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desman.config import open_config
    from helpers import make_config
    from test_commands import chat

    repo, source, _, commit, pub, _ = tag_repo
    git(source, "tag", "v99/beta", commit)
    git(source, "push", "origin", "refs/tags/v99/beta")
    plan = applying.plan_update(conn, repo=repo, root=pub)
    assert plan.tag == applying.ReleaseTag("v1.10.0", commit)
    original = applying.plan_update
    monkeypatch.setattr(
        applying, "plan_update", lambda c, number=None: original(c, number, repo=repo, root=pub)
    )
    open_config().save(make_config(language="en", configured=True))
    result = chat("/global update")
    assert "Release v1.10.0" in result.output
    applying.check_tag_preview(plan)  # the terminal's --apply accepts what the chat showed


def test_missing_root_key_is_not_a_tag_problem(
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo = tag_repo[0]
    with pytest.raises(applying.ApplyError, match="The release cannot be verified"):
        applying._release_tag(repo, None, repo / "missing.pub")


def test_unreadable_path_folder_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    real_is_file = Path.is_file

    def locked(self: Path) -> bool:
        if "locked" in str(self):
            raise PermissionError(str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", locked)
    monkeypatch.setenv("PATH", str(tmp_path / "locked"))
    assert applying._uv() is None
    assert real_reinstall(tmp_path, lambda *a, **k: pytest.fail("ran")) is False


def test_window_says_when_launchers_change(
    conn: sqlite3.Connection,
    tag_repo: tuple[Path, Path, str, str, Path, sign.NodeKey],
) -> None:
    repo, source, _, _, pub, root = tag_repo
    (source / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.scripts]\ndesman-new = "desman.cli:cli"\n',
        encoding="utf-8",
    )
    git(source, "add", "pyproject.toml")
    git(source, "commit", "-m", "new launcher")
    git(source, "push", "origin", "main:master")
    signed_tag(source, root, "v3.0.0", git(source, "rev-parse", "HEAD").strip())
    plan = applying.plan_update(conn, repo=repo, root=pub)
    assert plan.scripts_changed
    assert "DESMAN's commands change in this update: re-run the installer afterwards." in (
        global_cli.update_lines(plan)
    )
    applying.carry_out_update(conn, plan)
    assert applying.plan_update_revert(conn, repo=repo).scripts_changed
