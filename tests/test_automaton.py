from __future__ import annotations

from pathlib import Path

from conftest import FakeClock
from desman import automaton
from desman.core.coordinator import Coordinator, Review, Success, Verdict
from desman.core.models import SubtaskSpec, TaskSpec
from desman.core.states import Actor, SubtaskStatus
from desman.core.store import Store
from desman.planner import template_plan


def _waiting(store: Store) -> str:
    store.create_task(
        TaskSpec(goal="g", subtasks=[SubtaskSpec(description="d", acceptance_criteria="c")])
    )
    sub = store.claim("w")
    assert sub is not None
    store.transition(
        sub.id,
        SubtaskStatus.RUNNING,
        SubtaskStatus.NEEDS_HUMAN,
        Actor.EXECUTOR,
        lease=sub.lease_token,
    )
    return sub.id


def _status(store: Store, sub_id: str) -> str:
    return str(
        store.conn.execute("SELECT status FROM subtasks WHERE id=?", (sub_id,)).fetchone()[0]
    )


def test_settle_retries_then_fails(store: Store) -> None:
    sub_id = _waiting(store)
    for _ in range(automaton.RETRIES):
        assert automaton.settle(store) == (1, 0)
        assert _status(store, sub_id) == "ready"
        sub = store.claim("w")
        assert sub is not None
        store.transition(
            sub.id,
            SubtaskStatus.RUNNING,
            SubtaskStatus.NEEDS_HUMAN,
            Actor.EXECUTOR,
            lease=sub.lease_token,
        )
    assert automaton.settle(store) == (0, 1)
    assert _status(store, sub_id) == "failed"
    assert automaton.settle(store) == (0, 0)  # a failed one stays failed, no crash


def test_queue_goal_starts_once_and_only_when_idle(store: Store, tmp_path: Path) -> None:
    file = tmp_path / "q.txt"
    file.write_text("# c\n\nfix the thing\n", encoding="utf-8")
    goals = automaton.queue(file)
    assert goals == ["fix the thing"]
    assert automaton.next_task(store, goals, 0) is not None
    assert automaton.next_task(store, goals, 0) is None  # busy


def test_scout_waits_for_its_cooldown(store: Store, clock: FakeClock) -> None:
    assert automaton.scout_due(store, 24)
    store.create_task(template_plan(automaton.SCOUT_GOAL))
    assert not automaton.scout_due(store, 24)
    clock.advance(25 * 3600)
    assert automaton.scout_due(store, 24)


def test_an_idle_worker_starts_the_queue_and_finishes_it(store: Store, clock: FakeClock) -> None:
    goals = ["one", "two"]
    worker = Coordinator(
        store,
        owner="w",
        sleep=clock.sleep,
        executor=lambda work: Success(content={}),
        reviewer=lambda sub, art: Review(verdict=Verdict.ACCEPT),
    )

    def idle() -> bool:
        retried, _, started = automaton.cycle(store, goals, 0)
        return bool(retried or started)

    worker.work(until_idle=True, on_idle=idle)
    assert worker.executed == 2
    assert automaton.next_task(store, goals, 0) is None


def test_no_new_task_once_the_budget_is_used_but_the_inbox_is_still_settled(
    store: Store,
) -> None:
    sub_id = _waiting(store)
    retried, _, started = automaton.cycle(store, ["a goal"], 0, may_start=False)
    assert (retried, started) == (1, None)
    assert _status(store, sub_id) == "ready"


def test_queue_needs_automaton_and_an_existing_file(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from desman.cli import cli

    goals = tmp_path / "goals.txt"
    goals.write_text("one\n", encoding="utf-8")
    for args in (["--queue", str(goals)], ["--automaton", "--queue", str(tmp_path / "nope")]):
        result = CliRunner().invoke(cli, ["worker", *args])
        assert result.exit_code == 2
        assert "--queue needs --automaton" in result.output


def test_a_retry_note_says_why_it_got_stuck(store: Store) -> None:
    sub_id = _waiting(store)
    automaton.settle(store)
    sub = store.get_subtask(sub_id)
    feedback = store.last_feedback(sub_id)
    assert feedback is not None and "try 2 of" in feedback.text
    assert feedback.source == "automaton"
    actors = store.conn.execute(
        "SELECT actor FROM audit_log WHERE subtask_id = ? AND action = 'automaton_retry'",
        (sub_id,),
    ).fetchall()
    assert [r[0] for r in actors] == ["automaton"]  # never recorded as the person
    assert sub.status is SubtaskStatus.READY


def test_the_token_budget_counts_only_this_runs_calls(store: Store) -> None:
    def call(tokens: int) -> None:
        store.conn.execute(
            "INSERT INTO model_calls (provider, model, prompt_hash, prompt_tokens, "
            "completion_tokens, latency_ms) VALUES ('p', 'm', 'h', ?, 1, 0)",
            (tokens,),
        )

    call(100)
    mark = automaton.last_call(store)
    call(10)
    call(20)
    assert automaton.tokens_since(store, mark) == 32
