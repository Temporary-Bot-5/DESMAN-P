"""The local diagnostic journal is bounded, private and shared by processes."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from desman.config import Config
from desman.core import db, diag
from desman.net import sign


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
    diag.event("process")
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
    assert [row["event"] for row in found] == ["test", "exception", "session", "process"]
    assert found[0]["session"] == "s" and found[0]["task"] == "t"
    assert found[1]["type"] == "ValueError" and "Traceback" in found[1]["traceback"]
    assert [row["event"] for row in diag.read(now, set(), {"t"})] == [
        "test",
        "exception",
        "process",
    ]
    assert not diag.read(now + timedelta(seconds=1), {"s"}, {"t"})
    diag.configure(False, config)
    diag.event("disabled")
    assert "disabled" not in path.read_text(encoding="utf-8")
    diag.clear()
    assert not path.exists()


def test_cap_retention_and_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = db.default_db_path().parent / "logs"
    folder.mkdir(parents=True)
    old = folder / f"diagnostics-{(datetime.now(UTC) - timedelta(days=8)).date()}.jsonl"
    old.touch()
    diag.configure(True, None)
    assert not old.exists()
    monkeypatch.setattr(diag, "DAILY_CAP", 700)
    for _ in range(10):
        diag.event("test", message="a" * 150)
    path = next(folder.glob("*.jsonl"))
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
