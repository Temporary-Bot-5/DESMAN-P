"""Proposals of kind code (ROADMAP SC.2, ADR 0025 §2a): a done self-change task becomes one;
the proposed version is made by the rules of the table (1–6) for evaluate and apply alike; the
checks judge both versions with HEAD's tests; apply and revert go through git as in 5.6."""

# ruff: noqa: F811  (the fixture of test_selfcode, imported, is the tests' argument)

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeClock
from desman import applying, bench, code_proposals, evaluation, improve, proposals_cli, selfcode
from desman.config import open_config
from desman.core import db, proposals
from desman.core.models import SubtaskSpec, TaskSpec
from desman.core.proposals import Kind, Proposal, Status
from desman.core.sandbox import Sandbox
from desman.core.states import TaskStatus
from desman.core.store import Store
from test_selfcode import MIGRATIONS_V1, _git, _run, repo  # noqa: F401

GREET = 'def greet(name: str) -> str:\n    return f"Hi, {name}"\n'
NEW_TEST = "from desman.greet import greet\n\n\ndef test_hi() -> None:\n    assert greet('A')\n"


@pytest.fixture(autouse=True)
def no_git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.delenv(f"GIT_{name}_NAME", raising=False)
        monkeypatch.delenv(f"GIT_{name}_EMAIL", raising=False)


def commit(repo: Path, files: dict[str, str], message: str = "more") -> str:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return selfcode.head(repo)


def diff_of(repo: Path, base: str, after: dict[str, str | None]) -> tuple[str, list[str]]:
    """The diff code builds for `after` (None: removed) over `base`, as SC.1 builds it."""
    before = selfcode.snapshot(repo, base)
    files = sorted(after)
    new = {f: text.encode() for f, text in after.items() if text is not None}
    return selfcode._diff(files, {f: before[f] for f in files if f in before}, new), files


def record(
    store: Store, repo: Path, diff: str, files: list[str], base: str | None = None
) -> Proposal:
    task = store.create_task(
        TaskSpec(goal="Change it", subtasks=[SubtaskSpec(description="x", acceptance_criteria="y")])
    )
    found = proposals.record_code(
        store.conn,
        task,
        summary="Change it",
        details={"base": base or selfcode.head(repo), "files": files, "task": task},
        diff=diff,
    )
    assert found is not None
    return found


def a_proposal(store: Store, repo: Path, after: dict[str, str | None]) -> Proposal:
    diff, files = diff_of(repo, selfcode.head(repo), after)
    return record(store, repo, diff, files)


def built(repo: Path, p: Proposal) -> tuple[code_proposals.Built, dict[str, bytes]]:
    head = selfcode.head(repo)
    with applying._worktrees(repo, head, 1) as [tree]:
        made = code_proposals.build(repo, tree, p, head)
        code_proposals.put_tests_back(tree, made)
        contents = {
            f: (tree / f).read_bytes()
            for f in [*made.files, "tests/test_greet.py"]
            if (tree / f).is_file()
        }
    return made, contents


# ── Where a proposal comes from ─────────────────────────────────────────────


