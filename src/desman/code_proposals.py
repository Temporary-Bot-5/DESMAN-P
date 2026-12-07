"""Proposals of kind `code`: a self-change task's change to DESMAN's code, evaluated and applied
only by the person (ROADMAP SC.2, ADR 0025 §2a, whose tables are the rules here).

A self-change task that is done becomes a proposal (`adopt`): the diff code built when its
result was handed in (`desman_change`), the commit its copy came from, the files. Nothing of it
is the model's word.

The proposed version is always made the same way (`build`), for an evaluation and for applying:
in a fresh git worktree of HEAD, the diff applied by git, then checked so that what would run is
exactly what the person reads: only the proposal's files changed, each a regular file, the diff
built again by code from HEAD's files and the worktree's equal to the proposal's to the byte,
and SC.1's refusals held against HEAD's own list of protected files and its migrations.

An evaluation (`evaluate`) runs DESMAN's own checks on both versions under bubblewrap without
network (ruff, ruff format, mypy, the whole pytest), then the benchmark (`desman.evaluation`). In
the proposed version the existing test files the proposal changed or removed are put back as
HEAD has them first: what judges the change is not the change's to rewrite.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from desman import bench, evaluation, selfcode
from desman.config import Tuning
from desman.core import proposals
from desman.core.coordinator import SELF_CHANGE_KEY
from desman.core.proposals import Evaluation, Kind, Proposal, Status
from desman.core.sandbox import Limits, Sandbox, SandboxUnavailable
from desman.core.states import TaskStatus
from desman.core.store import Store

Check = Literal["ruff", "format", "mypy", "pytest"]
CHECKS: Final[tuple[Check, ...]] = ("ruff", "format", "mypy", "pytest")
TIMEOUTS: Final[dict[Check, float]] = {
    "ruff": 300.0,
    "format": 300.0,
    "mypy": 1200.0,
    "pytest": 7200.0,
}
"""Seconds each check may take on one version."""
OUTPUT_CHARS: Final = 2_000
"""What is kept of a check's output (its end)."""
FAILED_IDS: Final = 300
"""The most failing test ids kept per version."""
RERUN_MAX: Final = 20
"""Tests failing only on the proposed version are run once more when there are at most this
many (a flaky test is not the proposal's failure; many failures are)."""
SUMMARY_LINE: Final = re.compile(r"^(FAILED|ERROR) (\S+)")
COUNT: Final = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)")


class Refused(evaluation.EvaluationError):
    """The proposed version cannot be made from this proposal on this HEAD (ADR 0025 §2a)."""


# ── Where a proposal comes from ──────────────────────────────────────────────


def adopt(store: Store) -> list[Proposal]:
    """A proposal for every self-change task that is done and has none yet; returns the new
    ones. A task that failed, was cancelled or is still running gets none."""
    conn = store.conn
    rows = conn.execute(
        """SELECT id, goal, self_base FROM tasks
           WHERE self_base IS NOT NULL AND id NOT IN (SELECT task_id FROM proposals)
           ORDER BY created_at"""
    ).fetchall()
    made = []
    for row in rows:
        if store.task_status(row["id"]) is not TaskStatus.DONE:
            continue
        change = _accepted_change(conn, row["id"])
        if change is None:
            continue
        diff, files = change.get("diff"), change.get("files")
        if not isinstance(diff, str) or not diff or not isinstance(files, list):
            continue
        found = proposals.record_code(
            conn,
            row["id"],
            summary=row["goal"],
            details={"base": row["self_base"], "files": [str(f) for f in files], "task": row["id"]},
            diff=diff,
        )
        if found is not None:
            made.append(found)
    return made


