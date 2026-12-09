"""Whether a model can change DESMAN's own code (ROADMAP SC.4c, ADR 0027).

Each case of `bench_self.toml` plants one bug in an unprotected module of a copy of HEAD and
asks for it to be fixed, as a person's report would. The named model works it as a `run --self`
task on a database of its own: it is the only executor, the reviewer is the usual one, and it
has the files of the copy and the sandbox, never the network. When the task ends, code runs the
case's hidden test, and the test files the work touched, on a fresh copy with the same change.
The answers are in the .toml, which the copy does not get.

`desman self check` keeps each check in `self_checks`. This file and its cases are the measure
a person's admission rests on, so they are protected.

shortcut: the hidden test shares a process with the code it tests, which could fake the summary
line; use the reviewer's verified report (`runs._run_review_tests`) if a model is ever found to.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import re
import sqlite3
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from desman import bench_code, runs, selfcode
from desman.config import Config, Tuning
from desman.core import calls
from desman.core.policy import Permission
from desman.core.sandbox import Sandbox
from desman.core.states import TaskStatus
from desman.core.store import Store
from desman.core.tools import ToolError
from desman.core.workspace import Workspace, workspace_root_for
from desman.llm.waiting import PROVIDER_WAIT

DATA: Final = "src/desman/bench_self.toml"
WITHHELD: Final = (DATA, "tests/test_bench_self.py")
"""Left out of the copy the model works on."""
# shortcut: protected.toml of the copy still lists the .toml, so test_protected fails there; give
# the copy its own list if a model is ever misled by it.
TOTAL: Final = 4
"""Cases in the set (a check that stops early runs fewer)."""
PASS: Final = 3
"""Of them to solve."""
TEST_SECONDS: Final = 600
_PASSED = re.compile(r"\b[1-9]\d* passed\b")

Outcome = Literal["passed", "failed", "unfinished"]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    file: str
    find: str
    replace: str
    goal: str
    tests: str


class Cases(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int
    case: list[Case]


class CaseResult(BaseModel):
    id: str
    status: str
    """The task's `TaskStatus` when the run stopped (active: a limit paused it)."""
    solved: bool = False
    judged: bool = True
    """False: the case says nothing about the model (a provider or the sandbox stopped it)."""
    reason: str | None = Field(default=None, max_length=500)


class Result(BaseModel):
    model: str
    version: int
    outcome: Outcome
    cases: list[CaseResult]

    @property
    def solved(self) -> int:
        return sum(case.solved for case in self.cases)


def load() -> Cases:
    text = Path(__file__).with_name("bench_self.toml").read_text(encoding="utf-8")
    return Cases.model_validate(tomllib.loads(text))


def plant(files: dict[str, bytes], case: Case) -> dict[str, bytes]:
    """The copy a case starts with: its bug planted, the answers taken out."""
    text = files.get(case.file, b"").decode("utf-8")
    if text.count(case.find) != 1:
        raise selfcode.SelfCodeError(f"case {case.id} no longer fits {case.file}")
    planted = {path: data for path, data in files.items() if path not in WITHHELD}
    planted[case.file] = text.replace(case.find, case.replace).encode("utf-8")
    return planted


def _given(files: dict[str, bytes], _commit: str) -> dict[str, bytes]:
    return files


def _pytest(sandbox: Sandbox, workspace: Workspace, paths: list[str]) -> tuple[bool, str | None]:
    """Whether the tests of `paths` pass in the copy (they ran: ToolError otherwise), and why
    not."""
    args = selfcode.CheckArgs(check="pytest", paths=paths, timeout=TEST_SECONDS)
    done = selfcode.check_tool(sandbox).run(args, workspace)
    if done.get("stopped") or done.get("workspace_full"):
        raise ToolError(str(done.get("stopped") or done.get("workspace_full")))
    lines = str(done["output"]).strip().splitlines()
    last = lines[-1] if lines else ""
    return bool(done["passed"]) and _PASSED.search(last) is not None, last[:300] or "no output"


def judge(
    sandbox: Sandbox, case: Case, start: dict[str, bytes], work: Workspace
) -> tuple[bool, str | None]:
    """Run the hidden test, then the test files the work touched, on `start` with the work's
    change; whether both passed. ToolError: the tests could not run."""
    found = selfcode.compare(start, work, "")
    if found.refused or not found.files:
        return False, "; ".join(found.refused)[:500] or "nothing changed"
    after = selfcode.current(work)
    hidden = f"tests/test_hidden_{case.id}.py"
    with tempfile.TemporaryDirectory(prefix="desman-judge-") as folder:
        fresh = Workspace(Path(folder), "judge")
        selfcode.write_copy(after | {hidden: case.tests.encode("utf-8")}, fresh)
        passed, last = _pytest(sandbox, fresh, [hidden])
        if not passed or "skipped" in str(last):
            return False, f"the hidden test: {last}"
        touched = [
            path
            for path in found.files
            if path.startswith("tests/")
            and Path(path).name.startswith("test_")
            and path.endswith(".py")
            and path in after
        ]
        if touched:
            passed, last = _pytest(sandbox, fresh, touched)
            if not passed:
                return False, f"the tests it changed: {last}"
    return True, None