def test_a_done_self_change_task_becomes_a_code_proposal(
    store: Store, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    edit = {"repo/src/desman/greet.py": GREET, "repo/tests/test_hi.py": NEW_TEST}
    task, _ = _run(store, clock, tmp_path, repo, edit)
    assert store.task_status(task) is TaskStatus.DONE
    [p] = improve.settle(store)
    assert p.kind is Kind.CODE and p.status is Status.PROPOSED
    assert p.summary == "Change the greeting"  # the person's goal, not the model's words
    files = ["src/desman/greet.py", "tests/test_hi.py"]
    assert p.details == {"base": selfcode.head(repo), "files": files, "task": task}
    assert p.diff is not None and '+    return f"Hi' in p.diff
    assert improve.changed(p) == files
    assert code_proposals.adopt(store) == [] and improve.settle(store) == []


def test_a_self_change_task_that_did_not_finish_leaves_none(
    store: Store, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    task, _ = _run(store, clock, tmp_path, repo, None)  # changed nothing: refused, not done
    assert store.task_status(task) is not TaskStatus.DONE
    assert code_proposals.adopt(store) == []


def test_a_code_proposal_is_never_analysing_and_never_settled_again(
    store: Store, repo: Path
) -> None:
    p = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            "INSERT INTO proposals (task_id, kind) VALUES (?, 'code')",
            (
                store.create_task(
                    TaskSpec(
                        goal="g", subtasks=[SubtaskSpec(description="x", acceptance_criteria="y")]
                    )
                ),
            ),
        )
    assert not proposals.settle(store.conn, p.id, Status.NOTHING)
    assert (
        proposals.record_code(store.conn, p.task_id, summary="again", details={}, diff="x") is None
    )


def test_the_analyst_does_not_read_code_proposals(store: Store, repo: Path) -> None:
    a_proposal(store, repo, {"src/desman/greet.py": GREET})
    spec = improve.spec(store, None, None)
    assert spec is None or spec.subtasks[0].inputs["earlier_proposals"] == []


def test_a_database_from_before_code_proposals_upgrades(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "old.db")
    db.migrate(conn, db.MIGRATIONS[:57])
    conn.execute(
        "INSERT INTO tasks (id, goal, priority, created_at, max_attempts, max_transient, tools, "
        "origin) VALUES ('t', 'g', 50, '2026-12-01', 5, 5, 'granted', 'local')"
    )
    conn.execute("INSERT INTO proposals (task_id) VALUES ('t')")
    conn.commit()
    assert db.migrate(conn) == len(db.MIGRATIONS) - 57
    [p] = proposals.listing(conn)
    assert p.kind is Kind.PROMPT and p.status is Status.ANALYSING
    conn.close()


# ── The proposed version (rules 1–6) ────────────────────────────────────────


def test_the_proposed_version_is_its_diff_with_heads_tests_put_back(
    store: Store, repo: Path
) -> None:
    changed_test = FILES_TEST.replace("Hello", "Hi")
    p = a_proposal(
        store,
        repo,
        {
            "src/desman/greet.py": GREET,
            "tests/test_hi.py": NEW_TEST,
            "tests/test_greet.py": changed_test,
            "docs/notes.md": None,
        },
    )
    made, contents = built(repo, p)
    assert made.files == sorted(p.details["files"])
    assert made.changed_tests == ["tests/test_greet.py"]
    assert contents["src/desman/greet.py"] == GREET.encode()
    assert contents["tests/test_hi.py"] == NEW_TEST.encode()
    assert contents["tests/test_greet.py"] == FILES_TEST.encode()  # HEAD's: it judges
    assert "docs/notes.md" not in contents


FILES_TEST = (
    "from desman.greet import greet\n\n\ndef test_greet() -> None:\n"
    '    assert greet("A") == "Hello, A"\n'
)


def test_the_changed_old_tests_are_known_before_any_evaluation(store: Store, repo: Path) -> None:
    p = a_proposal(
        store, repo, {"tests/test_greet.py": FILES_TEST + "\n", "tests/test_hi.py": NEW_TEST}
    )
    assert code_proposals.changed_tests(p) == ["tests/test_greet.py"]
    assert code_proposals.added(p) == {"tests/test_hi.py"}


def test_another_file_changed_since_does_not_matter(store: Store, repo: Path) -> None:
    p = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    commit(repo, {"docs/notes.md": "# Other\n"})
    made, _ = built(repo, p)
    assert made.files == ["src/desman/greet.py"]


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("unknown base", "is not here"),
        ("ignored file", "ignored by git in this checkout"),
        ("file changed since", "changed since commit"),
        ("does not apply", "changed since commit"),
        ("more files than named", "other files than it names"),
        ("executable new file", "not the one its files make"),
        ("protected at head", "protected"),
        ("old migration", "migration already in db.MIGRATIONS"),
    ],
)
def test_a_proposal_breaking_a_rule_is_refused(
    store: Store, repo: Path, case: str, refusal: str
) -> None:
    base = selfcode.head(repo)
    after: dict[str, str | None] = {"src/desman/greet.py": GREET}
    if case == "old migration":
        after = {"src/desman/core/db.py": MIGRATIONS_V1.replace("(y)", "(z)")}
    diff, files = diff_of(repo, base, after)
    if case == "unknown base":
        base = "0" * 40
    elif case in ("file changed since", "does not apply"):
        commit(repo, {"src/desman/greet.py": "def greet(name: str) -> str:\n    return name\n"})
    elif case == "more files than named":
        other, _ = diff_of(repo, base, {"docs/notes.md": "# Changed\n"})
        diff += other
    elif case == "ignored file":
        commit(repo, {".gitignore": "*.log\n"})
        base = selfcode.head(repo)
        diff, files = diff_of(repo, base, {"docs/run.log": "x\n"})
    elif case == "executable new file":
        diff, files = diff_of(repo, base, {"src/desman/new.py": "X = 1\n"})
        diff = diff.replace("new file mode 100644", "new file mode 100755")
    elif case == "protected at head":
        manifest = (repo / "src/desman/protected.toml").read_text()
        commit(
            repo,
            {
                "src/desman/protected.toml": manifest.replace(
                    "[checkout]", f'"greet.py" = "{"2" * 64}"\n\n[checkout]'
                )
            },
        )
    p = record(store, repo, diff, files, base)
    with pytest.raises(code_proposals.Refused, match=refusal):
        built(repo, p)


