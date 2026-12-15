"""Code tasks with hidden tests (ROADMAP L.7, ADR 0026)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from conftest import FakeClock
from desman import bench, bench_cli, bench_code, runs
from desman.cli import cli
from desman.config import open_config
from desman.core import db
from desman.core.coordinator import ReviewTestRun
from desman.core.sandbox import Sandbox
from desman.core.store import Store
from desman.core.workspace import Workspace
from desman.llm.fake import FakeLLM, RateLimit, Rejected
from desman.planner import PLAN
from helpers import make_config

# ── The cases themselves ─────────────────────────────────────────────────────

WRONG: dict[str, tuple[str, str]] = {
    # One plausible slip per case, each covered by the goal's text: the hidden tests must see it.
    "roman": ("text not in _CANONICAL", "False"),
    "intervals": ("start <= merged[-1][1]", "start < merged[-1][1]"),
    "calc": ("return -factor()", "return -expression_()"),
    "lru": ("return key in self._items", "return self.get(key, self) is not self"),
    "wordfreq": ("(?:'[^\\W\\d_]+)*", ""),
    "csvstats": ("if index < len(row):", "if True:"),
}


def pytest_in(folder: Path, case: bench_code.CodeCase, source: str) -> int:
    folder.mkdir()
    (folder / case.file).write_text(source, encoding="utf-8")
    (folder / "test_hidden.py").write_text(case.tests, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_hidden.py"],
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done.returncode


def test_cases_are_distinct_and_name_their_file() -> None:
    ids = [case.id for case in bench_code.CASES]
    assert len(ids) == len(set(ids)) == 6
    for case in bench_code.CASES:
        assert case.file in case.goal and case.file.removesuffix(".py") in case.tests


@pytest.mark.parametrize("case", bench_code.CASES, ids=lambda case: case.id)
def test_the_reference_passes_and_a_slip_fails(tmp_path: Path, case: bench_code.CodeCase) -> None:
    assert pytest_in(tmp_path / "reference", case, case.reference) == 0
    old, new = WRONG[case.id]
    assert case.reference.count(old) == 1
    assert pytest_in(tmp_path / "wrong", case, case.reference.replace(old, new)) == 1
    assert pytest_in(tmp_path / "stub", case, "def unrelated():\n    return None\n") != 0


# ── A run on the scripted fake ───────────────────────────────────────────────


def ready_sandbox(monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    sandbox = Sandbox()
    monkeypatch.setattr(sandbox, "unavailable", lambda: None)
    return sandbox


def judge(
    monkeypatch: pytest.MonkeyPatch, hidden: Callable[[Workspace, str], ReviewTestRun]
) -> list[str]:
    """Stand in for the sandboxed runner: the reviewer's trivial tests pass, the hidden ones
    get `hidden`. Returns the hidden modules it was given."""
    seen: list[str] = []

    def run(
        sandbox: Sandbox, subtask: Any, workspace: Workspace, module: str, *args: Any
    ) -> ReviewTestRun:
        if module in {case.tests for case in bench_code.CASES}:
            seen.append(module)
            return hidden(workspace, module)
        return ReviewTestRun(ran=True, exit_code=0, passed=1)

    monkeypatch.setattr(runs, "_run_review_tests", run)
    return seen


def test_fake_run_writes_each_file_and_judges_it_by_hidden_tests(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    files: list[str] = []

    def hidden(workspace: Workspace, module: str) -> ReviewTestRun:
        [case] = [c for c in bench_code.CASES if c.tests == module]
        assert workspace.read_text(case.file) == case.reference
        files.append(case.file)
        return ReviewTestRun(ran=True, exit_code=0, passed=5)

    seen = judge(monkeypatch, hidden)
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch))
    assert files == [case.file for case in bench_code.CASES] and len(seen) == 6
    assert result.solved == 6 and result.version == bench_code.VERSION
    assert {(c.status, c.provider, c.model, c.passed) for c in result.cases} == {
        ("done", "fake", "fake-model", 5)
    }
    assert store.conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] > 0


def test_hidden_tests_never_reach_a_model(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    fake = bench_code.fake()
    monkeypatch.setattr(bench_code, "fake", lambda: fake)
    bench_code.run(store, "fake", ready_sandbox(monkeypatch), cases=bench_code.CASES[:2])
    text = "\n".join(m.content for request in fake.calls for m in request.messages)
    assert "test_round_trip" not in text and "test_empty" not in text
    assert "from_roman" in text  # the goal itself was given


def test_master_mode_makes_each_case_one_master_task(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    bench_code.run(
        store, "fake", ready_sandbox(monkeypatch), cases=bench_code.CASES[:1], master=True
    )
    [task] = store.conn.execute("SELECT id FROM tasks").fetchall()
    [part] = store.list_subtasks(task[0])
    assert part.master and part.description == bench_code.CASES[0].goal


@pytest.mark.parametrize(
    ("run", "tested", "solved", "judged", "reason"),
    [
        (ReviewTestRun(ran=True, exit_code=0, passed=3), True, True, True, None),
        (
            ReviewTestRun(ran=True, exit_code=1, passed=2, failed=1, failing=["test_a::x"]),
            True,
            False,
            True,
            "failing: test_a::x",
        ),
        (
            ReviewTestRun(ran=True, exit_code=1, errors=1, executor_setup_error="SyntaxError"),
            True,
            False,
            True,
            "SyntaxError",
        ),
        (
            ReviewTestRun(ran=True, exit_code=0, passed=0),
            True,
            False,
            True,
            "the hidden tests failed",
        ),
        (
            ReviewTestRun(ran=True, exit_code=0, report_unverified=True, passed=9),
            True,
            False,
            True,
            "no verified",
        ),
        (
            ReviewTestRun(ran=True, timed_out=True, report_missing=True),
            True,
            False,
            True,
            "timed out",
        ),
        (
            ReviewTestRun(ran=True, exit_code=0, passed=5, skipped=2),
            True,
            False,
            True,
            "skipped by the code",
        ),
        # The code's own doing counts against it.
        (
            ReviewTestRun(ran=False, reason_not_run="needs numpy", missing_packages=["numpy"]),
            False,
            False,
            True,
            "needs numpy",
        ),
        (
            ReviewTestRun(ran=False, reason_not_run="too large", copy_over_quota="too large"),
            False,
            False,
            True,
            "too large",
        ),
        # Anything else says nothing about the model.
        (
            ReviewTestRun(ran=False, reason_not_run="no sandbox", sandbox_unavailable=True),
            False,
            False,
            False,
            "no sandbox",
        ),
        # A disk low on space is not the code's (other programs write to it too).
        (ReviewTestRun(ran=True, disk_low=True, stopped="lost space"), False, False, False, "lost"),
        # The workspace growing past its quota while the tests ran is.
        (ReviewTestRun(ran=True, stopped="grew"), True, False, True, "grew"),
        (
            ReviewTestRun(ran=True, exit_code=0, passed=5, workspace_full="over quota"),
            True,
            False,
            True,
            "over quota",
        ),
        (
            ReviewTestRun(ran=False, disk_low=True, reason_not_run="low disk"),
            False,
            False,
            False,
            "low disk",
        ),
    ],
)
def test_what_counts_as_solved(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    run: ReviewTestRun,
    tested: bool,
    solved: bool,
    judged: bool,
    reason: str | None,
) -> None:
    judge(monkeypatch, lambda workspace, module: run)
    kept: list[bench_code.CaseResult] = []
    result = bench_code.run(
        store, "fake", ready_sandbox(monkeypatch), cases=bench_code.CASES[:1], keep=kept.append
    )
    [case] = result.cases
    assert (case.tested, case.solved, case.judged) == (tested, solved, judged)
    assert case.reason == reason if reason is None else reason in (case.reason or "")
    assert kept == ([case] if judged else [])
    if tested and not solved:
        assert case.failed >= 1


def test_a_file_not_written_is_not_solved(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, passed=1))
    other = bench_code.CodeCase("other", "other.py", "Explain what a list is.", "", "")
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), cases=(other,))
    [case] = result.cases
    assert not case.tested and not case.solved and case.reason == "other.py not written"
    assert case.judged and seen == []


def test_a_paused_case_ends_the_run_unjudged(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    step = {"description": "d", "acceptance_criteria": "c", "kind": "code", "depends_on": []}
    fake = (
        FakeLLM(name="fake")
        .on(PLAN, json.dumps({"subtasks": [step]}), repeat_last=True)
        .on("Execute", RateLimit(retry_after=3600), repeat_last=True)
    )
    monkeypatch.setattr(bench_code, "fake", lambda: fake)
    kept: list[bench_code.CaseResult] = []
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), keep=kept.append)
    assert result.stopped == "limit" and len(result.cases) == 1 and kept == []
    [case] = result.cases
    assert case.status == "active" and not case.judged and not case.tested


def test_turning_commands_off_stops_before_the_code_runs(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, passed=1))
    on = [True]

    def load() -> Any:
        on_now = on.pop() if on else False
        return make_config(permissions={"shell_execution": on_now})

    kept: list[bench_code.CaseResult] = []
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), load=load, keep=kept.append)
    assert result.stopped == "shell_off" and len(result.cases) == 1
    assert seen == [] and kept == [] and not result.cases[0].judged


_FAKE = bench_code.fake


class _FirstExecute:
    """The scripted fake, but the first executor call gets `step` instead."""

    name = "fake"

    def __init__(self, step: Any) -> None:
        self.fake = _FAKE()
        self.first = FakeLLM(name="fake").on("Execute", step)
        self.done = False

    def complete(self, request: Any) -> Any:
        if not self.done and request.prompt.startswith("Execute"):
            self.done = True
            return self.first.complete(request)
        return self.fake.complete(request)


def test_commands_turned_off_and_on_during_a_case_leave_it_unjudged(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    command = {"tool": "run_command", "args": {"command": ["python3", "-V"]}}
    monkeypatch.setattr(
        bench_code, "fake", lambda: _FirstExecute(json.dumps({"tool_calls": [command]}))
    )
    reads = [False]  # off at the first read (the refused command), on after

    def load() -> Any:
        return make_config(permissions={"shell_execution": reads.pop() if reads else True})

    kept: list[bench_code.CaseResult] = []
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), load=load, keep=kept.append)
    assert reads == [] and result.stopped == "shell_off" and kept == []
    assert not result.cases[0].judged


def test_a_short_pause_is_waited_for(
    store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    monkeypatch.setattr(bench_code, "fake", lambda: _FirstExecute(RateLimit(retry_after=30)))
    waits: list[float] = []
    result = bench_code.run(
        store,
        "fake",
        ready_sandbox(monkeypatch),
        cases=bench_code.CASES[:2],
        on_pause=waits.append,
        sleep=clock.sleep,
    )
    assert result.stopped is None and result.solved == 2
    assert waits and 0 < waits[0] <= 30


class _LoggingFailures:
    """A fake whose failed calls are in the call log, as a real provider's are."""

    name = "fake"

    def __init__(self, llm: FakeLLM, store: Store) -> None:
        from desman.core import calls

        self.llm = llm
        self.record = calls.recorder(store.conn)

    def complete(self, request: Any) -> Any:
        from desman.llm.openai_compat import CallRecord

        try:
            return self.llm.complete(request)
        except Exception as e:
            self.record(
                CallRecord(
                    provider="fake",
                    model="fake-model",
                    key_id=None,
                    prompt_hash="h",
                    response_hash=None,
                    prompt_tokens=0,
                    completion_tokens=0,
                    latency_ms=0,
                    http_status=401,
                    error_kind="rejected",
                    error=str(e),
                )
            )
            raise