def run(
    store: Store,
    config: Config,
    provider: str,
    model: str,
    sandbox: Sandbox,
    *,
    calls_conn: sqlite3.Connection,
    repo: Path | None = None,
    load_config: Callable[[], Config] | None = None,
    on_case: Callable[[str], None] | None = None,
    on_pause: Callable[[float], None] | None = None,
    on_sandbox_pause: Callable[[float, str], None] | None = None,
    cases: Cases | None = None,
) -> Result:
    """Work and judge each case on `store` (a database of its own). The first case that says
    nothing about the model ends the run as unfinished."""
    found = load() if cases is None else cases
    repo = repo or selfcode.checkout()
    commit = selfcode.head(repo)
    head = selfcode.snapshot(repo, commit)
    # A fixed measure, as in `bench code`: only which models and keys each role asks are theirs.
    tuning = Tuning(models=config.tuning.models, keys=config.tuning.keys)
    config = config.model_copy(update={"tuning": tuning})
    pinned = runs.models(
        config, calls_conn, provider=provider, model=model, cache=False, task_conn=store.conn
    )
    usual = runs.models(config, calls_conn, cache=False, task_conn=store.conn)
    # The named model alone does the work; the others (the reviewer) stay as usual.
    models = dataclasses.replace(
        usual,
        llm=pinned.llm,
        other=pinned.other,
        choice=pinned.choice,
        other_choice=pinned.other_choice,
        kinds=pinned.kinds,
        step_seconds=max(pinned.step_seconds, usual.step_seconds),
    )
    read = None if load_config is None else runs._live_switches(config, load_config)
    results: list[CaseResult] = []
    for case in found.case:
        if on_case is not None:
            on_case(case.id)
        start = plant(head, case)
        coordinator = runs.coordinator(
            store,
            models,
            bench_code.access(read),
            config,
            sandbox=sandbox,
            self_changes=selfcode.self_changes(sandbox, repo, functools.partial(_given, start)),
        )

        def copy(conn: sqlite3.Connection, task_id: str, files: dict[str, bytes] = start) -> None:
            selfcode.write_copy(files, Workspace(workspace_root_for(conn), task_id))

        task_id = store.create_task(
            selfcode.spec(case.goal, commit),
            details={"self_check": case.id},
            also=copy,
            self_base=commit,
        )
        ran = coordinator.run(
            task_id,
            short_pause_seconds=PROVIDER_WAIT,
            on_pause=on_pause,
            on_sandbox_pause=on_sandbox_pause,
        )
        result = _result(store, sandbox, case, start, task_id, ran.status)
        if read is not None and Permission.SHELL not in read():
            result = CaseResult(
                id=case.id,
                status=result.status,
                judged=False,
                reason="shell_execution was turned off",
            )
        results.append(result)
        if not result.judged:
            break
    return Result(
        model=f"{provider}/{model}",
        version=found.version,
        outcome=outcome(results, len(found.case)),
        cases=results,
    )


def _result(
    store: Store,
    sandbox: Sandbox,
    case: Case,
    start: dict[str, bytes],
    task_id: str,
    status: TaskStatus,
) -> CaseResult:
    base = CaseResult(id=case.id, status=status.value)
    unjudged = {"judged": False}
    if status is TaskStatus.ACTIVE:
        return base.model_copy(update=unjudged | {"reason": "unfinished: the task was paused"})
    answered = store.conn.execute(
        "SELECT 1 FROM model_calls WHERE task_id = ? AND role = ? AND error_kind IS NULL",
        (task_id, calls.Role.EXECUTOR.value),
    ).fetchone()
    if answered is None or bench_code._provider_failed(store, task_id):
        return base.model_copy(update=unjudged | {"reason": "a provider failed the task"})
    if status is not TaskStatus.DONE:
        return base.model_copy(update={"reason": f"the task ended {status.value}"})
    try:
        solved, reason = judge(
            sandbox, case, start, Workspace(workspace_root_for(store.conn), task_id)
        )
    except (ToolError, selfcode.SelfCodeError, OSError) as e:
        return base.model_copy(update=unjudged | {"reason": f"the tests could not run: {e}"[:500]})
    return base.model_copy(update={"solved": solved, "reason": reason and reason[:500]})


def outcome(results: list[CaseResult], total: int) -> Outcome:
    if len(results) < total or not all(case.judged for case in results):
        return "unfinished"
    return "passed" if sum(case.solved for case in results) >= PASS else "failed"


def record(conn: sqlite3.Connection, result: Result) -> None:
    conn.execute(
        "INSERT INTO self_checks (model, version, outcome, cases_json) VALUES (?, ?, ?, ?)",
        (
            result.model,
            result.version,
            result.outcome,
            json.dumps([case.model_dump() for case in result.cases], ensure_ascii=False),
        ),
    )


@dataclasses.dataclass(frozen=True)
class Latest:
    """A model's latest check, for `desman stats`."""

    model: str
    outcome: str
    solved: int
    version: int
    checked_at: str


def latest(conn: sqlite3.Connection) -> list[Latest]:
    rows = conn.execute(
        """SELECT model, outcome,
                  (SELECT COUNT(*) FROM json_each(cases_json)
                   WHERE json_extract(value, '$.solved')),
                  version, checked_at
           FROM self_checks WHERE id IN (SELECT MAX(id) FROM self_checks GROUP BY model)
           ORDER BY model"""
    ).fetchall()
    return [Latest(r[0], r[1], r[2], r[3], r[4]) for r in rows]
