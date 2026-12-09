"""`desman self check` (SC.4c-1, ADR 0027): the planted bugs, their hidden tests, the check."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from desman import bench_self, runs, selfcode
from desman.cli import cli
from desman.config import Config, open_config
from desman.core import db
from desman.core.sandbox import Sandbox
from desman.core.store import Store
from desman.core.workspace import Workspace, workspace_root_for
from desman.llm.fake import FakeLLM
from helpers import make_config

ROOT = Path(__file__).parent.parent
CASES = bench_self.load()


def copy_of_source(folder: Path) -> Path:
    for path in sorted((ROOT / "src" / "desman").rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            target = folder / path.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    return folder


def hidden_passes(tree: Path, case: bench_self.Case) -> bool:
    test = tree / "test_hidden.py"
    test.write_text(case.tests, encoding="utf-8")
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            os.devnull,
            "--rootdir",
            str(tree),
            str(test),
        ],
        cwd=tree,
        env=os.environ | {"PYTHONPATH": str(tree / "src")},
        capture_output=True,
        timeout=120,
        check=False,
    )
    return done.returncode == 0


@pytest.mark.parametrize("case", CASES.case, ids=lambda c: c.id)
def test_each_case_still_fits_the_code(tmp_path: Path, case: bench_self.Case) -> None:
    tree = copy_of_source(tmp_path)
    assert hidden_passes(tree, case)
    source = {case.file: (tree / case.file).read_bytes().replace(b"\r\n", b"\n")}
    (tree / case.file).write_bytes(bench_self.plant(source, case)[case.file])
    assert not hidden_passes(tree, case)


def test_the_copy_gets_no_answers() -> None:
    case = CASES.case[0]
    files = {path: b"x" for path in bench_self.WITHHELD} | {case.file: case.find.encode()}
    assert bench_self.plant(files, case) == {case.file: case.replace.encode()}
    assert len(CASES.case) == bench_self.TOTAL


def result(solved: bool, judged: bool = True) -> bench_self.CaseResult:
    return bench_self.CaseResult(id="c", status="done", solved=solved, judged=judged)


def test_outcome() -> None:
    assert bench_self.outcome([result(True)] * 3 + [result(False)], 4) == "passed"
    assert bench_self.outcome([result(True)] * 2 + [result(False)] * 2, 4) == "failed"
    assert bench_self.outcome([result(True)] * 3, 4) == "unfinished"
    assert bench_self.outcome([result(True)] * 3 + [result(False, judged=False)], 4) == "unfinished"


PROBLEM = Sandbox().unavailable() if sys.platform.startswith("linux") else "Linux only"
real_sandbox = pytest.mark.skipif(PROBLEM is not None, reason=f"no sandbox here: {PROBLEM}")


@real_sandbox
def test_judge(tmp_path: Path) -> None:
    case = next(c for c in CASES.case if c.id == "window")
    start = bench_self.plant(selfcode.snapshot(ROOT, selfcode.head(ROOT)), case)
    work = Workspace(tmp_path, "t")
    selfcode.write_copy(start, work)
    assert bench_self.judge(Sandbox(), case, start, work) == (False, "nothing changed")

    work.write("repo/tests/test_nothing.py", "def test_n():\n    pass\n")
    solved, reason = bench_self.judge(Sandbox(), case, start, work)
    assert not solved and "hidden" in str(reason)

    path = f"repo/{case.file}"
    text = work.read(path).decode().replace(case.replace, case.find)
    work.write(path, text)
    assert bench_self.judge(Sandbox(), case, start, work) == (True, None)

    work.write("repo/tests/test_nothing.py", "def test_n():\n    assert False\n")
    solved, reason = bench_self.judge(Sandbox(), case, start, work)
    assert not solved and "it changed" in str(reason)


@real_sandbox
def test_a_run_gives_the_model_the_planted_copy(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in CASES.case if c.id == "window")
    call = {
        "tool": "edit_file",
        "args": {"path": f"repo/{case.file}", "old": case.replace, "new": case.find},
    }

    def executed(request: Any) -> str:
        if any(m.role == "assistant" for m in request.messages):
            return json.dumps({"summary": "done"})
        return json.dumps({"tool_calls": [call]})

    llm = (
        FakeLLM(name="fake")
        .on("Review", json.dumps({"verdict": "accept"}), repeat_last=True)
        .on("Execute", executed, repeat_last=True)
    )
    monkeypatch.setattr(runs, "models", lambda *args, **kwargs: runs.Models(llm, None))
    found = bench_self.run(
        store,
        make_config(permissions={"shell_execution": True}),
        "groq",
        "m1",
        Sandbox(),
        calls_conn=store.conn,
        cases=bench_self.Cases(version=1, case=[case]),
    )
    [one] = found.cases
    # A fake's calls are not in the call log, so the case measures no model.
    assert found.outcome == "unfinished" and not one.judged and one.status == "done", one
    task = store.conn.execute("SELECT id, self_base FROM tasks").fetchone()
    assert task["self_base"] == selfcode.head(ROOT)
    work = Workspace(workspace_root_for(store.conn), task["id"])
    assert not any(work.exists(f"repo/{path}") for path in bench_self.WITHHELD)
    assert case.find in work.read(f"repo/{case.file}").decode()
    # The accepted diff is the fix alone: the planted bug is not part of the change.
    assert "+" + " " * 4 + case.find in work.read("change.diff").decode()
    assert "bench_self" not in work.read("change.diff").decode()


def desman(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def test_command_refuses_without_shell_execution() -> None:
    open_config().save(make_config(permissions={"shell_execution": False}))
    done = desman("self", "check", "groq/m1")
    assert done.exit_code == 1 and "shell_execution" in done.output


def test_command_keeps_the_check_and_stats_show_it(monkeypatch: pytest.MonkeyPatch) -> None:
    open_config().save(make_config(permissions={"shell_execution": True}))
    monkeypatch.setattr(Sandbox, "unavailable", lambda self: None)
    monkeypatch.setattr(sys, "platform", "linux")

    def run(
        store: Store, config: Config, provider: str, model: str, *args: Any, **kwargs: Any
    ) -> bench_self.Result:
        assert kwargs["calls_conn"] is not store.conn
        return bench_self.Result(
            model=f"{provider}/{model}",
            version=1,
            outcome="failed",
            cases=[result(True), result(False)],
        )

    monkeypatch.setattr(bench_self, "run", run)
    done = desman("self", "check", "groq/m1", "--json")
    assert done.exit_code == 0, done.output
    assert json.loads(done.output.splitlines()[-1])["solved"] == 1
    stats = desman("stats")
    assert stats.exit_code == 0 and "groq/m1" in stats.output and "1/4" in stats.output
    [kept] = json.loads(desman("stats", "--json").output)["self_checks"]
    assert (kept["model"], kept["outcome"], kept["solved"]) == ("groq/m1", "failed", 1)
    conn = db.open_db()
    try:
        with pytest.raises(Exception, match="append-only"):
            conn.execute("DELETE FROM self_checks")
    finally:
        conn.close()