def test_a_new_migration_may_be_appended(store: Store, repo: Path) -> None:
    grown = MIGRATIONS_V1.replace(
        '    "CREATE TABLE b (y)",\n', '    "CREATE TABLE b (y)",\n    "CREATE TABLE c (z)",\n'
    )
    p = a_proposal(store, repo, {"src/desman/core/db.py": grown})
    made, _ = built(repo, p)
    assert made.files == ["src/desman/core/db.py"]


# ── Judging ─────────────────────────────────────────────────────────────────


def side(
    failed: list[str] | None = None,
    *,
    passed: dict[str, bool] | None = None,
    finished: bool = True,
    bench_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    checks: dict[str, Any] = {
        c: {"passed": (passed or {}).get(c, True), "exit_code": 0, "output": ""}
        for c in ("ruff", "format", "mypy")
    }
    checks["pytest"] = {
        "passed": not failed,
        "failed": failed or [],
        "finished": finished,
        "counts": {"passed": 4 - len(failed or []), "failed": len(failed or [])},
    }
    return {"checks": checks, "bench": RESULT if bench_result is None else bench_result}


RESULT = bench.Result(
    version=bench.VERSION, mode="fake", source="x", cases=[], stats={}
).model_dump(mode="json")


@pytest.fixture
def same_bench(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench, "compare", lambda base, candidate: "same")


@pytest.mark.usefixtures("same_bench")
def test_a_test_failing_only_on_the_proposed_version_makes_it_worse() -> None:
    candidate = side(["tests/test_a.py::t2", "tests/test_a.py::t1"])
    verdict, reason = code_proposals.judge(side(["tests/test_a.py::t1"]), candidate)
    assert (
        verdict == "worse" and reason is None and candidate["why"] == ["1 test(s) fail that passed"]
    )
    assert candidate["new_failures"] == ["tests/test_a.py::t2"] and candidate["fixed"] == []


@pytest.mark.usefixtures("same_bench")
def test_a_test_fixed_makes_it_better_and_nothing_new_the_same() -> None:
    assert code_proposals.judge(side(["tests/test_a.py::t1"]), side()) == ("better", None)
    assert code_proposals.judge(side(["tests/test_a.py::t1"]), side(["tests/test_a.py::t1"])) == (
        "same",
        None,
    )


@pytest.mark.usefixtures("same_bench")
def test_a_check_that_stops_passing_makes_it_worse() -> None:
    candidate = side(passed={"mypy": False})
    assert code_proposals.judge(side(), candidate) == ("worse", None)
    assert candidate["why"] == ["mypy fails"]
    assert code_proposals.judge(side(passed={"ruff": False}), side())[0] == "better"


def test_the_current_version_not_finishing_is_a_failed_evaluation() -> None:
    assert code_proposals.judge(side(finished=False), side())[0] == "failed"
    base = side()
    base["bench"] = None
    assert code_proposals.judge(base, side())[0] == "failed"


@pytest.mark.usefixtures("same_bench")
def test_the_proposed_version_not_finishing_is_worse() -> None:
    assert code_proposals.judge(side(), side(finished=False))[0] == "worse"
    candidate = side()
    candidate["bench"] = None
    assert code_proposals.judge(side(), candidate)[0] == "worse"


def test_the_benchmark_decides_when_the_checks_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench, "compare", lambda base, candidate: "better")
    assert code_proposals.judge(side(), side()) == ("better", None)
    monkeypatch.setattr(bench, "compare", lambda base, candidate: "worse")
    assert code_proposals.judge(side(), side())[0] == "worse"


# ── Evaluating ──────────────────────────────────────────────────────────────