def _accepted_change(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """`desman_change` of the task's newest accepted result that holds one: each hand-in is
    compared with the whole copy, so the newest holds everything its task changed."""
    row = conn.execute(
        """SELECT json_extract(a.content_json, '$.' || ?) FROM subtasks s
           JOIN artifacts a ON a.subtask_id = s.id AND a.attempt = s.accepted_attempt
           WHERE s.task_id = ? AND s.status = 'done'
             AND json_type(a.content_json, '$.' || ?) = 'object'
           ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1""",
        (SELF_CHANGE_KEY, task_id, SELF_CHANGE_KEY),
    ).fetchone()
    if row is None:
        return None
    value = json.loads(row[0])
    return value if isinstance(value, dict) else None


def is_code(proposal: Proposal) -> bool:
    return proposal.kind is Kind.CODE


def files_of(proposal: Proposal) -> list[str]:
    return [str(f) for f in proposal.details.get("files", [])]


# ── The proposed version ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Built:
    """The proposed version made in a worktree."""

    files: list[str]
    """What it changes, adds or removes (relative to the checkout), sorted."""
    changed_tests: list[str]
    """Existing files under tests/ it changes or removes: put back for an evaluation."""
    new_tests: list[str]
    """Files under tests/ it adds: kept out of the run of HEAD's tests, run on their own."""
    head_files: dict[str, bytes | None]
    """HEAD's content of each changed file (None: HEAD has none)."""


def build(repo: Path, tree: Path, proposal: Proposal, head: str) -> Built:
    """Make the proposed version in `tree`, a fresh worktree of `head` (ADR 0025 §2a, rules
    1–6). Raises `Refused` when a rule does not hold, `EvaluationError` when git or the disk
    fails; then `tree` is to be thrown away."""
    try:
        return _build(repo, tree, proposal, head)
    except (selfcode.SelfCodeError, OSError) as e:
        raise evaluation.EvaluationError(f"the proposed version could not be made: {e}") from e


def _build(repo: Path, tree: Path, proposal: Proposal, head: str) -> Built:
    if not is_code(proposal) or proposal.status is not Status.PROPOSED or not proposal.diff:
        raise Refused(f"proposal {proposal.id} is not a proposed change to the code")
    base = str(proposal.details.get("base", ""))
    files = sorted(set(files_of(proposal)))
    if not re.fullmatch(r"[0-9a-f]{40}", base) or not files:
        raise Refused("the proposal names no commit or no files")
    try:  # 1: the commit it was made from
        selfcode._git(repo, "cat-file", "-e", f"{base}^{{commit}}")
    except selfcode.SelfCodeError as e:
        raise Refused(f"commit {base[:12]}, which the proposal was made from, is not here") from e
    at_base, at_head = selfcode.snapshot(repo, base), selfcode.snapshot(repo, head)
    differ = [f for f in files if at_base.get(f) != at_head.get(f)]
    if differ:  # 2
        raise Refused(
            f"{', '.join(differ)} changed since commit {base[:12]}, which the proposal was made "
            "from: run the task again"
        )
    with tempfile.TemporaryDirectory(prefix="desman-patch-") as folder:
        patch = Path(folder) / "change.diff"
        patch.write_text(proposal.diff, encoding="utf-8", newline="")
        try:  # 3
            selfcode._git(tree, "apply", "--whitespace=nowarn", str(patch))
        except selfcode.SelfCodeError as e:
            raise Refused(f"the diff no longer applies: {e}") from e
    status = selfcode._git(
        tree, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored", "--no-renames"
    ).decode("utf-8", "replace")
    entries = [entry for entry in status.split("\0") if entry]
    ignored = sorted(entry[3:] for entry in entries if entry.startswith("!!"))
    if ignored:  # 4: git would not commit them
        raise Refused(
            f"{', '.join(ignored)}: ignored by git in this checkout (.gitignore or .git/info/exclude)"
        )
    if {entry[3:] for entry in entries} != set(files):  # 4
        raise Refused("the diff changes other files than it names")
    after: dict[str, bytes] = {}
    for name in files:
        path = tree / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise Refused(f"{name}: not a regular file")
        if path.is_file():
            after[name] = path.read_bytes()
    before = {f: at_head[f] for f in files if f in at_head}
    if selfcode._diff(files, before, after) != proposal.diff:  # 5
        raise Refused("the diff is not the one its files make")
    never = selfcode.protected(at_head)
    refused = [
        reason
        for name in files
        if (reason := selfcode._refusal(name, before.get(name), after.get(name), never))
    ]
    if len(proposal.diff) > selfcode.MAX_DIFF_CHARS:
        refused.append(f"the diff is longer than {selfcode.MAX_DIFF_CHARS} characters")
    if refused:  # 6
        raise Refused("; ".join(refused))
    changed_tests = [f for f in files if f.startswith("tests/") and f in at_head]
    new_tests = [f for f in files if f.startswith("tests/") and f not in at_head]
    return Built(files, changed_tests, new_tests, {f: at_head.get(f) for f in files})


def added(proposal: Proposal) -> set[str]:
    """The files the proposal's diff creates: `--- /dev/null`, then `+++ b/PATH` (quoted by git,
    with octal escapes, when the path is not plain ASCII)."""
    found: set[str] = set()
    lines = (proposal.diff or "").splitlines()
    for before, line in zip(lines, lines[1:], strict=False):
        if before == "--- /dev/null" and line.startswith("+++ "):
            path = _unquoted(line[4:])
            if path.startswith("b/"):
                found.add(path[2:])
    return found


def _unquoted(path: str) -> str:
    """A path as git writes it in a diff: as it is, or in quotes with C escapes."""
    if not (path.startswith('"') and path.endswith('"')):
        return path
    raw = path[1:-1].encode("latin-1", "backslashreplace")
    return raw.decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")


def changed_tests(proposal: Proposal) -> list[str]:
    """The existing test files the proposal changes or removes."""
    new = added(proposal)
    return [f for f in files_of(proposal) if f.startswith("tests/") and f not in new]


def put_tests_back(tree: Path, built: Built) -> None:
    """The existing test files as HEAD has them: the proposal's new tests stay."""
    for name in built.changed_tests:
        data = built.head_files[name]
        assert data is not None
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# ── Evaluating ───────────────────────────────────────────────────────────────


Step = Callable[[evaluation.Side, str], None]
"""Told before each step runs: the version, and the check (or "benchmark")."""


def evaluate(
    conn: sqlite3.Connection,
    proposal: Proposal,
    *,
    mode: bench.Mode,
    tuning: Tuning,
    provider: str | None = None,
    model: str | None = None,
    repo: Path | None = None,
    python: str = sys.executable,
    on_step: Step | None = None,
    box: Sandbox | None = None,
) -> Evaluation:
    """Check both versions and record what was found (ADR 0025 §2a). Raises `EvaluationError`
    (and records nothing) when the proposal cannot be evaluated here at all."""
    if proposal.status is not Status.PROPOSED:
        raise evaluation.EvaluationError(
            f"proposal {proposal.id} proposes nothing ({proposal.status})"
        )
    repo = evaluation.repository() if repo is None else repo
    commit = evaluation._git(repo, "rev-parse", "HEAD").strip()
    problem = evaluation.isolation(box)
    box = evaluation._sandbox() if box is None else box
    if problem is not None:
        raise evaluation.Unconfined(f"the checks cannot run confined here: {problem}")
    folder = Path(tempfile.mkdtemp(prefix="desman-code-eval-"))
    trees: list[Path] = []
    try:
        evaluation._probe_runtime(box, python, folder / "probe")
        current, proposed = folder / "current", folder / "proposed"
        for tree in (current, proposed):
            trees.append(tree)
            evaluation._git(repo, "worktree", "add", "--detach", str(tree), commit)
        built = build(repo, proposed, proposal, commit)
        try:
            put_tests_back(proposed, built)
        except OSError as e:
            raise evaluation.EvaluationError(f"the proposed version could not be made: {e}") from e
        sides: dict[evaluation.Side, dict[str, Any]] = {}
        order: tuple[tuple[evaluation.Side, Path, list[str]], ...] = (
            ("base", current, []),
            ("candidate", proposed, built.new_tests),
        )
        for side, tree, new_tests in order:
            sides[side] = _side(
                side, tree, folder, mode, tuning, provider, model, python, box, on_step, new_tests
            )
        _rerun(sides["base"], sides["candidate"], proposed, folder, built.new_tests, python, box)
        verdict, reason = judge(sides["base"], sides["candidate"])
        sides["candidate"]["changed_tests"] = built.changed_tests
        sides["candidate"]["new_tests"] = built.new_tests
        for found in sides.values():
            _cut(found)
        return proposals.record_evaluation(
            conn,
            proposal.id,
            mode=mode,
            commit=commit,
            verdict=verdict,
            reason=reason,
            base=sides["base"],
            candidate=sides["candidate"],
        )
    finally:
        for tree in trees:
            with contextlib.suppress(evaluation.EvaluationError):
                evaluation._git(repo, "worktree", "remove", "--force", str(tree))
        shutil.rmtree(folder, ignore_errors=True)
        with contextlib.suppress(evaluation.EvaluationError):
            evaluation._git(repo, "worktree", "prune")


def _side(
    side: evaluation.Side,
    tree: Path,
    folder: Path,
    mode: bench.Mode,
    tuning: Tuning,
    provider: str | None,
    model: str | None,
    python: str,
    box: Sandbox,
    on_step: Step | None,
    new_tests: list[str],
) -> dict[str, Any]:
    """One version's checks, then its benchmark. The proposed version's new test files are
    kept out of the run of HEAD's tests (a new conftest.py or module could change how those
    run), then run on their own (`pytest_new`)."""
    found: dict[str, Any] = {"checks": {}}
    for check in CHECKS:
        if on_step is not None:
            on_step(side, check)
        if check == "pytest":
            with _aside(tree, new_tests, folder):
                found["checks"][check] = run_check(check, tree, python, box)
        else:
            found["checks"][check] = run_check(check, tree, python, box)
    modules = [f for f in new_tests if _test_module(f)]
    if modules:
        found["checks"]["pytest_new"] = run_check(
            "pytest", tree, python, box, paths=modules, empty_ok=True
        )
    if on_step is not None:
        on_step(side, "benchmark")
    try:
        result = evaluation._run(
            tree, folder, mode, tuning, provider=provider, model=model, python=python, box=box
        )
        found["bench"] = result.model_dump(mode="json")
    except evaluation.RunFailed as e:
        found["bench"] = None
        found["bench_error"] = str(e)[:500]
    return found


def _test_module(path: str) -> bool:
    """A file pytest collects by default (`python_files`: test_*.py, *_test.py)."""
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


@contextlib.contextmanager
def _aside(tree: Path, files: list[str], folder: Path) -> Iterator[None]:
    """`files` of `tree` moved out of it for a while (into `folder`), then back."""
    aside = folder / "aside"
    moved: list[str] = []
    try:
        for name in files:
            target = aside / name
            target.parent.mkdir(parents=True, exist_ok=True)
            (tree / name).replace(target)
            moved.append(name)
        yield
    finally:
        for name in moved:
            (aside / name).replace(tree / name)


def _rerun(
    base: dict[str, Any],
    candidate: dict[str, Any],
    tree: Path,
    folder: Path,
    new_tests: list[str],
    python: str,
    box: Sandbox,
) -> None:
    """HEAD's tests that failed only on the proposed version run once more there, alone: those
    that pass then are noted (`passed_alone`) for the person, who may know them as flaky. The
    verdict does not change: a test can also fail only after others ran (state the change
    leaks), which a run alone does not show."""
    ran = candidate["checks"]["pytest"]
    if not ran.get("finished"):
        return
    again = sorted(set(ran["failed"]) - set(base["checks"]["pytest"].get("failed", [])))
    again = [i for i in again if i.startswith("tests/") and not i.startswith("-")]
    if not again or len(again) > RERUN_MAX:
        return
    with _aside(tree, new_tests, folder):
        rerun = run_check("pytest", tree, python, box, paths=again)
    if not rerun.get("finished"):
        return
    still = rerun["failed"]
    alone = [i for i in again if not any(f == i or f.startswith(i + "::") for f in still)]
    if alone:
        ran["passed_alone"] = alone


def _cut(found: dict[str, Any]) -> None:
    """What is kept of a long list of failing tests (compared in full before)."""
    for check in ("pytest", "pytest_new"):
        ran = found["checks"].get(check)
        if ran and len(ran.get("failed", [])) > FAILED_IDS:
            ran["failed_cut"] = len(ran["failed"])
            ran["failed"] = ran["failed"][:FAILED_IDS]
    for key in ("new_failures", "fixed"):
        if len(found.get(key, [])) > FAILED_IDS:
            found[key] = found[key][:FAILED_IDS]


def _command(
    check: Check, python: str, home: Path, paths: list[str] | None = None
) -> list[str] | None:
    if check in ("ruff", "format"):
        ruff = selfcode._program("ruff")
        if ruff is None:
            return None
        if check == "ruff":
            return [str(ruff), "check", "--no-cache", "."]
        return [str(ruff), "format", "--check", "--no-cache", "."]
    if check == "mypy":
        return [python, "-m", "mypy", "--cache-dir", str(home / "mypy")]
    return [
        python,
        "-m",
        "pytest",
        "-q",
        "--tb=no",
        "-rfE",
        "-o",
        "addopts=",
        "-p",
        "no:cacheprovider",
        "--continue-on-collection-errors",
        *(paths or []),
    ]


def _limits(seconds: float) -> Limits:
    """The whole suite of DESMAN: its temporary files, processes and output."""
    return dataclasses.replace(
        Limits(),
        timeout=seconds,
        cpu_seconds=int(seconds) * 2,
        tmp_bytes=2 * 2**30,
        memory_bytes=8 * 2**30,
        file_bytes=256 * 2**20,
        processes=256,
        stdout_chars=2_000_000,
        stderr_chars=20_000,
    )


def run_check(
    check: Check,
    tree: Path,
    python: str,
    box: Sandbox,
    *,
    paths: list[str] | None = None,
    empty_ok: bool = False,
) -> dict[str, Any]:
    """One check on one version: under bubblewrap, no network, the tree read-only, a home of its
    own in memory. {passed, exit_code, output}; `missing` when ruff is not installed; pytest adds
    `failed` (ids) and `counts`; `timed_out` when it did not finish. `paths`: the tests pytest
    runs (default: all)."""
    with tempfile.TemporaryDirectory(prefix="desman-code-check-") as home_dir:
        home = Path(home_dir)
        command = _command(check, python, home, paths)
        if command is None:
            return {"missing": True, "passed": False, "exit_code": None, "output": ""}
        read_only = [*evaluation._runtime(python), tree]
        ruff = selfcode._program("ruff")
        if ruff is not None:
            read_only.append(ruff)
        env = evaluation._python_env(home) | {"PYTHONPATH": str(tree / "src")}
        try:
            done = box.program(
                command,
                read_only=read_only,
                writable=[],
                scratch=[home],
                env=env,
                cwd=tree,
                limits=_limits(TIMEOUTS[check]),
            )
        except (SandboxUnavailable, OSError) as e:
            raise evaluation._unconfined(box, str(e)) from e
    output = (done.stdout + ("\n" + done.stderr if done.stderr else "")).strip()
    found: dict[str, Any] = {
        "passed": done.exit_code == 0 and not done.timed_out,
        "exit_code": done.exit_code,
        "output": output[-OUTPUT_CHARS:],
    }
    if done.timed_out:
        found["timed_out"] = True
    if check == "pytest":
        failed = sorted(
            {m.group(2) for line in done.stdout.splitlines() if (m := SUMMARY_LINE.match(line))}
        )
        found["failed"] = failed  # in full: compared first, then cut (`_cut`)
        found["counts"] = _counts(done.stdout)
        # Finished: it ran the tests and said which failed (exit 1), or all passed (0); with
        # `empty_ok`, new modules that hold no test (exit 5) finished too.
        finished = (0, 1, 5) if empty_ok else (0, 1)
        found["finished"] = not done.timed_out and done.exit_code in finished
        if empty_ok and done.exit_code == 5:
            found["passed"] = True
    return found


def _counts(stdout: str) -> dict[str, int]:
    lines = [line for line in stdout.strip().splitlines() if line.strip()]
    counts: dict[str, int] = {}
    for number, word in COUNT.findall(lines[-1] if lines else ""):
        counts["errors" if word.startswith("error") else word] = int(number)
    return counts


def _ran(found: dict[str, Any]) -> int:
    counts = found.get("counts", {})
    return int(counts.get("passed", 0)) + int(counts.get("failed", 0))


def judge(base: dict[str, Any], candidate: dict[str, Any]) -> tuple[str, str | None]:
    """The verdict and, for a failed evaluation, its reason (ADR 0025 §2a, the second table);
    the comparison is put into `candidate`: `new_failures`, `fixed`, and `why` it is worse."""
    old, new = base["checks"], candidate["checks"]
    unfinished = [
        c
        for c in CHECKS
        if old[c].get("timed_out") or (c == "pytest" and not old[c].get("finished"))
    ]
    if unfinished or base.get("bench") is None:
        what = ", ".join(unfinished) or "benchmark"
        return "failed", f"the current version's {what} did not finish"
    failed_before = set(old["pytest"].get("failed", []))
    failed_now = set(new["pytest"].get("failed", []))
    candidate["new_failures"] = sorted(failed_now - failed_before)
    # A test of a module that no longer imports did not run: it is not fixed.
    candidate["fixed"] = sorted(
        i for i in failed_before - failed_now if not any(i.startswith(f + "::") for f in failed_now)
    )
    worse: list[str] = []
    # HEAD's tests whose body ran (passed or failed): fewer means tests went missing or skipped.
    ran_before, ran_now = _ran(old["pytest"]), _ran(new["pytest"])
    if new["pytest"].get("finished") and ran_now < ran_before:
        worse.append(f"fewer of HEAD's tests ran: {ran_now}, {ran_before} before")
    extra = new.get("pytest_new")
    if extra is not None:
        if not extra.get("finished"):
            worse.append("its new tests did not finish")
        elif extra.get("failed"):
            candidate["new_failures"] = sorted({*candidate["new_failures"], *extra["failed"]})
            worse.append(f"{len(extra['failed'])} of its new test(s) fail")
    for check in ("ruff", "format", "mypy"):
        if old[check].get("missing"):
            continue
        if old[check]["passed"] and not new[check]["passed"]:
            worse.append(f"{check} fails")
    if not new["pytest"].get("finished"):
        worse.append("pytest did not finish")
    elif failed_now - failed_before:
        worse.append(f"{len(failed_now - failed_before)} test(s) fail that passed")
    compared: str | None = None
    if candidate.get("bench") is None:
        worse.append("the benchmark did not finish")
    else:
        compared = bench.compare(
            bench.Result.model_validate(base["bench"]),
            bench.Result.model_validate(candidate["bench"]),
        )
        if compared == "worse":
            worse.append("the benchmark went worse")
    if worse:  # the database keeps a reason for a failed evaluation only: this is the result's
        candidate["why"] = worse
        return "worse", None
    gained = candidate["fixed"] or any(
        not old[c].get("missing") and not old[c]["passed"] and new[c]["passed"]
        for c in ("ruff", "format", "mypy")
    )
    if gained or compared == "better":
        return "better", None
    return "same", None
