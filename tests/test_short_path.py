"""ADR 0029: a simple code task whose executor's own tests passed is accepted by code."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import FakeClock
from desman.core.coordinator import Coordinator, Review, Verdict
from desman.core.effects import short_path_passed
from desman.core.models import Kind, SubtaskSpec, TaskSpec
from desman.core.states import TaskStatus
from desman.core.store import Store

PASSED = {"exit_code": 0, "stdout": "===== 3 passed in 0.02s =====", "stderr": ""}


def journal(store: Store, calls: list[tuple[str, dict[str, Any]]]) -> str:
    """A code subtask whose executor made `calls` (tool, output) and submitted."""
    task_id = store.create_task(
        TaskSpec(
            goal="Write calc",
            subtasks=[SubtaskSpec(description="d", acceptance_criteria="c", kind=Kind.CODE)],
        )
    )
    sub = store.claim("executor", task_id=task_id)
    assert sub is not None and sub.lease_token is not None
    for ordinal, (tool, output) in enumerate(calls):
        store.start_effect(sub.id, sub.lease_token, 0, ordinal, tool, f"k{ordinal}")
        store.finish_effect(sub.id, sub.lease_token, 0, ordinal, {"ok": True, "output": output})
    store.submit(sub.id, sub.lease_token, {"summary": "done"})
    return task_id


def write(path: str) -> tuple[str, dict[str, Any]]:
    return ("write_file", {"path": path})


def run(output: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return ("run_command", output)


def reason(store: Store, calls: list[tuple[str, dict[str, Any]]]) -> str | None:
    task_id = journal(store, calls)
    [sub] = store.list_subtasks(task_id)
    return short_path_passed(store, sub)


def test_one_source_file_and_passing_tests_is_simple(store: Store) -> None:
    got = reason(store, [write("calc.py"), write("test_calc.py"), run(PASSED)])
    assert got is not None and "calc.py" in got


@pytest.mark.parametrize(
    "calls",
    [
        [write("calc.py"), write("test_calc.py")],  # nothing ran
        [write("calc.py"), run(PASSED), write("calc.py")],  # edited after the run
        [write("a.py"), write("b.py"), run(PASSED)],  # two source files
        [write("calc.py"), write("notes.txt"), run(PASSED)],  # something that is not Python
        [write("test_calc.py"), run(PASSED)],  # no source file
        [write("calc.py"), run(PASSED), run({**PASSED, "exit_code": 1})],  # latest run decides
        [write("calc.py"), run({**PASSED, "stdout": "2 passed, 1 failed"})],
        [write("calc.py"), run({**PASSED, "stdout": "no tests ran"})],  # none collected
        [write("calc.py"), run({**PASSED, "stdout": "0 passed"})],
    ],
)
def test_everything_else_goes_to_the_reviewer(
    store: Store, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    assert reason(store, calls) is None


@pytest.mark.parametrize("short_path", [False, True])
def test_the_reviewer_is_asked_only_without_the_short_path(
    store: Store, clock: FakeClock, short_path: bool
) -> None:
    task_id = journal(store, [write("calc.py"), write("test_calc.py"), run(PASSED)])
    asked: list[str] = []

    def reviewer(sub: Any, artifact: Any) -> Review:
        asked.append(sub.id)
        return Review(verdict=Verdict.ACCEPT, feedback="ok")

    coord = Coordinator(
        store,
        lambda work: None,  # type: ignore[arg-type,return-value]
        reviewer,
        review_tests=lambda *a: None,  # type: ignore[arg-type]
        short_path=short_path,
        sleep=clock.sleep,
    )
    assert coord.run(task_id).status is TaskStatus.DONE
    assert (asked == []) is short_path
    if short_path:
        [row] = [r for r in store.audit_log(task_id) if "accepted by code" in r["details_json"]]
        assert row is not None