def test_a_provider_failing_a_task_stops_the_run_unjudged(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    step = {"description": "d", "acceptance_criteria": "c", "kind": "code", "depends_on": []}
    good = '{"summary": "nothing written"}'
    fake = (
        FakeLLM(name="fake")
        .on(PLAN, json.dumps({"subtasks": [step]}), repeat_last=True)
        .on("Execute", good, Rejected(status=401), repeat_last=True)
        .on("Review", '{"verdict": "retry", "feedback": "write the file"}', repeat_last=True)
    )
    monkeypatch.setattr(bench_code, "fake", lambda: _LoggingFailures(fake, store))
    kept: list[bench_code.CaseResult] = []
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), keep=kept.append)
    assert result.stopped == "provider" and len(result.cases) == 1 and kept == []
    [case] = result.cases
    assert case.status in ("needs_human", "failed") and not case.judged


def test_tests_passing_on_an_unfinished_task_say_why_unsolved(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=4))
    fake = bench_code.fake()
    monkeypatch.setattr(bench_code, "fake", lambda: _Reviewing(fake))
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), cases=bench_code.CASES[:1])
    [case] = result.cases
    assert case.tested and not case.solved and case.judged
    assert case.reason == f"the task ended {case.status}" and case.status != "done"


class _Reviewing:
    """The scripted fake whose reviewer always escalates (its own route comes first)."""

    name = "fake"

    def __init__(self, fake: FakeLLM) -> None:
        self.fake = fake
        self.reviewer = FakeLLM(name="fake").on(
            "Review", '{"verdict": "escalate", "feedback": "unsure"}', repeat_last=True
        )

    def complete(self, request: Any) -> Any:
        if request.prompt.startswith("Review"):
            return self.reviewer.complete(request)
        return self.fake.complete(request)


