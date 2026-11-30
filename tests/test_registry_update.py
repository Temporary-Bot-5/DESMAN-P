"""Release selection, schema consent, rollback and printed-key assignments."""

from __future__ import annotations

import configparser
import json
import shlex
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from conftest import FakeClock
from desman.core import db, filelock
from desman.net import sign
from desman.registry import admin, server, store, update
from desman.registry.cli import cli
from test_registry_ops import ready as ready  # shared isolated signing fixture

NEW_COMMIT = "b" * 40


class FakeRunner:
    def __init__(self, app: Path, directory: Path) -> None:
        self.root = sign.NodeKey.generate()
        self.app = app
        self.directory = directory
        self.calls: list[list[str]] = []
        self.head = "old"
        self.tags = "v2\nv1"
        self.ancestor = True
        self.dirty = False
        self.schema: int | None = len(store.MIGRATIONS)
        self.health_fails = False
        self.checked_out = self.head
        self.bump = False
        self.fail: str | None = None

    def __call__(self, args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        out = ""
        code = 0
        if args[:3] == ["git", "rev-parse", "--show-toplevel"]:
            out = str(self.app)
        elif args == [
            "git",
            "-c",
            "versionsort.suffix=-",
            "tag",
            "--merged",
            "origin/master",
            "--sort=-v:refname",
            "v*",
        ]:
            out = self.tags
        elif args == ["git", "rev-parse", "HEAD"]:
            out = self.head
        elif args[:2] == ["git", "rev-parse"]:
            out = "old" if "v1" in args[2] else NEW_COMMIT
        elif args[:2] == ["git", "merge-base"]:
            code = 0 if self.ancestor else 1
        elif args == ["git", "status", "--porcelain"]:
            out = " M file" if self.dirty else ""
        elif args[:3] == ["git", "cat-file", "tag"]:
            tag = args[-1].removeprefix("refs/tags/")
            signature = self.root.sign(update.release_message(tag, NEW_COMMIT)).hex()
            out = f"header\n\n{signature}"
        elif args[:2] == ["git", "show"]:
            if self.schema is not None:
                out = "MIGRATIONS: tuple = (" + "'sql'," * self.schema + ")"
        elif args[:3] == ["git", "checkout", "--detach"]:
            self.checked_out = args[-1]
        elif Path(args[0]).name == "desman-registry":
            code = 1 if self.health_fails and self.checked_out == NEW_COMMIT else 0
        elif args[:3] == ["systemctl", "--user", "restart"] and self.bump:
            self.bump = False
            with closing(sqlite3.connect(self.directory / store.DB_NAME)) as conn, conn:
                conn.execute(f"PRAGMA user_version={len(store.MIGRATIONS) + 1}")
                conn.execute("CREATE TABLE migration_marker (n)")
        if self.fail is not None and self.fail in args:
            self.fail = None
            code = 1
        return subprocess.CompletedProcess(args, code, out, "private output must not be logged")


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, FakeRunner]:
    directory = tmp_path / "data"
    store.open_registry(directory / store.DB_NAME).close()
    app = tmp_path / "app"
    app.mkdir()
    runner = FakeRunner(app, directory)
    root = tmp_path / "root.pub"
    root.write_bytes(sign.public_pem(runner.root.public))
    monkeypatch.setattr(sign, "ROOT_PUB", root)
    return directory, runner


def entries(directory: Path) -> list[store.LogEntry]:
    with store.connection(directory / store.DB_NAME) as conn:
        return [e for e in store.entries(conn) if e.action.startswith("update_")]


@pytest.mark.parametrize("invalid", ["unsigned", "wrong key", "wrong tag", "wrong commit"])
def test_refuses_unverified_release_before_reading_candidate(
    setup: tuple[Path, FakeRunner], invalid: str
) -> None:
    directory, fake = setup
    calls: list[list[str]] = []

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["git", "cat-file", "tag"]:
            if invalid == "unsigned":
                return subprocess.CompletedProcess(args, 1, "", "")
            key = sign.NodeKey.generate() if invalid == "wrong key" else fake.root
            tag = "v3" if invalid == "wrong tag" else "v2"
            commit = "c" * 40 if invalid == "wrong commit" else NEW_COMMIT
            signature = key.sign(update.release_message(tag, commit)).hex()
            return subprocess.CompletedProcess(args, 0, f"header\n\n{signature}", "")
        return fake(args, cwd=cwd)

    with pytest.raises(admin.AdminError, match="no valid registry root signature"):
        update.update(directory, app=fake.app, runner=runner, check=True, allow_schema=True)
    assert not any(args[:2] == ["git", "show"] for args in calls)
    assert all(args[0] == "git" for args in calls)
    assert not entries(directory)


def execute(
    directory: Path, runner: FakeRunner, clock: FakeClock, **kwargs: object
) -> tuple[str, bool]:
    # Explicit typed options keep the fake runner narrow and test call sites readable.
    return update.update(
        directory,
        app=runner.app,
        runner=runner,
        sleep=clock.sleep,
        now=clock(),
        check=bool(kwargs.get("check", False)),
        allow_schema=bool(kwargs.get("allow_schema", False)),
        to=str(kwargs["to"]) if "to" in kwargs else None,
    )


@pytest.mark.parametrize("mode", ["same", "downgrade", "no tags"])
def test_up_to_date(setup: tuple[Path, FakeRunner], clock: FakeClock, mode: str) -> None:
    directory, runner = setup
    if mode == "same":
        runner.head = NEW_COMMIT
    elif mode == "downgrade":
        runner.ancestor = False
    else:
        runner.tags = ""
    assert execute(directory, runner, clock) == ("Registry is up to date.", True)
    assert not entries(directory)
    assert not any(c[0] == "systemctl" for c in runner.calls)


def test_apply_order_and_journal(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, runner = setup
    original = admin.backup

    def backup(source: Path, dest: Path) -> None:
        runner.calls.append(["backup"])
        original(source, dest)

    monkeypatch.setattr(admin, "backup", backup)
    assert execute(directory, runner, clock)[1]
    start = runner.calls.index(["systemctl", "--user", "stop", *update.TIMERS])
    health = [
        str(runner.app / ".venv/bin/desman-registry"),
        "--dir",
        str(directory),
        "health",
        "--json",
    ]
    assert runner.calls[start:] == [
        ["systemctl", "--user", "stop", *update.TIMERS],
        health,  # the baseline: what fails already is not the release's fault
        ["systemctl", "--user", "stop", "desman-registry.service", "desman-registry-daily.service"],
        ["backup"],
        ["git", "checkout", "--detach", NEW_COMMIT],
        [str(runner.app / ".venv/bin/python"), "-m", "pip", "install", "-e", "."],
        ["systemctl", "--user", "restart", "desman-registry.service"],
        health,
        ["systemctl", "--user", "start", *update.TIMERS],
    ]
    journal = entries(directory)
    assert journal[-1].action == "update_applied"
    assert journal[-1].details["from"] == "old"
    assert journal[-1].details["to"] == "v2"
    backup_path = directory / "backups" / journal[-1].details["backup"]
    assert backup_path.is_file()
    if sys.platform != "win32":
        assert backup_path.stat().st_mode & 0o777 == 0o600
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).level == "ok"