def _evaluate(
    store: Store,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    p: Proposal,
    fail: Callable[[Path, list[str] | None, int], list[str]],
) -> tuple[proposals.Evaluation, list[tuple[str, str, tuple[str, ...]]]]:
    """Evaluate `p` with checks faked: `fail(tree, paths, nth pytest run of that tree)` says
    which tests fail."""
    seen: list[tuple[str, str, tuple[str, ...]]] = []
    runs: dict[str, int] = {}
    monkeypatch.setattr(evaluation, "isolation", lambda box=None: None)
    monkeypatch.setattr(evaluation, "_probe_runtime", lambda box, python, home: None)

    def run_check(
        check: str,
        tree: Path,
        python: str,
        box: Sandbox,
        *,
        paths: list[str] | None = None,
        empty_ok: bool = False,
    ) -> dict[str, Any]:
        seen.append((tree.name, check, tuple(paths or ())))
        if check != "pytest":
            return {"passed": True, "exit_code": 0, "output": ""}
        assert (tree / "tests/test_greet.py").read_text() == FILES_TEST  # HEAD's, both sides
        runs[tree.name] = runs.get(tree.name, 0) + 1
        failed = fail(tree, paths, runs[tree.name])
        return {
            "passed": not failed,
            "failed": failed,
            "finished": True,
            "counts": {"passed": 3 - len(failed)},
        }

    monkeypatch.setattr(code_proposals, "run_check", run_check)
    monkeypatch.setattr(evaluation, "_run", lambda *a, **k: bench.Result.model_validate(RESULT))
    done = code_proposals.evaluate(
        store.conn, p, mode="fake", tuning=open_config().load().tuning, repo=repo, box=Sandbox()
    )
    return done, seen


CHANGE: dict[str, str | None] = {
    "src/desman/greet.py": GREET,
    "tests/test_greet.py": FILES_TEST.replace("Hello", "Hi"),
    "tests/test_hi.py": NEW_TEST,
}


@pytest.mark.usefixtures("same_bench")
def test_evaluate_judges_by_heads_tests_and_runs_new_ones_apart(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, CHANGE)

    def fail(tree: Path, paths: list[str] | None, nth: int) -> list[str]:
        if paths == ["tests/test_hi.py"]:
            return []
        assert not (tree / "tests/test_hi.py").exists()  # HEAD's tests run without it
        hi = "Hi" in (tree / "src/desman/greet.py").read_text()
        return ["tests/test_greet.py::test_greet"] if hi else []

    done, seen = _evaluate(store, repo, monkeypatch, p, fail)
    assert done.verdict == "worse"
    assert done.candidate is not None
    assert done.candidate["new_failures"] == ["tests/test_greet.py::test_greet"]
    assert done.candidate["changed_tests"] == ["tests/test_greet.py"]
    assert done.candidate["new_tests"] == ["tests/test_hi.py"]
    assert [(t, c) for t, c, _ in seen] == [
        *[("current", c) for c in code_proposals.CHECKS],
        *[("proposed", c) for c in code_proposals.CHECKS],
        ("proposed", "pytest"),  # its new tests
        ("proposed", "pytest"),  # the new failure once more
    ]
    assert seen[-2][2] == ("tests/test_hi.py",)
    assert seen[-1][2] == ("tests/test_greet.py::test_greet",)
    assert (Path(repo) / "src/desman/greet.py").read_text() != GREET  # the checkout untouched
    assert "desman-code-eval" not in _git(repo, "worktree", "list")
    proposals_cli.print_evaluation(done)  # every label is there
    proposals_cli.print_proposal(store, p)


@pytest.mark.usefixtures("same_bench")
def test_a_test_that_passes_when_run_again_is_only_noted(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, {"docs/notes.md": "# Changed\n"})

    def fail(tree: Path, paths: list[str] | None, nth: int) -> list[str]:
        if tree.name != "proposed" or nth > 1:
            return []
        return ["tests/test_x.py::t", "tests/test_y.py"]  # a module that did not import

    done, _ = _evaluate(store, repo, monkeypatch, p, fail)
    # Alone they pass: maybe flaky, maybe only after other tests. The person decides.
    assert done.verdict == "worse" and done.candidate is not None
    assert done.candidate["checks"]["pytest"]["passed_alone"] == [
        "tests/test_x.py::t",
        "tests/test_y.py",
    ]
    proposals_cli.print_evaluation(done)