def test_tests_that_cannot_run_stop_the_run(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    down = ReviewTestRun(ran=False, reason_not_run="no sandbox", sandbox_unavailable=True)
    judge(monkeypatch, lambda workspace, module: down)
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch))
    assert result.stopped == "tests" and len(result.cases) == 1
    assert result.cases[0].infrastructure and not result.cases[0].judged


def test_a_refusal_caused_by_the_work_is_not_a_providers(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's required tests need a package: a permanent failure with every model call
    answered. The case counts against the code, and the run goes on."""
    from desman.core.models import SubtaskSpec, TaskSpec
    from desman.core.retry import FailureKind
    from desman.core.states import Actor, SubtaskStatus

    task = store.create_task(
        TaskSpec(goal="g", subtasks=[SubtaskSpec(description="d", acceptance_criteria="c")])
    )
    [sub] = store.list_subtasks(task)
    claimed = store.claim("w", task_id=task)
    assert claimed is not None
    calls_ok = bench.Recorded(FakeLLM(name="x").on("", "ok"), store.conn)
    from desman.core import calls as call_log
    from desman.llm.base import Message, Request

    with call_log.for_(call_log.Purpose(call_log.Role.EXECUTOR, task, sub.id)):
        calls_ok.complete(Request(messages=[Message(role="user", content="hi")]))
    store.record_failure(
        claimed.id,
        SubtaskStatus.RUNNING,
        Actor.EXECUTOR,
        FailureKind.PERMANENT,
        lease=claimed.lease_token,
        reason="needs numpy",
    )
    assert not bench_code._provider_failed(store, task)
    store.conn.execute(
        "INSERT INTO model_calls (provider, model, task_id, prompt_hash, latency_ms, error_kind) "
        "VALUES ('p', 'm', ?, 'h', 0, 'server')",
        (task,),
    )
    assert bench_code._provider_failed(store, task)


def test_a_case_without_a_good_executor_call_names_the_model_but_is_not_kept(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    other = bench_code.CodeCase("other", "other.py", "Explain what a list is.", "", "")
    monkeypatch.setattr(runs, "models", lambda *a, **k: runs.Models(bench_code.fake(), None))
    result = bench_code.run(
        store,
        "real",
        ready_sandbox(monkeypatch),
        provider="groq",
        model="m1",
        cases=(other,),
    )
    [case] = result.cases
    assert (case.provider, case.model) == ("groq", "m1")
    # No executor call got an answer (no call at all here): a provider's failure, not the code's.
    assert not case.judged


def test_the_persons_limits_do_not_change_the_measure(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    seen: list[Any] = []
    real = runs.coordinator

    def coordinator(store: Store, models: Any, access: Any, config: Any, **kwargs: Any) -> Any:
        seen.append(config.tuning)
        return real(store, models, access, config, **kwargs)

    monkeypatch.setattr(runs, "coordinator", coordinator)
    monkeypatch.setattr(runs, "models", lambda *a, **k: runs.Models(bench_code.fake(), None))
    tuned = make_config(tuning={"max_attempts": 2, "models": {"code": "groq/m1"}})
    bench_code.run(
        store, "real", ready_sandbox(monkeypatch), config=tuned, cases=bench_code.CASES[:1]
    )
    [tuning] = seen
    assert tuning.max_attempts is None and tuning.models.code == "groq/m1"


def test_a_named_model_keeps_its_label(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    judge(monkeypatch, lambda workspace, module: ReviewTestRun(ran=True, exit_code=0, passed=1))
    monkeypatch.setattr(
        runs, "models", lambda *a, **k: runs.Models(bench.Recorded(_FAKE(), store.conn), None)
    )
    result = bench_code.run(
        store,
        "real",
        ready_sandbox(monkeypatch),
        provider="groq",
        model="m1",
        cases=bench_code.CASES[:1],
    )
    [case] = result.cases
    assert (case.provider, case.model, case.judged) == ("groq", "m1", True)


def test_an_answered_alias_is_credited_to_the_model_asked() -> None:
    lineup = (("groq", "llama-3.3-70b"), ("groq", "qwen"), ("nvidia", "big"))
    assert bench_code._requested("nvidia", "big-2025-01", lineup) == ("nvidia", "big")
    assert bench_code._requested("groq", "qwen", lineup) == ("groq", "qwen")
    # Two models of the provider asked: the answer's own name stays.
    assert bench_code._requested("groq", "llama-0125", lineup) == ("groq", "llama-0125")


def test_hidden_tests_that_cannot_be_copied_stop_the_run(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(workspace: Workspace, module: str) -> ReviewTestRun:
        raise PermissionError("denied")

    judge(monkeypatch, broken)
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch))
    assert result.stopped == "tests" and len(result.cases) == 1
    [case] = result.cases
    assert not case.judged and case.infrastructure and "denied" in (case.reason or "")


def test_a_failed_first_insert_takes_no_run_number() -> None:
    conn = db.open_db()
    try:
        keep = bench_code.Keeper(conn, 1, "real")
        bad = case("a", True).model_copy(update={"tested": False})
        with pytest.raises(sqlite3.IntegrityError):
            keep(bad)
        assert keep.run is None
        keep(case("a", True))
        assert keep.run == 1
    finally:
        conn.close()


def test_switches_are_read_live() -> None:
    from desman.core.policy import Permission
    from desman.core.tools import builtin_registry

    on = {Permission.SHELL, Permission.NETWORK}
    access = bench_code.access(lambda: frozenset(on))
    run_command = builtin_registry().get("run_command")
    web = builtin_registry().get("web_search")
    assert run_command is not None and web is not None
    assert access.refusal(run_command) is None
    assert access.refusal(web) is not None  # never the network, whatever the person allows
    on.clear()
    assert access.refusal(run_command) is not None


@pytest.mark.skipif(sys.platform == "win32", reason="bwrap and its folders are Linux's")
def test_cases_hidden_where_the_sandbox_could_read_them(monkeypatch: pytest.MonkeyPatch) -> None:
    class Box:
        backend = "bwrap"

    box: Any = Box()
    monkeypatch.setattr(bench_code, "__file__", "/usr/lib/python3/dist-packages/x/bench_code.py")
    assert bench_code.exposed(box) == "/usr"
    Box.backend = "docker"
    assert bench_code.exposed(box) is None
    Box.backend = "bwrap"
    monkeypatch.setattr(bench_code, "__file__", "/home/someone/desman/src/desman/bench_code.py")
    assert bench_code.exposed(box) is None
    # Installed straight into an interpreter outside /usr (conda, pyenv): bound as its runtime.
    monkeypatch.setattr(sys, "base_prefix", "/home/someone/conda")
    monkeypatch.setattr(bench_code, "__file__", "/home/someone/conda/lib/site/desman/bench_code.py")
    assert bench_code.exposed(box) == "/home/someone/conda"


def test_code_filling_the_workspace_counts_against_it(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    full = ReviewTestRun(ran=True, stopped="over quota", workspace_full="over quota")
    judge(monkeypatch, lambda workspace, module: full)
    result = bench_code.run(store, "fake", ready_sandbox(monkeypatch), cases=bench_code.CASES[:1])
    [case] = result.cases
    assert case.judged and case.tested and not case.solved and case.failed == 1


def test_a_benchmark_database_takes_the_persons_approval(tmp_path: Path) -> None:
    from desman.core import protected

    person, run = db.open_db(tmp_path / "a.db"), db.open_db(tmp_path / "b.db")
    try:
        protected.carry(person, run)  # the release, taken as approved by the first check
        protected.carry(person, run)  # only once
        rows = run.execute("SELECT source, note FROM protected_approvals").fetchall()
        assert [tuple(r) for r in rows] == [
            ("operator", "the person's approval, for a run beside theirs")
        ]
        protected.require(run)
    finally:
        person.close()
        run.close()


def test_killed_runs_are_swept(tmp_path: Path) -> None:
    old, fresh = tmp_path / "desman-codebench-old", tmp_path / "desman-codebench-new"
    for folder in (old, fresh):
        folder.mkdir()
        (folder / "desman.db").write_text("")
    os.utime(old / "desman.db", (1, 1))
    os.utime(old, (1, 1))
    bench_cli._sweep(tmp_path)
    assert not old.exists() and fresh.exists()


PROBLEM = Sandbox().unavailable() if sys.platform.startswith("linux") else "Linux only"
if PROBLEM is not None and os.environ.get("DESMAN_REQUIRE_SANDBOX"):  # set in CI
    raise RuntimeError(f"DESMAN_REQUIRE_SANDBOX is set, but there is no sandbox: {PROBLEM}")


@pytest.mark.skipif(PROBLEM is not None, reason=f"no sandbox here: {PROBLEM}")
def test_fake_run_in_the_real_sandbox(store: Store) -> None:
    result = bench_code.run(store, "fake", Sandbox(), cases=bench_code.CASES[:2])
    assert [c.solved for c in result.cases] == [True, True]
    assert result.cases[0].passed == 28


# ── Keeping runs, and the share by model ─────────────────────────────────────


def case(
    id: str, solved: bool, model: str | None = "m1", status: str = "done"
) -> bench_code.CaseResult:
    return bench_code.CaseResult(
        id=id,
        status=status,
        tested=True,
        solved=solved,
        passed=3,
        failed=0 if solved else 1,
        provider=None if model is None else "groq",
        model=model,
    )


def test_shares_count_finished_real_cases_of_the_newest_set() -> None:
    conn = db.open_db()
    try:
        assert bench_code.shares(conn) == []
        real = bench_code.Result(
            version=1,
            mode="real",
            cases=[
                case("a", True),
                case("b", False),
                case("c", True, "m2"),
                case("d", False, None),
                case("e", False, status="active"),
            ],
        )
        assert bench_code.record(conn, real) == 1
        assert bench_code.record(conn, real) == 2
        bench_code.record(conn, bench_code.Result(version=1, mode="fake", cases=[case("a", True)]))
        shares = bench_code.shares(conn)
        assert [(s.model, s.solved, s.cases, s.runs) for s in shares] == [
            ("m2", 2, 2, 2),
            ("m1", 2, 4, 2),
        ]
        bench_code.record(conn, bench_code.Result(version=2, mode="real", cases=[case("a", False)]))
        assert [(s.model, s.solved, s.cases) for s in bench_code.shares(conn)] == [("m1", 0, 1)]
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("UPDATE code_checks SET solved = 1")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute("DELETE FROM code_checks")
    finally:
        conn.close()


def test_a_database_from_before_code_checks_upgrades(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "old.db")
    try:
        db.migrate(conn, db.MIGRATIONS[:56])
        conn.execute(
            "INSERT INTO master_checks (model, version, outcome, result_json) "
            "VALUES ('groq/x', 1, 'passed', '{}')"
        )
        conn.commit()
        assert db.migrate(conn) == len(db.MIGRATIONS) - 56
        assert bench_code.shares(conn) == []
        assert conn.execute("SELECT COUNT(*) FROM master_checks").fetchone()[0] == 1
    finally:
        conn.close()


def test_solved_needs_tested() -> None:
    conn = db.open_db()
    try:
        untested = case("a", True).model_copy(update={"tested": False})
        with pytest.raises(sqlite3.IntegrityError):
            bench_code.record(conn, bench_code.Result(version=1, mode="real", cases=[untested]))
        assert conn.execute("SELECT COUNT(*) FROM code_checks").fetchone()[0] == 0
    finally:
        conn.close()


# ── The command ──────────────────────────────────────────────────────────────


def desman(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def allow_commands(on: bool = True) -> None:
    open_config().save(make_config(permissions={"shell_execution": on}))


def test_command_refuses_without_shell_execution() -> None:
    allow_commands(False)
    result = desman("bench", "code")
    assert result.exit_code == 1 and "shell_execution" in result.output


def test_command_refuses_without_a_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_commands()
    monkeypatch.setattr(Sandbox, "unavailable", lambda self: "bwrap missing")
    result = desman("bench", "code")
    assert result.exit_code == 1 and "bwrap missing" in result.output


def test_command_runs_records_and_stats_show_the_share(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_commands()
    monkeypatch.setattr(Sandbox, "unavailable", lambda self: None)
    given: dict[str, Any] = {}

    def run(store: Store, mode: str, sandbox: Sandbox, **kwargs: Any) -> bench_code.Result:
        given.update(
            kwargs,
            mode=mode,
            folder=Path(store.conn.execute("PRAGMA database_list").fetchone()[2]).parent,
        )
        assert kwargs["calls_conn"] is not store.conn and kwargs["load"]().permissions
        cases = [case("roman", True), case("calc", False)]
        for each in cases:
            kwargs["keep"](each)
        return bench_code.Result(version=bench_code.VERSION, mode="real", cases=cases)

    monkeypatch.setattr(bench_code, "run", run)
    result = desman("bench", "code", "groq/m1", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output.splitlines()[-1])
    assert (data["run"], data["solved"], data["total"]) == (1, 1, 2)
    assert (given["mode"], given["provider"], given["model"]) == ("real", "groq", "m1")
    assert not given["folder"].exists()  # the run's own database is gone

    shown = desman("bench", "code")
    assert shown.exit_code == 0 and "Solved: 1 of 2." in shown.output
    assert given["provider"] is None and given["model"] is None

    stats = desman("stats")
    assert stats.exit_code == 0 and "Code tasks with hidden tests" in stats.output
    assert "groq/m1" in stats.output and "50%" in stats.output
    data = json.loads(desman("stats", "--json").output)
    assert data["code_bench"][0] | {"last": None} == {
        "provider": "groq",
        "model": "m1",
        "cases": 4,
        "solved": 2,
        "runs": 2,
        "last": None,
    }


def test_command_refuses_a_key_as_the_model() -> None:
    allow_commands()
    result = desman("bench", "code", "groq/gsk_" + "a" * 48)
    assert result.exit_code == 1 and "gsk_" not in result.output


def test_the_chat_gets_no_reasons(monkeypatch: pytest.MonkeyPatch) -> None:
    from desman import commands

    allow_commands()
    monkeypatch.setattr(Sandbox, "unavailable", lambda self: None)
    failing = case("roman", False).model_copy(update={"reason": "failing: test_known[4-IV]"})
    monkeypatch.setattr(
        bench_code,
        "run",
        lambda store, mode, sandbox, **kwargs: bench_code.Result(
            version=bench_code.VERSION, mode="real", cases=[failing]
        ),
    )
    conn = db.open_db()
    try:
        ctx = commands.Context(
            store=Store(conn),
            manager=open_config(),
            start_task=lambda *args: None,
            resume_task=lambda task: False,
        )
        proposal = commands._bench_code(ctx, commands.BenchCodeArgs())
        outcome = proposal.apply()
    finally:
        conn.close()
    assert "reason" not in json.dumps(outcome.data) and outcome.data["cases"][0]["id"] == "roman"


def test_the_chat_entry_asks_first(monkeypatch: pytest.MonkeyPatch) -> None:
    from desman import commands

    [entry] = [e for e in commands.CATALOG if e.name == "bench code"]
    assert entry.kind is commands.Kind.CHANGE
    allow_commands(False)
    assert bench_cli.notice(None).startswith("Run the code tasks")