def test_explicit_tag_must_be_merged(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, runner = setup
    with pytest.raises(admin.AdminError, match="origin/master"):
        execute(directory, runner, clock, to="v99")
    assert not any("checkout" in c for c in runner.calls)


@pytest.mark.parametrize("mode", ["dirty", "older schema"])
def test_refusals(setup: tuple[Path, FakeRunner], clock: FakeClock, mode: str) -> None:
    directory, runner = setup
    runner.dirty = mode == "dirty"
    if mode == "older schema":
        runner.schema = len(store.MIGRATIONS) - 1
    with pytest.raises(admin.AdminError):
        execute(directory, runner, clock)
    assert not entries(directory)
    assert not any(c[0] == "systemctl" for c in runner.calls)


@pytest.mark.parametrize("probe", ["bump", "unknown"])
def test_schema_waits(setup: tuple[Path, FakeRunner], clock: FakeClock, probe: str) -> None:
    directory, runner = setup
    runner.schema = None if probe == "unknown" else len(store.MIGRATIONS) + 1
    message, ok = execute(directory, runner, clock)
    assert ok and "--allow-schema" in message
    assert entries(directory)[-1].action == "update_waiting"
    assert not any(c[0] == "systemctl" for c in runner.calls)
    assert not any(c[:2] == ["git", "worktree"] for c in runner.calls)
    with store.connection(directory / store.DB_NAME) as conn:
        check = update.update_health(conn)
        assert check.level == "warn" and "v2" in check.message


def test_allow_schema(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, runner = setup
    runner.schema = len(store.MIGRATIONS) + 1
    runner.bump = True
    assert execute(directory, runner, clock, allow_schema=True)[1]
    assert update._schema(directory / store.DB_NAME) == len(store.MIGRATIONS) + 1
    assert entries(directory)[-1].action == "update_applied"


def test_unexpected_schema_change_rolls_back(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, runner = setup
    runner.bump = True
    assert not execute(directory, runner, clock)[1]
    assert update._schema(directory / store.DB_NAME) == len(store.MIGRATIONS)
    assert entries(directory)[-1].details["rolled_back"]


def test_schema_guard_refuses_pending_migration(setup: tuple[Path, FakeRunner]) -> None:
    directory, _ = setup
    path = directory / store.DB_NAME
    with store.connection(path) as conn:
        conn.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) - 1}")
    guard = directory / store.UPDATE_MARKER
    guard.touch()
    with pytest.raises(db.SchemaVersionError, match="during update"):
        store.open_registry(path)
    assert update._schema(path) == len(store.MIGRATIONS) - 1


def test_schema_with_additional_assignment_is_unknown() -> None:
    assert update._candidate_schema("MIGRATIONS: tuple = ('one',)\nMIGRATIONS += ('two',)") is None
    assert (
        update._candidate_schema("MIGRATIONS: tuple = ('one',)\nfrom other import x as MIGRATIONS")
        is None
    )


def test_rollback_accepts_database_and_listener_with_maintenance_failure(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.health_fails = True

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[-2:] == ["health", "--json"]:
            database = "fail" if fake.checked_out == NEW_COMMIT else "ok"
            return subprocess.CompletedProcess(
                args,
                1,
                f'{{"checks":[{{"name":"database","level":"{database}"}},'
                '{"name":"server","level":"ok"},{"name":"backup","level":"fail"}]}',
                "",
            )
        return fake(args, cwd=cwd)

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )[1]
    assert entries(directory)[-1].details["rolled_back"]
    assert not (directory / store.UPDATE_MARKER).exists()


def test_install_ignores_failures_unrelated_to_the_release(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    # An expired assignment, an old backup or little disk space fails health with any
    # release: the candidate is judged by its database and server only.
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[-2:] == ["health", "--json"]:
            return subprocess.CompletedProcess(
                args,
                1,
                '{"checks":[{"name":"database","level":"ok"},{"name":"server","level":"ok"},'
                '{"name":"assignments","level":"fail"},{"name":"disk","level":"fail"}]}',
                "",
            )
        return fake(args, cwd=cwd)

    message, ok = update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )
    assert ok, message
    assert fake.checked_out == NEW_COMMIT
    assert entries(directory)[-1].action == "update_applied"
    assert not (directory / store.UPDATE_MARKER).exists()


def test_install_rolls_back_a_check_that_fails_anew(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[-2:] == ["health", "--json"]:
            fails = ["disk"] + (["assignments"] if fake.checked_out == NEW_COMMIT else [])
            checks = [{"name": "database", "level": "ok"}, {"name": "server", "level": "ok"}]
            checks += [{"name": name, "level": "fail"} for name in fails]
            return subprocess.CompletedProcess(args, 1, json.dumps({"checks": checks}), "")
        return fake(args, cwd=cwd)

    message, ok = update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )
    assert not ok, message
    failed = entries(directory)[-1]
    assert failed.details["step"] == "health" and failed.details["rolled_back"]


def test_failed_timer_restart_does_not_quarantine_restored_registry(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.health_fails = True

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args == ["systemctl", "--user", "start", *update.TIMERS]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )[1]
    failure = entries(directory)[-1].details
    assert failure["rolled_back"]
    assert failure["rollback_errors"][0]["step"] == "start timers"
    assert not (directory / store.UPDATE_MARKER).exists()


@pytest.mark.parametrize("consent", ["no-schema", "allow-schema"])
def test_interrupted_update_cannot_report_current(
    setup: tuple[Path, FakeRunner], clock: FakeClock, consent: str
) -> None:
    directory, runner = setup
    runner.head = NEW_COMMIT
    (directory / store.UPDATE_MARKER).write_text(consent, encoding="ascii")
    with pytest.raises(admin.AdminError, match="needs manual recovery"):
        execute(directory, runner, clock, check=True)
    assert not runner.calls
    checks = admin.health(directory, now=clock(), url="", root_pub=sign.ROOT_PUB)
    status = next(c for c in checks if c.name == "update")
    assert status.level == "fail"
    assert "manual recovery" in update.health_message(status.message)


def test_registry_serves_only_health_until_update_is_verified(
    setup: tuple[Path, FakeRunner],
) -> None:
    directory, _ = setup
    path = directory / store.DB_NAME
    marker = directory / store.UPDATE_MARKER
    marker.touch()
    registry = server.Registry(path)
    assert registry.handle("GET", "/healthz", [], b"").status == 200
    assert registry.handle("GET", "/missing", [], b"").status == 503
    marker.unlink()
    assert registry.handle("GET", "/missing", [], b"").status == 404


@pytest.mark.parametrize("schema", [False, True])
def test_health_failure_rolls_back(
    setup: tuple[Path, FakeRunner], clock: FakeClock, schema: bool
) -> None:
    directory, runner = setup
    runner.health_fails = True
    runner.bump = schema
    runner.schema = len(store.MIGRATIONS) + int(schema)
    message, ok = execute(directory, runner, clock, allow_schema=schema)
    assert not ok and "health" in message
    assert ["git", "checkout", "--detach", "old"] in runner.calls
    assert runner.calls[-1] == ["systemctl", "--user", "start", *update.TIMERS]
    failed = entries(directory)[-1]
    assert failed.action == "update_failed" and failed.details["rolled_back"]
    assert failed.details["step"] == "health"
    # one baseline before the update, 30 tries of the candidate, one after the rollback
    assert len([c for c in runner.calls if Path(c[0]).name == "desman-registry"]) == 32
    assert update._schema(directory / store.DB_NAME) == len(store.MIGRATIONS)
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).level == "warn"
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name='migration_marker'"
        ).fetchall()
    if schema:
        assert ["systemctl", "--user", "stop", "desman-registry.service"] in runner.calls