@pytest.mark.usefixtures("same_bench")
def test_a_module_failing_again_inside_is_not_said_to_pass_alone(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, {"docs/notes.md": "# Changed\n"})

    def fail(tree: Path, paths: list[str] | None, nth: int) -> list[str]:
        if tree.name != "proposed":
            return []
        return ["tests/test_y.py"] if nth == 1 else ["tests/test_y.py::test_a"]

    done, _ = _evaluate(store, repo, monkeypatch, p, fail)
    assert done.candidate is not None
    assert "passed_alone" not in done.candidate["checks"]["pytest"]


@pytest.mark.usefixtures("same_bench")
def test_a_new_module_named_the_other_way_runs_too(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, {"tests/greet_test.py": NEW_TEST, "tests/helper.py": "X = 1\n"})

    def fail(tree: Path, paths: list[str] | None, nth: int) -> list[str]:
        return ["tests/greet_test.py::test_hi"] if paths == ["tests/greet_test.py"] else []

    done, seen = _evaluate(store, repo, monkeypatch, p, fail)
    assert ("proposed", "pytest", ("tests/greet_test.py",)) in seen
    assert done.verdict == "worse"


@pytest.mark.usefixtures("same_bench")
def test_its_new_tests_failing_make_it_worse(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, {"tests/test_hi.py": NEW_TEST})

    def fail(tree: Path, paths: list[str] | None, nth: int) -> list[str]:
        return ["tests/test_hi.py::test_hi"] if paths == ["tests/test_hi.py"] else []

    done, _ = _evaluate(store, repo, monkeypatch, p, fail)
    assert done.verdict == "worse" and done.candidate is not None
    assert done.candidate["new_failures"] == ["tests/test_hi.py::test_hi"]


@pytest.mark.usefixtures("same_bench")
def test_fewer_of_heads_tests_passing_is_worse() -> None:
    candidate = side()
    candidate["checks"]["pytest"]["counts"] = {"passed": 1}
    verdict, _ = code_proposals.judge(side(), candidate)
    assert verdict == "worse" and "fewer of HEAD's tests ran" in candidate["why"][0]


@pytest.mark.usefixtures("same_bench")
def test_tests_fixed_do_not_hide_tests_gone() -> None:
    base = side(["tests/test_a.py::t1"])  # 3 passed, 1 failed
    candidate = side()
    candidate["checks"]["pytest"]["counts"] = {"passed": 3}  # t1 fixed, another one gone
    verdict, _ = code_proposals.judge(base, candidate)
    assert verdict == "worse" and "3, 4 before" in candidate["why"][0]


@pytest.mark.usefixtures("same_bench")
def test_a_teardown_error_fixed_is_better() -> None:
    base = side(["tests/test_a.py::t1"])
    base["checks"]["pytest"]["counts"] = {"passed": 4, "errors": 1}  # its body passed
    assert code_proposals.judge(base, side()) == ("better", None)


@pytest.mark.usefixtures("same_bench")
def test_a_test_of_a_module_that_stopped_importing_is_not_fixed() -> None:
    candidate = side(["tests/test_m.py"])
    candidate["checks"]["pytest"]["counts"] = {"passed": 2, "errors": 1}
    verdict, _ = code_proposals.judge(side(["tests/test_m.py::t1"]), candidate)
    assert verdict == "worse" and candidate["fixed"] == []


def test_new_files_are_read_from_the_diff_even_with_quoted_paths(store: Store, repo: Path) -> None:
    p = a_proposal(store, repo, {"tests/test_é.py": NEW_TEST, "tests/test_greet.py": None})
    assert code_proposals.added(p) == {"tests/test_é.py"}
    assert code_proposals.changed_tests(p) == ["tests/test_greet.py"]


def test_a_task_that_became_a_proposal_is_not_continued(
    store: Store, clock: FakeClock, tmp_path: Path, repo: Path
) -> None:
    import click

    from desman import actions

    task, _ = _run(store, clock, tmp_path, repo, {"repo/src/desman/greet.py": GREET})
    [p] = improve.settle(store)
    with pytest.raises(click.ClickException, match=f"proposal {p.id}"):
        actions.prepare_continuation(store, task, "also fix X", None)