@pytest.mark.parametrize("step", ["stop", "checkout", "install", "restart", "start"])
def test_apply_failures_restart_timers(
    setup: tuple[Path, FakeRunner], clock: FakeClock, step: str
) -> None:
    directory, runner = setup
    runner.fail = step
    assert not execute(directory, runner, clock)[1]
    assert runner.calls[-1] == ["systemctl", "--user", "start", *update.TIMERS]
    assert entries(directory)[-1].details["rolled_back"] is (step != "start")


def test_check_does_not_apply_or_journal(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, runner = setup
    runner.schema = len(store.MIGRATIONS) + 1
    before = (directory / store.DB_NAME).read_bytes()
    assert execute(directory, runner, clock, check=True)[1]
    assert not entries(directory)
    assert (directory / store.DB_NAME).read_bytes() == before
    assert not (directory / "backups").exists()
    assert not any(c[0] == "systemctl" for c in runner.calls)


def test_concurrent_lock(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, runner = setup
    with (directory / "update.lock").open("a+b") as lock:
        filelock.lock(lock.fileno(), blocking=False)
        try:
            assert "busy" in execute(directory, runner, clock)[0]
            assert not runner.calls
        finally:
            filelock.unlock(lock.fileno())


def test_assign_printed_command_and_pem(ready: Path, tmp_path: Path) -> None:
    cli_runner = CliRunner()
    made = cli_runner.invoke(cli, ["--dir", str(ready), "appointer", "create"])
    assert made.exit_code == 0, made.output
    # Rich may wrap the command on narrow terminals; key itself is also printed alone.
    key = sign.encode_public(sign.load_node_key(ready / store.APPOINTER_KEY).public)
    printed = " ".join(made.output.split())
    command = f"desman-registry assign {key} --scope appoint"
    assert command in printed
    args = shlex.split(command)[1:]
    result = cli_runner.invoke(cli, ["--dir", str(ready), *args])
    assert result.exit_code == 0, result.output
    pem = tmp_path / "operator.pem"
    pem.write_bytes(sign.public_pem(sign.NodeKey.generate().public))
    result = cli_runner.invoke(cli, ["--dir", str(ready), "assign", str(pem)])
    assert result.exit_code == 0, result.output
    bad = cli_runner.invoke(cli, ["--dir", str(ready), "assign", "garbage"])
    assert bad.exit_code == 1 and "PEM" in bad.output and "base64" in bad.output


def test_health_update_is_read_only(ready: Path, clock: FakeClock) -> None:
    with store.connection(ready / store.DB_NAME) as conn:
        store.log(conn, "update_waiting", details={"tag": "v9"})
    before = (ready / store.DB_NAME).read_bytes()
    checks = admin.health(ready, now=clock(), url="", root_pub=sign.ROOT_PUB)
    assert next(c for c in checks if c.name == "update").level == "warn"
    result = CliRunner().invoke(cli, ["--dir", str(ready), "health", "--url", ""])
    assert "v9" in result.output and "--allow-schema" in result.output
    assert (ready / store.DB_NAME).read_bytes() == before


def test_update_units() -> None:
    directory = Path(__file__).resolve().parents[1] / "docs/systemd"
    config = configparser.ConfigParser(interpolation=None)
    config.read(directory / "desman-registry-update.timer")
    assert config["Timer"]["OnCalendar"] == "*-*-* 03:30"
    assert config["Timer"].getboolean("Persistent")
    assert config["Timer"]["RandomizedDelaySec"] == "10m"
    config.read(directory / "desman-registry-update.service")
    assert config["Service"]["Type"] == "oneshot"
    assert "NoNewPrivileges" not in config["Service"]


def test_local_git_selects_only_merged_releases(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin.git"
    app = tmp_path / "checkout"
    directory = tmp_path / "data"
    store.open_registry(directory / store.DB_NAME).close()

    def git(*args: str, cwd: Path = tmp_path) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            encoding="utf-8",
        ).stdout.strip()

    git("init", "--bare", str(origin))
    git("clone", str(origin), str(app))
    git("config", "user.email", "test@example.invalid", cwd=app)
    git("config", "user.name", "Test", cwd=app)
    git("checkout", "-b", "master", cwd=app)
    (app / "file").write_text("one", encoding="utf-8")
    git("add", ".", cwd=app)
    git("commit", "-m", "one", cwd=app)
    git("tag", "v0.2.0-test1", cwd=app)
    git("tag", "v0.2.0", cwd=app)
    old = git("rev-parse", "HEAD", cwd=app)
    (app / "file").write_text("two", encoding="utf-8")
    git("commit", "-am", "two", cwd=app)
    git("tag", "v0.2.1-test1", cwd=app)
    prerelease = git("rev-parse", "HEAD", cwd=app)
    (app / "file").write_text("release", encoding="utf-8")
    candidate = app / "src/desman/registry/store.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text(
        "raise RuntimeError('candidate must not be imported')\n"
        "MIGRATIONS: tuple = (" + "'sql'," * len(store.MIGRATIONS) + ")\n",
        encoding="utf-8",
    )
    git("add", ".", cwd=app)
    git("commit", "-m", "release", cwd=app)
    new = git("rev-parse", "HEAD", cwd=app)
    root_key = sign.NodeKey.generate()
    root = tmp_path / "root.pub"
    root.write_bytes(sign.public_pem(root_key.public))
    monkeypatch.setattr(sign, "ROOT_PUB", root)
    signature = root_key.sign(update.release_message("v0.2.1", new)).hex()
    git("tag", "-a", "v0.2.1", "-m", signature, cwd=app)
    git("push", "origin", "master", "--tags", cwd=app)
    git("checkout", "-b", "side", cwd=app)
    (app / "file").write_text("side", encoding="utf-8")
    git("commit", "-am", "side", cwd=app)
    git("tag", "v99", cwd=app)
    git("push", "origin", "side", "--tags", cwd=app)
    git("checkout", "--detach", old, cwd=app)
    calls: list[list[str]] = []

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[0] == "git":
            return update.run(args, cwd=cwd)
        return subprocess.CompletedProcess(args, 0, "", "")

    message, ok = update.update(directory, app=app, runner=runner, check=True)
    assert ok and "would apply" in message
    assert all(args[0] == "git" for args in calls)
    assert not entries(directory)
    message, ok = update.update(directory, app=app, runner=runner, sleep=clock.sleep, now=clock())
    assert ok and "v0.2.1" in message
    assert git("rev-parse", "HEAD", cwd=app) == new
    assert not git("worktree", "list", "--porcelain", cwd=app).count("worktree ") > 1
    assert entries(directory)[-1].details["to"] == "v0.2.1"
    git("checkout", "--detach", prerelease, cwd=app)
    clock.advance(1)
    message, ok = update.update(directory, app=app, runner=runner, sleep=clock.sleep, now=clock())
    assert ok and "v0.2.1" in message
    assert git("rev-parse", "HEAD", cwd=app) == new


def test_backup_failure_still_restarts_timers(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, runner = setup

    def broken(source: Path, dest: Path) -> None:
        raise OSError("backup failed")

    monkeypatch.setattr(admin, "backup", broken)
    assert not execute(directory, runner, clock)[1]
    assert not any(c[:2] == ["git", "checkout"] for c in runner.calls)
    assert entries(directory)[-1].details["step"] == "backup"
    assert runner.calls[-1] == ["systemctl", "--user", "start", *update.TIMERS]


def test_rollback_failure_is_journaled(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, fake = setup
    fake.health_fails = True

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args == ["git", "checkout", "--detach", "old"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )[1]
    assert entries(directory)[-1].details["rolled_back"] is False
    assert (directory / store.UPDATE_MARKER).read_text(encoding="ascii") == "no-schema"
    assert ["systemctl", "--user", "start", *update.TIMERS] not in fake.calls


def test_preupdate_backup_rotation(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, runner = setup
    folder = directory / "backups"
    folder.mkdir()
    for day in range(1, 17):
        (folder / f"registry-preupdate-202501{day:02}-000000Z.db").write_text(
            "old", encoding="utf-8"
        )
    retained = [
        "registry-preupdate-manual.db",
        "registry-20250101-000000Z.db",
        "registry-preupdate-29990101-000000Z.db",
    ]
    for name in retained:
        (folder / name).write_text("keep", encoding="utf-8")
    assert execute(directory, runner, clock)[1]
    assert all((folder / name).read_text(encoding="utf-8") == "keep" for name in retained)
    assert not (folder / "registry-preupdate-20250101-000000Z.db").exists()
    assert len(list(folder.iterdir())) == 17


def test_restore_with_open_connection(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, _ = setup
    backup = update._backup(directory, clock())
    path = directory / store.DB_NAME
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA user_version=999")
        conn.execute("CREATE TABLE migration_marker (n)")
        conn.commit()
        update._restore(directory, backup)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='migration_marker'").fetchone()
            is None
        )
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600


def test_cli_passes_options_and_failure_exit_code(
    setup: tuple[Path, FakeRunner], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, runner = setup
    seen: dict[str, object] = {}

    def apply(
        directory: Path, *, app: Path | None, check: bool, allow_schema: bool, to: str | None
    ) -> tuple[str, bool]:
        seen.update(directory=directory, app=app, check=check, allow_schema=allow_schema, to=to)
        return "failed", False

    monkeypatch.setattr(update, "update", apply)
    result = CliRunner().invoke(
        cli,
        [
            "--dir",
            str(directory),
            "update",
            "--app",
            str(runner.app),
            "--check",
            "--allow-schema",
            "--to",
            "v2",
        ],
    )
    assert result.exit_code == 1
    assert seen == dict(directory=directory, app=runner.app, check=True, allow_schema=True, to="v2")


@pytest.mark.parametrize("uv", [None, "/test/bin/uv"])
def test_installer_preflight(
    setup: tuple[Path, FakeRunner], clock: FakeClock, uv: str | None
) -> None:
    directory, fake = setup
    fake.health_fails = True

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args[-3:] == ["-m", "pip", "--version"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    if uv is None:
        with pytest.raises(admin.AdminError, match="No installer available"):
            update.update(directory, app=fake.app, runner=runner, which=lambda _: uv)
        assert not any(c[0] == "systemctl" for c in fake.calls)
        assert not entries(directory)
        assert not (directory / "backups").exists()
    else:
        assert not update.update(
            directory,
            app=fake.app,
            runner=runner,
            which=lambda _: uv,
            sleep=clock.sleep,
            now=clock(),
        )[1]
        command = [uv, "pip", "install", "--python", str(fake.app / ".venv/bin/python"), "-e", "."]
        assert fake.calls.count(command) == 2
        assert entries(directory)[-1].details["rolled_back"] is True


@pytest.mark.parametrize("schema", [False, True])
def test_failed_rollback_reinstall_still_restarts_old_code(
    setup: tuple[Path, FakeRunner], clock: FakeClock, schema: bool
) -> None:
    directory, fake = setup
    fake.health_fails = True
    fake.bump = schema
    installs = 0

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        nonlocal installs
        result = fake(args, cwd=cwd)
        if "install" in args:
            installs += 1
            if installs == 2:  # PyPI unreachable on the way back
                return subprocess.CompletedProcess(args, 1, "", "")
        return result

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock(), allow_schema=schema
    )[1]
    rollback = fake.calls.index(["git", "checkout", "--detach", "old"])
    assert fake.calls[rollback - 1] == ["systemctl", "--user", "stop", "desman-registry.service"]
    assert ["systemctl", "--user", "restart", "desman-registry.service"] in fake.calls[rollback:]
    failure = entries(directory)[-1].details
    assert failure["rolled_back"] is True
    assert [e["step"] for e in failure["rollback_errors"]] == ["reinstall"]
    assert not (directory / store.UPDATE_MARKER).exists()
    assert fake.calls[-1] == ["systemctl", "--user", "start", *update.TIMERS]
    assert update._schema(directory / store.DB_NAME) == len(store.MIGRATIONS)


@pytest.mark.parametrize("action", ["update_waiting", "update_failed", "update_refused"])
@pytest.mark.parametrize("ancestor", [False, True])
def test_current_clears_warning(
    setup: tuple[Path, FakeRunner], clock: FakeClock, action: str, ancestor: bool
) -> None:
    directory, runner = setup
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, action, details={"tag": "v2"})
    runner.head = NEW_COMMIT if ancestor else "old"
    runner.ancestor = ancestor
    execute(directory, runner, clock, check=True)
    assert entries(directory)[-1].action == action
    execute(directory, runner, clock)
    execute(directory, runner, clock)
    assert [e.action for e in entries(directory)] == [action, "update_current"]
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).message == "current"


@pytest.mark.parametrize("target", [None, len(store.MIGRATIONS) + 1])
def test_waiting_deduplicated(
    setup: tuple[Path, FakeRunner], clock: FakeClock, target: int | None
) -> None:
    directory, runner = setup
    runner.schema = target
    for _ in range(2):
        message, ok = execute(directory, runner, clock)
        assert ok
        assert ("could not be checked" in message) == (target is None)
    assert len(entries(directory)) == 1
    assert entries(directory)[0].details["to_schema"] == target
    assert sum(c[:2] == ["git", "show"] for c in runner.calls) == 2
    runner.schema = len(store.MIGRATIONS) + 2
    execute(directory, runner, clock)
    assert len(entries(directory)) == 2


def test_unreadable_schema_source_waits(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    message, ok = update.update(directory, app=fake.app, runner=runner, sleep=clock.sleep)
    assert ok and "could not be checked" in message
    assert entries(directory)[-1].details["to_schema"] is None


@pytest.mark.parametrize(
    "target,expected",
    [
        (None, "schema unknown"),
        (len(store.MIGRATIONS) + 1, "would wait"),
        (len(store.MIGRATIONS), "would apply"),
    ],
)
def test_check_explains_action(
    setup: tuple[Path, FakeRunner], clock: FakeClock, target: int | None, expected: str
) -> None:
    directory, runner = setup
    runner.schema = target
    message, ok = execute(directory, runner, clock, check=True)
    assert ok and expected in message
    if target != len(store.MIGRATIONS):
        assert "--allow-schema" in message
        assert "would apply" in execute(directory, runner, clock, check=True, allow_schema=True)[0]
    assert not entries(directory)


@pytest.mark.parametrize("same", [False, True])
def test_explicit_non_new_tag(setup: tuple[Path, FakeRunner], clock: FakeClock, same: bool) -> None:
    directory, runner = setup
    runner.head = NEW_COMMIT if same else "old"
    runner.ancestor = same
    message, ok = execute(directory, runner, clock, to="v2")
    assert ok == same
    assert ("already at" if same else "refused") in message
    assert not any(c[0] == "systemctl" for c in runner.calls)


@pytest.mark.parametrize("raw", [None, "garbage", "null", "[]", "42", "{}"])
@pytest.mark.parametrize("action", ["update_waiting", "update_failed"])
def test_health_bad_details(raw: str | None, action: str) -> None:
    with closing(sqlite3.connect(":memory:")) as conn, conn:
        conn.execute("CREATE TABLE registry_log (seq INTEGER, action TEXT, details_json TEXT)")
        conn.execute("INSERT INTO registry_log VALUES (1, ?, ?)", (action, raw))
        check = update.update_health(conn)
        assert check.level == "warn" and "?" in check.message


def test_health_schema_failure_skips_update(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, _ = setup
    with closing(sqlite3.connect(directory / store.DB_NAME)) as conn, conn:
        conn.execute("PRAGMA user_version=1")

    (directory / store.UPDATE_MARKER).touch()

    def forbidden(conn: sqlite3.Connection) -> admin.HealthCheck:
        pytest.fail("update health must not run on an incompatible database")

    monkeypatch.setattr(update, "update_health", forbidden)
    found = admin.health(directory, now=clock(), url="", root_pub=sign.ROOT_PUB)
    assert next(c for c in found if c.name == "database").level == "fail"
    assert next(c for c in found if c.name == "update").message == "recovery needed"


def test_health_retries_for_a_minute(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, fake = setup
    tries = 0
    sleeps: list[float] = []

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        nonlocal tries
        result = fake(args, cwd=cwd)
        if Path(args[0]).name == "desman-registry" and fake.checked_out == NEW_COMMIT:
            tries += 1
            return subprocess.CompletedProcess(args, int(tries < 30), "", "")
        return result

    assert update.update(directory, app=fake.app, runner=runner, sleep=sleeps.append)[1]
    assert tries == 30 and sleeps == [2] * 29


def test_health_json_is_untranslated(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from desman.registry import cli as cli_module

    with store.connection(ready / store.DB_NAME) as conn:
        store.log(conn, "update_waiting", details={"tag": "v9", "to_schema": None})
    monkeypatch.setattr(cli_module, "t", lambda text, **kwargs: "TRANSLATED")
    monkeypatch.setattr(update, "t", lambda text, **kwargs: "TRANSLATED")
    result = CliRunner().invoke(cli, ["--dir", str(ready), "health", "--url", "", "--json"])
    checks = json.loads(result.output)["checks"]
    assert (
        next(c for c in checks if c["name"] == "update")["message"] == "waiting unknown schema v9"
    )


def test_restore_failure_detail_is_journaled(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, fake = setup
    fake.health_fails = True
    fake.bump = True

    def broken(directory: Path, backup: Path) -> None:
        raise sqlite3.OperationalError("restore test failure")

    monkeypatch.setattr(update, "_restore", broken)
    assert not execute(directory, fake, clock, allow_schema=True)[1]
    details = entries(directory)[-1].details
    assert details["rolled_back"] is False
    assert details["rollback_errors"] == [
        {"step": "restore database", "reason": "restore test failure"}
    ]
    assert fake.calls.count(["systemctl", "--user", "restart", "desman-registry.service"]) == 1


def test_timer_restart_retried_before_warning_clears(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    timers_fail = True
    start = ["systemctl", "--user", "start", *update.TIMERS]

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args == start and timers_fail:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    def run_update() -> tuple[str, bool]:
        return update.update(directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock())

    assert not run_update()[1]
    assert entries(directory)[-1].details["step"] == "start timers"
    assert not (directory / store.UPDATE_MARKER).exists()
    fake.head = NEW_COMMIT  # the release stayed installed and healthy
    fake.calls.clear()
    message, ok = run_update()
    assert not ok and "start timers" in message
    assert start in fake.calls
    assert not any(c[:3] == ["systemctl", "--user", "restart"] for c in fake.calls)
    assert entries(directory)[-1].action == "update_failed"
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).level == "warn"
    timers_fail = False
    assert run_update()[1]
    assert [e.action for e in entries(directory)][-2:] == [
        "update_timers_started",
        "update_current",
    ]
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).message == "current"
    fake.calls.clear()
    assert run_update()[1]
    assert start not in fake.calls  # retried once, not on every run


@pytest.mark.parametrize("later", ["update_refused", "update_waiting", "update_current"])
def test_timer_retry_not_hidden_by_later_entries(
    setup: tuple[Path, FakeRunner], clock: FakeClock, later: str
) -> None:
    directory, fake = setup
    fake.head = NEW_COMMIT
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "start timers", "installed": "v2"})
        store.log(conn, later, details={"tag": "v3"})
    assert update.update(directory, app=fake.app, runner=fake, now=clock())[1]
    assert ["systemctl", "--user", "start", *update.TIMERS] in fake.calls
    assert "update_timers_started" in [e.action for e in entries(directory)]


def test_timers_only_failure_says_release_installed(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args == ["systemctl", "--user", "start", *update.TIMERS]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    message, ok = update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )
    assert not ok and "updated to v2" in message and "timers did not start" in message
    assert entries(directory)[-1].details["installed"] == "v2"


def test_health_tells_running_update_from_recovery(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, _ = setup
    (directory / store.UPDATE_MARKER).write_text("no-schema", encoding="ascii")

    def status() -> str:
        checks = admin.health(directory, now=clock(), url="", root_pub=sign.ROOT_PUB)
        return next(c for c in checks if c.name == "update").message

    assert status() == "recovery needed"
    assert not (directory / "update.lock").exists()  # health only inspects
    with (directory / "update.lock").open("a+b") as lock:
        filelock.lock(lock.fileno(), blocking=False)
        try:
            assert status() == "in progress"
            assert "running" in update.health_message(status())
        finally:
            filelock.unlock(lock.fileno())
    assert status() == "recovery needed"


def test_marker_consent_ignores_trailing_newline(tmp_path: Path) -> None:
    path = tmp_path / store.DB_NAME
    with closing(db.connect(path)) as conn:
        db.migrate(conn, store.MIGRATIONS[:-1])
    (tmp_path / store.UPDATE_MARKER).write_text("allow-schema\n", encoding="ascii")
    with closing(store.open_registry(path)) as conn:
        assert db.schema_version(conn) == len(store.MIGRATIONS)


def test_refused_signature_stays_visible_in_health(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["git", "cat-file", "tag"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return fake(args, cwd=cwd)

    def run_update(check: bool) -> None:
        with pytest.raises(admin.AdminError, match="no valid registry root signature"):
            update.update(directory, app=fake.app, runner=runner, check=check, now=clock())

    run_update(check=True)
    assert not entries(directory)
    run_update(check=False)
    run_update(check=False)
    refused = entries(directory)
    assert [e.action for e in refused] == ["update_refused"]
    assert refused[0].details == {"tag": "v2", "commit": NEW_COMMIT}
    assert not (directory / store.UPDATE_MARKER).exists()
    assert not any(args[0] == "systemctl" for args in fake.calls)
    with store.connection(directory / store.DB_NAME) as conn:
        status = update.update_health(conn)
    assert status.level == "warn"
    assert "v2" in update.health_message(status.message)
    assert "refused" in update.health_message(status.message)
    # The bad tag goes away: the installed release is current and the warning clears.
    fake.tags = "v1"
    assert update.update(directory, app=fake.app, runner=fake, now=clock())[1]
    assert entries(directory)[-1].action == "update_current"


def test_untouched_registry_never_quarantined(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        result = fake(args, cwd=cwd)
        if args[:3] in (["systemctl", "--user", "stop"], ["systemctl", "--user", "restart"]):
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    message, ok = update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )
    assert not ok
    assert not (directory / store.UPDATE_MARKER).exists()
    assert not any(c[:2] == ["git", "checkout"] for c in fake.calls)
    assert fake.calls[-1] == ["systemctl", "--user", "start", *update.TIMERS]


def test_timer_retry_keeps_an_install_failure_visible(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(
            conn,
            "update_failed",
            details={"step": "health", "rollback_errors": [{"step": "start timers"}]},
        )
    fake.fail = "fetch"  # the run stops right after the retry
    with pytest.raises(admin.AdminError):
        update.update(directory, app=fake.app, runner=fake, now=clock())
    assert ["systemctl", "--user", "start", *update.TIMERS] in fake.calls
    assert [e.action for e in entries(directory)] == ["update_failed", "update_timers_started"]
    with store.connection(directory / store.DB_NAME) as conn:
        assert update.update_health(conn).message == "failed health"


@pytest.mark.parametrize(
    "rebinding",
    [
        "def MIGRATIONS(): pass",
        "class MIGRATIONS: pass",
        "try:\n    pass\nexcept E as MIGRATIONS:\n    pass",
        "match x:\n    case MIGRATIONS:\n        pass",
        "globals()['MIGRATIONS'] = ()",
        "import sys\nsys._getframe().f_globals['MIGRATIONS'] = ()",
        "def f():\n    pass\nf.__globals__['MIGRATIONS'] = ()",
        "import desman.registry.store as s\ns.__dict__['MIGRATIONS'] = ()",
        "from inspect import currentframe\ncurrentframe().f_globals['MIGRATIONS'] = ()",
        "import gc\nd = [o for o in gc.get_objects() if isinstance(o, dict)]",
        "import pickle\npickle.loads(b'')",
        "import marshal",
        "from . import x",
        "from functools import cache",
        "from importlib import import_module",
        "getattr(x, 'y')",
        "locals()['MIGRATIONS'] = ()",
        "g = (x for x in ())\ng.gi_frame.f_globals['MIGRATIONS'] = ()",
    ],
)
def test_candidate_schema_refuses_other_rebindings(rebinding: str) -> None:
    source = "MIGRATIONS: tuple[str, ...] = ('a', 'b')\n" + rebinding + "\n"
    assert update._candidate_schema(source) is None


def test_rollback_readiness_refuses_a_failing_database() -> None:
    checks = [
        {"name": "database", "level": "ok"},
        {"name": "server", "level": "ok"},
        {"name": "database", "level": "fail"},
    ]
    assert not update._registry_ready(json.dumps({"checks": checks}))
    assert update._registry_ready(json.dumps({"checks": checks[:2]}))


def test_daily_says_update_running(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, _ = setup
    (directory / store.UPDATE_MARKER).write_text("no-schema", encoding="ascii")
    with (directory / "update.lock").open("a+b") as lock:
        filelock.lock(lock.fileno(), blocking=False)
        try:
            with pytest.raises(admin.AdminError, match="update is running"):
                admin.daily(directory, days=7, keep=14, now=clock())
        finally:
            filelock.unlock(lock.fileno())
    with pytest.raises(admin.AdminError, match="manual recovery"):
        admin.daily(directory, days=7, keep=14, now=clock())


def test_failed_timer_retry_never_blocks_an_update(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "start timers", "installed": "v1"})
    start = ["systemctl", "--user", "start", *update.TIMERS]
    attempts = 0

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        result = fake(args, cwd=cwd)
        if args == start and attempts == 0:
            attempts += 1
            return subprocess.CompletedProcess(args, 1, "", "")
        return result

    message, ok = update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )
    assert ok and "v2" in message
    assert ["git", "fetch", "--tags", "--force", "origin"] in fake.calls
    assert entries(directory)[-1].action == "update_applied"


def test_failed_rollback_keeps_health_timer_running(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.health_fails = True

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args == ["git", "checkout", "--detach", "old"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return fake(args, cwd=cwd)

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )[1]
    assert (directory / store.UPDATE_MARKER).exists()
    starts = [c for c in fake.calls if c[:3] == ["systemctl", "--user", "start"]]
    assert starts == [["systemctl", "--user", "start", update.HEALTH_TIMER]]


def test_service_stop_failure_names_its_step(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.fail = "desman-registry-daily.service"
    message, ok = update.update(
        directory, app=fake.app, runner=fake, sleep=clock.sleep, now=clock()
    )
    assert not ok and "stop service" in message
    assert entries(directory)[-1].details["step"] == "stop service"


def test_candidate_schema_refuses_attribute_rebinding() -> None:
    source = (
        "import sys\nMIGRATIONS: tuple[str, ...] = ('a',)\n"
        "sys.modules[__name__].MIGRATIONS = ('a', 'b')\n"
    )
    assert update._candidate_schema(source) is None


def test_timer_stop_failure_leaves_service_alone(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.fail = update.DAILY_TIMER  # the first stop fails
    assert not update.update(directory, app=fake.app, runner=fake, sleep=clock.sleep, now=clock())[
        1
    ]
    assert not any("desman-registry.service" in c for c in fake.calls)
    assert not any(Path(c[0]).name == "desman-registry" for c in fake.calls)
    assert not (directory / store.UPDATE_MARKER).exists()


def test_marker_written_only_once_backup_is_done(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, fake = setup
    seen: list[bool] = []

    def backup(directory: Path, now: object) -> Path:
        seen.append((directory / store.UPDATE_MARKER).exists())
        raise OSError("disk full")

    monkeypatch.setattr(update, "_backup", backup)
    assert not update.update(directory, app=fake.app, runner=fake, sleep=clock.sleep, now=clock())[
        1
    ]
    assert seen == [False]
    assert not (directory / store.UPDATE_MARKER).exists()


def test_health_shows_stopped_timers_over_later_entries(setup: tuple[Path, FakeRunner]) -> None:
    directory, _ = setup
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "start timers"})
        store.log(conn, "update_waiting", details={"tag": "v3", "to_schema": 99})
        assert update.update_health(conn).message == "failed start timers"
        store.log(conn, "update_timers_started", details={})
        assert update.update_health(conn).message == "waiting v3"


@pytest.mark.parametrize("where", ["backup", "pip"])
def test_interrupted_update_restarts_an_untouched_registry(
    setup: tuple[Path, FakeRunner],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    directory, fake = setup
    real_backup = update._backup

    def backup(directory: Path, now: datetime) -> Path:
        if where == "backup":
            raise KeyboardInterrupt
        return real_backup(directory, now)

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if where == "pip" and "install" in args:
            raise KeyboardInterrupt
        return fake(args, cwd=cwd)

    monkeypatch.setattr(update, "_backup", backup)
    with pytest.raises(KeyboardInterrupt):
        update.update(directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock())
    started = ["systemctl", "--user", "start", "desman-registry.service"] in fake.calls
    if where == "backup":  # nothing changed: the old release serves again
        assert started and not (directory / store.UPDATE_MARKER).exists()
    else:  # the checkout changed: manual recovery, health timer still runs
        assert not started and (directory / store.UPDATE_MARKER).exists()
        assert fake.calls[-1] == ["systemctl", "--user", "start", update.HEALTH_TIMER]


def test_sigterm_unwinds_the_updater(setup: tuple[Path, FakeRunner], clock: FakeClock) -> None:
    directory, fake = setup
    before = signal.getsignal(signal.SIGTERM)
    during: list[object] = []

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        during.append(signal.getsignal(signal.SIGTERM))
        return fake(args, cwd=cwd)

    update.update(directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock())
    assert during[0] is update._terminate
    assert signal.getsignal(signal.SIGTERM) is before
    with pytest.raises(SystemExit):
        update._terminate(signal.SIGTERM, None)


def test_no_tags_does_not_hide_stopped_timers(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.tags = ""
    fake.fail = update.DAILY_TIMER  # the retry fails once
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "start timers"})
    message, ok = update.update(directory, app=fake.app, runner=fake, now=clock())
    assert not ok and "start timers" in message


def test_health_names_the_failed_step_over_timers(setup: tuple[Path, FakeRunner]) -> None:
    directory, _ = setup
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(
            conn,
            "update_failed",
            details={"step": "health", "rollback_errors": [{"step": "start timers"}]},
        )
        assert update.update_health(conn).message == "failed health"


def test_interrupt_inside_rollback_restarts_an_untouched_registry(
    setup: tuple[Path, FakeRunner], clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, fake = setup

    def backup(directory: Path, now: datetime) -> Path:
        raise OSError("disk full")

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["systemctl", "--user", "restart"]:
            raise SystemExit(143)  # SIGTERM while rolling back
        return fake(args, cwd=cwd)

    monkeypatch.setattr(update, "_backup", backup)
    with pytest.raises(SystemExit):
        update.update(directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock())
    assert ["systemctl", "--user", "start", "desman-registry.service"] in fake.calls
    assert not (directory / store.UPDATE_MARKER).exists()


def test_daily_timer_restarts_after_manual_recovery(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.head = NEW_COMMIT  # the owner finished the release by hand
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(
            conn,
            "update_failed",
            details={"step": "health", "rolled_back": False, "rollback_errors": []},
        )
    assert update.update(directory, app=fake.app, runner=fake, now=clock())[1]
    assert ["systemctl", "--user", "start", *update.TIMERS] in fake.calls
    assert [e.action for e in entries(directory)][-2:] == [
        "update_timers_started",
        "update_current",
    ]


def test_waiting_with_stopped_timers_is_a_failure(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, fake = setup
    fake.schema = len(store.MIGRATIONS) + 1
    fake.fail = update.DAILY_TIMER
    with store.connection(directory / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "start timers"})
    message, ok = update.update(directory, app=fake.app, runner=fake, now=clock())
    assert not ok and "waits" in message


def test_candidate_schema_reads_the_real_store() -> None:
    source = (Path(store.__file__)).read_text(encoding="utf-8")
    assert update._candidate_schema(source) == len(store.MIGRATIONS)


def test_release_message_refuses_malformed_input() -> None:
    with pytest.raises(ValueError, match="full commit ID"):
        update.release_message("v1", "abc")
    with pytest.raises(ValueError, match="release tag"):
        update.release_message("1.0", "a" * 40)


def test_admin_commands_wait_outside_an_update(ready: Path, clock: FakeClock) -> None:
    # A write after the update's backup would be lost to its rollback: commands hold the
    # update's lock, and refuse while it is taken or its marker waits for recovery.
    with (ready / store.UPDATE_LOCK).open("a+b") as lock:
        filelock.lock(lock.fileno(), blocking=False)
        try:
            with (
                pytest.raises(admin.AdminError, match="busy"),
                admin.outside_update(ready, sleep=clock.sleep),
            ):
                pass
            (ready / store.UPDATE_MARKER).write_text("no-schema", encoding="ascii")
            with (
                pytest.raises(admin.AdminError, match="update is running"),
                admin.outside_update(ready, sleep=clock.sleep),
            ):
                pass
            (ready / store.UPDATE_MARKER).unlink()
        finally:
            filelock.unlock(lock.fileno())
    with admin.outside_update(ready, sleep=clock.sleep):
        assert store.update_running(ready)  # an update now waits for the command
    assert not store.update_running(ready)
    (ready / store.UPDATE_MARKER).write_text("no-schema", encoding="ascii")
    with (
        pytest.raises(admin.AdminError, match="manual recovery"),
        admin.outside_update(ready, sleep=clock.sleep),
    ):
        pass


def test_cli_writes_refused_and_reads_kept_during_recovery(ready: Path, tmp_path: Path) -> None:
    pem = tmp_path / "operator.pem"
    pem.write_bytes(sign.public_pem(sign.NodeKey.generate().public))
    with store.connection(ready / store.DB_NAME) as conn:
        store.log(conn, "update_failed", details={"step": "health"})
    (ready / store.UPDATE_MARKER).write_text("allow-schema", encoding="ascii")
    before = (ready / store.DB_NAME).read_bytes()
    cli_runner = CliRunner()
    for args in (
        ["assign", str(pem)],
        ["owner", sign.encode_public(sign.NodeKey.generate().public), "x"],
        ["job", "settle", "1", "drop"],
        ["jobs"],  # sweeps expired leases
        ["inbox"],
        ["clusters"],
    ):
        result = cli_runner.invoke(cli, ["--dir", str(ready), *args])
        assert result.exit_code == 1, (args, result.output)
        assert "manual recovery" in result.output
    # Reads still work (the recovery steps read the journal), without migrating anything.
    result = cli_runner.invoke(cli, ["--dir", str(ready), "log", "--json"])
    assert result.exit_code == 0, result.output
    assert "update_failed" in result.output
    for args in (["nodes"], ["operators"], ["reports"], ["complaints"], ["trust", "show"]):
        result = cli_runner.invoke(cli, ["--dir", str(ready), *args])
        assert result.exit_code == 0, (args, result.output)
    assert (ready / store.DB_NAME).read_bytes() == before
    (ready / store.UPDATE_MARKER).unlink()
    result = cli_runner.invoke(cli, ["--dir", str(ready), "assign", str(pem)])
    assert result.exit_code == 0, result.output


def test_serve_tells_a_schema_refusal(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def listen(*args: object) -> None:
        raise AssertionError("serve must refuse before listening")

    monkeypatch.setattr(server, "make_server", listen)
    with closing(sqlite3.connect(ready / store.DB_NAME)) as conn, conn:
        conn.execute(f"PRAGMA user_version={len(store.MIGRATIONS) + 1}")
    result = CliRunner().invoke(cli, ["--dir", str(ready), "serve", "--port", "0"])
    assert result.exit_code == 1 and "newer desman-registry" in result.output
    (ready / store.UPDATE_MARKER).write_text("no-schema", encoding="ascii")
    result = CliRunner().invoke(cli, ["--dir", str(ready), "serve", "--port", "0"])
    assert result.exit_code == 1 and "newer desman-registry" in result.output
    with closing(sqlite3.connect(ready / store.DB_NAME)) as conn, conn:
        conn.execute(f"PRAGMA user_version={len(store.MIGRATIONS) - 1}")
    result = CliRunner().invoke(cli, ["--dir", str(ready), "serve", "--port", "0"])
    assert result.exit_code == 1 and "--allow-schema" in result.output


def test_install_counts_checks_of_the_same_name(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    # The operator's assignment had expired; the release breaks the appointer's: two
    # `assignments` failures where there was one roll it back. `disk` never counts.
    directory, fake = setup

    def runner(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[-2:] == ["health", "--json"]:
            new = fake.checked_out == NEW_COMMIT
            fails = ["assignments"] + (["assignments", "disk"] if new else [])
            checks = [{"name": "database", "level": "ok"}, {"name": "server", "level": "ok"}]
            checks += [{"name": name, "level": "fail"} for name in fails]
            return subprocess.CompletedProcess(args, 1, json.dumps({"checks": checks}), "")
        return fake(args, cwd=cwd)

    assert not update.update(
        directory, app=fake.app, runner=runner, sleep=clock.sleep, now=clock()
    )[1]
    assert entries(directory)[-1].details["step"] == "health"
    assert (
        update._failing(
            json.dumps(
                {"checks": [{"name": "disk", "level": "fail"}, {"name": "update", "level": "fail"}]}
            )
        )
        == {}
    )


def test_explicit_update_reports_busy_as_not_done(
    setup: tuple[Path, FakeRunner], clock: FakeClock
) -> None:
    directory, runner = setup
    with (directory / store.UPDATE_LOCK).open("a+b") as lock:
        filelock.lock(lock.fileno(), blocking=False)
        try:
            message, ok = update.update(
                directory, app=runner.app, runner=runner, sleep=clock.sleep, to="v2"
            )
            assert "busy" in message and not ok
        finally:
            filelock.unlock(lock.fileno())


def test_read_command_reports_an_unknown_schema(ready: Path) -> None:
    (ready / store.UPDATE_MARKER).write_text("allow-schema", encoding="ascii")
    with closing(sqlite3.connect(ready / store.DB_NAME)) as conn, conn:
        conn.execute("DROP TABLE nodes")
    result = CliRunner().invoke(cli, ["--dir", str(ready), "nodes"])
    assert result.exit_code == 1 and "could not be read" in result.output
    assert "Traceback" not in result.output