def test_evaluate_records_nothing_for_a_refused_proposal(
    store: Store, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    commit(repo, {"src/desman/greet.py": "def greet(name: str) -> str:\n    return name\n"})
    monkeypatch.setattr(evaluation, "isolation", lambda box=None: None)
    monkeypatch.setattr(evaluation, "_probe_runtime", lambda box, python, home: None)
    with pytest.raises(evaluation.EvaluationError, match="changed since"):
        evaluation.evaluate(
            store.conn, p, mode="fake", tuning=open_config().load().tuning, repo=repo, box=Sandbox()
        )
    assert proposals.evaluations(store.conn, p.id) == []


def test_the_checks_run_confined_and_name_the_failing_tests(repo: Path) -> None:
    box = Sandbox()
    if not sys.platform.startswith("linux") or box.unavailable() is not None:
        pytest.skip("needs bubblewrap")
    ran = code_proposals.run_check("pytest", repo, sys.executable, box)
    assert ran["passed"] and ran["finished"] and ran["counts"].get("passed") == 1
    (repo / "src/desman/greet.py").write_text(GREET)
    failed = code_proposals.run_check("pytest", repo, sys.executable, box)
    assert not failed["passed"] and failed["finished"]
    assert failed["failed"] == ["tests/test_greet.py::test_greet"]


# ── Applying and reverting ──────────────────────────────────────────────────


def apply(store: Store, p: Proposal, repo: Path) -> proposals.Application:
    plan = applying.plan_apply(store.conn, p, open_config().load().tuning, repo=repo)
    return applying.carry_out(store.conn, plan, open_config())


def revert(store: Store, p: Proposal, repo: Path) -> proposals.Application:
    plan = applying.plan_revert(store.conn, p, open_config().load().tuning, repo=repo)
    return applying.carry_out(store.conn, plan, open_config())


def test_a_code_proposal_is_applied_as_one_commit_and_reverted(store: Store, repo: Path) -> None:
    before = selfcode.head(repo)
    p = a_proposal(
        store,
        repo,
        {"src/desman/greet.py": GREET, "tests/test_hi.py": NEW_TEST, "docs/notes.md": None},
    )
    done = apply(store, p, repo)
    assert done.commit == selfcode.head(repo) and done.base == before
    changed = _git(repo, "show", "--name-status", "--format=", "HEAD").split("\n")
    assert sorted(line for line in changed if line) == [
        "A\ttests/test_hi.py",
        "D\tdocs/notes.md",
        "M\tsrc/desman/greet.py",
    ]
    assert f"{applying.TRAILER}: {p.id}" in _git(repo, "log", "-1", "--format=%B")
    assert (repo / "tests/test_hi.py").read_text() == NEW_TEST
    assert not (repo / "docs/notes.md").exists()
    with pytest.raises(applying.ApplyError, match="already applied"):
        apply(store, p, repo)
    revert(store, p, repo)
    assert not (repo / "tests/test_hi.py").exists() and (repo / "docs/notes.md").exists()
    assert _git(repo, "diff", before, "HEAD") == ""


def test_a_code_proposal_is_not_applied_over_a_changed_file(store: Store, repo: Path) -> None:
    p = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    commit(repo, {"src/desman/greet.py": "def greet(name: str) -> str:\n    return name\n"})
    head = selfcode.head(repo)
    with pytest.raises(applying.ApplyError, match="changed since"):
        apply(store, p, repo)
    assert selfcode.head(repo) == head and proposals.applications(store.conn, p.id) == []


def test_a_new_migration_once_run_is_not_reverted_by_desman(store: Store, repo: Path) -> None:
    grown = MIGRATIONS_V1.replace(
        '    "CREATE TABLE b (y)",\n', '    "CREATE TABLE b (y)",\n    "CREATE TABLE c (z)",\n'
    )
    p = a_proposal(store, repo, {"src/desman/core/db.py": grown})
    apply(store, p, repo)  # the next DESMAN command runs the migration it adds
    with pytest.raises(applying.ApplyError, match="schema grew"):
        revert(store, p, repo)
    other = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    apply(store, other, repo)
    revert(store, other, repo)  # a change to other code is reverted as ever


def test_a_code_proposal_stays_on_this_computer(store: Store, repo: Path) -> None:
    import click

    from desman import global_cli
    from desman.config import Config

    p = a_proposal(store, repo, {"src/desman/greet.py": GREET})
    config = Config()
    config.network.enabled = True
    config.network.registry = "https://registry.example"
    with pytest.raises(click.ClickException, match="code"):
        global_cli.proposal_upload(store.conn, config, p.id)
