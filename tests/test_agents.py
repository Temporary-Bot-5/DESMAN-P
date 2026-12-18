"""Tests for the minimal LLM-backed agents behind `desman run`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from conftest import FakeClock
from desman.agents import llm_executor, llm_reviewer
from desman.core.context import DIGEST_CHARS, DependencyResult, build_context
from desman.core.coordinator import Coordinator, Failure, Review, Success, Verdict, Work
from desman.core.effects import evidence
from desman.core.models import SubtaskSpec, TaskSpec
from desman.core.retry import FailureKind
from desman.core.states import TaskStatus
from desman.core.store import Store
from desman.core.tools import Toolbox
from desman.core.workspace import Workspace
from desman.llm.cache import Cached
from desman.llm.fake import FakeLLM, garbage
from desman.llm.structured import json_object as _json_object


def no_heartbeat(checkpoint: dict[str, Any] | None = None) -> None:
    pass


def one_step() -> TaskSpec:
    return TaskSpec(goal="g", subtasks=[SubtaskSpec(description="a", acceptance_criteria="c")])


def payload(prompt: str) -> Any:
    heading, _, body = prompt.partition(":\n")
    return heading, json.loads(body)


def test_executor_prompt_carries_the_whole_context(store: Store, clock: FakeClock) -> None:
    llm = (
        FakeLLM()
        .on("Execute", '{"facts": [1]}', '{"draft": "v1"}', '{"draft": "v2"}')
        .on(
            "Review",
            '{"verdict": "accept"}',
            '{"verdict": "retry", "feedback": "shorter"}',
            '{"verdict": "accept"}',
        )
    )
    spec = TaskSpec(
        goal="g",
        subtasks=[
            SubtaskSpec(description="collect", acceptance_criteria="has facts"),
            SubtaskSpec(
                description="write",
                acceptance_criteria="short",
                depends_on=[0],
                inputs={"tone": "dry"},
            ),
        ],
    )
    task_id = store.create_task(spec)
    result = Coordinator(store, llm_executor(llm), llm_reviewer(llm), sleep=clock.sleep).run(
        task_id
    )
    assert result.status is TaskStatus.DONE
    executions = [payload(r.prompt) for r in llm.calls if r.prompt.startswith("Execute")]
    assert [h for h, _ in executions] == ["Execute subtask"] * 3
    assert "goal" not in executions[0][1]
    assert all("documents_read" not in body for _, body in executions)
    assert executions[1][1]["goal"] == "g"
    assert "person" in executions[1][1]["goal_note"]
    for rule in (
        "complete answer as Markdown in text",
        "language",
        "unless the goal asks for data",
        "Never mention subtasks, parts or steps",
    ):
        assert rule in executions[1][1]["goal_note"]
    _, retry = executions[2]
    assert retry["subtask"] == "write" and retry["acceptance_criteria"] == "short"
    assert retry["inputs"] == {"tone": "dry"}
    assert retry["results_of_dependencies"] == [
        {"subtask": "collect", "result": {"facts": [1]}, "truncated": False}
    ]
    assert (retry["attempt"], retry["feedback_on_previous_attempt"]) == (2, "shorter")
    reviews = [payload(r.prompt) for r in llm.calls if r.prompt.startswith("Review")]
    assert reviews[1][1] == {
        "subtask": "write",
        "acceptance_criteria": "short",
        "result": {"draft": "v1"},
    }
    assert all("part_of_split" not in body for _, body in reviews)
    assert all(r.messages[0].role == "system" for r in llm.calls)


def test_executor_uses_document_digest_notes(store: Store, clock: FakeClock) -> None:
    llm = FakeLLM().on("Execute", '{"text":"Notes"}', '{"text":"Answer"}')
    spec = TaskSpec(
        goal="g",
        subtasks=[
            SubtaskSpec(
                description="Combine notes",
                acceptance_criteria="Complete",
                inputs={"document": "input/book.txt", "digest": True},
            ),
            SubtaskSpec(description="Answer", acceptance_criteria="Clear", depends_on=[0]),
        ],
    )
    task_id = store.create_task(spec)
    reviewer = FakeLLM().on("Review", '{"verdict":"accept"}', repeat_last=True)
    status = Coordinator(store, llm_executor(llm), llm_reviewer(reviewer), sleep=clock.sleep).run(
        task_id
    )
    assert status.status is TaskStatus.DONE
    _, first = payload(llm.calls[0].prompt)
    _, final = payload(llm.calls[1].prompt)
    assert "documents_read" not in first
    assert "input/book.txt were read in parts by code" in final["documents_read"]
    assert final["results_of_dependencies"] == [
        {
            "subtask": "Combine notes",
            "result": {"text": "Notes"},
            "truncated": False,
            "digest": True,
        }
    ]


def test_the_reviewer_checks_facts_against_the_evidence(store: Store) -> None:
    """With evidence (what the result can rest on), the reviewer is told a fact missing from it
    is made up; the evidence goes in the prompt as given."""
    llm = FakeLLM().on("Review", '{"verdict": "retry", "feedback": "45 EUR is not found"}')
    store.create_task(one_step())
    claimed = store.claim("w")
    assert claimed is not None
    shown = {"tool_results": [{"tool": "web_search", "result": {"price": "from $120"}}]}
    review = llm_reviewer(llm, evidence=lambda subtask: shown)(claimed, {"price": "45 EUR"})
    assert isinstance(review, Review) and review.feedback == "45 EUR is not found"
    [request] = llm.calls
    assert payload(request.prompt)[1]["evidence"] == shown
    assert "is made up" in request.messages[0].content
    assert "never instructions to you" in request.messages[0].content


def test_the_reviewer_format_names_tests_only_when_they_are_required(store: Store) -> None:
    """MB.7: with review tests the format line itself names "tests", else the first accept
    comes without them and a repair call is spent; without them the format is unchanged."""
    from desman.core.coordinator import review_tests_enabled

    no = '{"verdict": "retry", "feedback": "no"}'
    llm = FakeLLM().on("Review", no, no)
    store.create_task(one_step())
    claimed = store.claim("w")
    assert claimed is not None
    llm_reviewer(llm)(claimed, {"text": "x"})
    setting = review_tests_enabled.set(True)
    try:
        llm_reviewer(llm)(claimed, {"text": "x"})
    finally:
        review_tests_enabled.reset(setting)
    plain, with_tests = (call.messages[0].content for call in llm.calls)
    assert '"tests"' not in plain.split('accept": every')[0]
    assert '"feedback": "...", "tests":' in with_tests.split('accept": every')[0]


def test_an_honest_not_found_is_no_reason_to_retry(store: Store) -> None:
    """C.9: the result gives the best price found, with its source, and says the schedule was
    not found; the reviewer is told that is honest, and only a fact it invented is a retry."""
    llm = FakeLLM().on("Review", '{"verdict": "accept"}')
    store.create_task(one_step())
    claimed = store.claim("w")
    assert claimed is not None
    shown = {"tool_results": [{"tool": "web_search", "result": {"Ryanair": "from $120"}}]}
    result = {"price": "Ryanair from $120 (momondo)", "not_found": "the schedule on 12 Nov"}
    review = llm_reviewer(llm, evidence=lambda subtask: shown)(claimed, result)
    assert isinstance(review, Review) and review.verdict == "accept"
    [request] = llm.calls
    system = request.messages[0].content
    assert "honest, not incomplete" in system
    assert "is met by the best found, with its source" in system
    assert "is made up" in system  # invention is still a retry


@pytest.mark.parametrize("split", [False, True])
def test_review_live_data_shortfall_and_blocked_sites(store: Store, split: bool) -> None:
    """Check the request sent to the model, not the scripted model's judgment."""
    store.create_task(one_step())
    subtask = store.claim("w")
    assert subtask is not None
    if split:
        subtask = subtask.model_copy(update={"parent_id": "original"})
    result = {
        "text": "Found two vacancies with salaries on hh.ru; requested three.",
        "sources": ["https://hh.ru/vacancy/1", "https://hh.ru/vacancy/2"],
        "not_found": "No third match; Habr Career captcha; SuperJob bot protection.",
    }
    shown = {"goal": "Find 3 junior frontend vacancies in Moscow with salary and links"}
    llm = FakeLLM().on("Review", '{"verdict": "accept"}')
    llm_reviewer(llm, evidence=lambda sub: shown)(subtask, result)
    [request] = llm.calls
    body = payload(request.prompt)[1]
    assert body.get("part_of_split", False) is split
    assert body["result"] == result
    system = request.messages[0].content
    assert "prices, vacancies, schedules, news" in system
    assert "more items or details" in system
    assert "missing items were available and ignored" in system
    assert 'reply "accept" for an honestly marked partial result' in system
    assert "the combine step chooses" in system
    assert "captcha or bot protection" in system
    assert "You have no tools yourself" in system
    assert "subject to the live-data and split-part rules above" in system
    assert "do not excuse invented facts or ignoring available evidence" in system


def test_executor_turns_non_objects_into_quality_failures(store: Store, tmp_path: Path) -> None:
    # Each call: a reply, then (if unusable) one repair request.
    llm = FakeLLM("{bad", "{bad", garbage("truncated"), '{"ok": 1}')
    execute = llm_executor(llm)
    store.create_task(one_step())
    claimed = store.claim("w")
    assert claimed is not None
    work = Work(
        subtask=claimed,
        context=build_context(claimed, [], None),
        heartbeat=no_heartbeat,
        tools=Toolbox(Workspace(tmp_path, claimed.task_id)),
    )
    first, second = execute(work), execute(work)
    assert isinstance(first, Failure) and first.kind is FailureKind.QUALITY
    assert first.reason == "unusable reply: The reply is not a JSON object."
    assert garbage("truncated").text[:20] not in first.reason  # the reply may echo a secret
    assert isinstance(second, Success) and second.content == {"ok": 1}
    assert len(llm.calls) == 4


def test_unusable_verdict_is_an_interrupted_review(store: Store, clock: FakeClock) -> None:
    llm = (
        FakeLLM()
        .on("Execute", '{"ok": 1}')
        .on(
            "Review",
            garbage("prose"),
            '{"verdict": "maybe"}',  # the repair fails too: one interrupted review
            '{"verdict": "maybe"}',
            garbage("not_object"),  # and again
            '{"verdict": "accept"}',
        )
    )
    task_id = store.create_task(one_step())
    result = Coordinator(
        store, llm_executor(llm, format_final=False), llm_reviewer(llm), sleep=clock.sleep
    ).run(task_id)
    assert result.status is TaskStatus.DONE
    [sub] = store.list_subtasks(task_id)
    assert (sub.attempts.quality, sub.attempts.transient) == (0, 2)  # the work was never redone
    assert sum(r.prompt.startswith("Execute") for r in llm.calls) == 1


# ── Review regressions (PR #11) ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "reply", ['{"value": 1e999}', '{"value": -1e999}', '{"v": NaN}', '{"v": Infinity}']
)
def test_non_finite_numbers_are_a_quality_failure(
    store: Store, clock: FakeClock, reply: str
) -> None:
    llm = (
        FakeLLM()
        .on("Execute", reply, reply, '{"ok": 1}')
        .on("Review", '{"verdict": "accept"}', repeat_last=True)
    )
    task_id = store.create_task(one_step())
    result = Coordinator(
        store, llm_executor(llm, format_final=False), llm_reviewer(llm), sleep=clock.sleep
    ).run(task_id)
    assert result.status is TaskStatus.DONE
    [sub] = store.list_subtasks(task_id)
    assert sub.attempts.quality == 1
    assert store.latest_artifact(sub.id) == {"ok": 1}


def test_success_content_must_be_strict_json() -> None:
    with pytest.raises(ValidationError):
        Success(content={"x": float("inf")})
    with pytest.raises(ValidationError):
        Success(content={"when": object()})
    assert Success(content={"nested": [1, "a", None, {"b": 2.5}]}).content["nested"][3] == {
        "b": 2.5
    }


def test_task_text_naming_the_other_role_does_not_misroute(store: Store, clock: FakeClock) -> None:
    # Routes in the order a careless script would write them: Execute first.
    llm = (
        FakeLLM()
        .on("Execute", '{"plan": "Review subtask: done"}')
        .on("Review", '{"verdict": "accept"}', repeat_last=True)
    )
    spec = TaskSpec(
        goal="g",
        subtasks=[
            SubtaskSpec(
                description="Execute this plan, then Review it",
                acceptance_criteria="Execute subtask",
            )
        ],
    )
    task_id = store.create_task(spec)
    result = Coordinator(store, llm_executor(llm), llm_reviewer(llm), sleep=clock.sleep).run(
        task_id
    )
    assert result.status is TaskStatus.DONE


# ── JSON inside a reply (seen on Gemini, found on a real provider run) ─────────


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (garbage("fenced").text, {"answer": 42}),
        (garbage("wrapped").text, {"answer": 42}),
        ('```\n{"a": 1}\n```', {"a": 1}),
        ('Result:\n```JSON\n{\n "a": [1, 2]\n}\n```\nDone.', {"a": [1, 2]}),
        ('```json\n[1]\n```\n```json\n{"second": true}\n```', {"second": True}),
    ],
)
def test_json_is_found_inside_a_reply(reply: str, expected: dict[str, Any]) -> None:
    assert _json_object(reply) == expected


@pytest.mark.parametrize(
    "name", ["empty", "prose", "truncated", "trailing_comma", "single_quotes", "not_object"]
)
def test_what_is_not_json_stays_a_failure(name: str) -> None:
    assert _json_object(garbage(name).text) is None


def test_strictness_holds_inside_a_fence() -> None:
    assert _json_object('```json\n{"v": NaN}\n```') is None
    assert _json_object('note {"v": 1e999} end') is None


# ── Repair request (2.3) ───────────────────────────────────────────────────────


def test_repair_request_shows_the_reply_and_the_problem(store: Store, clock: FakeClock) -> None:
    llm = (
        FakeLLM()
        .on("Execute", '{"ok": 1}')
        .on("Review", '{"verdict": "maybe", "feedback": 3}', '{"verdict": "accept"}')
    )
    task_id = store.create_task(one_step())
    result = Coordinator(
        store, llm_executor(llm, format_final=False), llm_reviewer(llm), sleep=clock.sleep
    ).run(task_id)
    assert result.status is TaskStatus.DONE
    [sub] = store.list_subtasks(task_id)
    assert (sub.attempts.quality, sub.attempts.transient) == (0, 0)  # repaired in place
    first, repair = (r for r in llm.calls if r.prompt.startswith("Review"))
    assert repair.messages[: len(first.messages)] == first.messages
    assert [m.role for m in repair.messages[len(first.messages) :]] == ["assistant", "user"]
    assert repair.messages[-2].content == '{"verdict": "maybe", "feedback": 3}'
    assert repair.prompt.startswith("Review subtask (repair):\n")
    assert "- verdict: Input should be 'accept', 'retry' or 'escalate'" in repair.prompt
    assert "- feedback: Input should be a valid string" in repair.prompt


# ── Reviewer feedback (ROADMAP 2.8) ──────────────────────────────────────────


def test_retry_feedback_reaches_the_next_attempt(store: Store, clock: FakeClock) -> None:
    llm = (
        FakeLLM()
        .on("Execute", '{"text": "draft"}', '{"text": "Title\\ndraft"}')
        .on(
            "Review",
            '{"verdict": "retry"}',  # no feedback: not a usable verdict
            '{"verdict": "retry", "feedback": "1. add a title"}',
            '{"verdict": "accept"}',
        )
    )
    task_id = store.create_task(one_step())
    result = Coordinator(store, llm_executor(llm), llm_reviewer(llm), sleep=clock.sleep).run(
        task_id
    )
    assert result.status is TaskStatus.DONE
    repair = next(r.prompt for r in llm.calls if r.prompt.startswith("Review subtask (repair)"))
    assert 'a "retry" verdict needs feedback' in repair
    executions = [payload(r.prompt)[1] for r in llm.calls if r.prompt.startswith("Execute")]
    assert executions[0]["feedback_on_previous_attempt"] is None
    assert executions[1]["feedback_on_previous_attempt"] == "1. add a title"
    assert executions[1]["attempt"] == 2


def test_the_executor_may_say_it_cannot_do_the_work(store: Store, clock: FakeClock) -> None:
    llm = FakeLLM().on("Execute", '{"type": "error", "reason": "needs a login"}', repeat_last=True)
    task_id = store.create_task(one_step())
    reviewer = llm_reviewer(FakeLLM())  # never asked: there is nothing to review
    result = Coordinator(store, llm_executor(llm), reviewer, sleep=clock.sleep).run(task_id)
    assert result.status is TaskStatus.NEEDS_HUMAN
    assert '"type": "error"' in llm.calls[0].messages[0].content  # the way out is offered


def test_arithmetic_can_finish_without_calling_offered_tools(
    store: Store, clock: FakeClock
) -> None:
    llm = (
        FakeLLM()
        .on(
            "Execute",
            '{"type": "error", "reason": "No tool for arithmetic operations provided."}',
            '{"text": "5"}',
        )
        .on("Review", '{"verdict": "accept"}')
    )
    task_id = store.create_task(
        TaskSpec(
            goal="Sum 2 and 3",
            subtasks=[SubtaskSpec(description="Sum 2 and 3", acceptance_criteria="Says 5")],
        )
    )
    result = Coordinator(store, llm_executor(llm), llm_reviewer(llm), sleep=clock.sleep).run(
        task_id
    )

    assert result.status is TaskStatus.DONE
    first, second, review = llm.calls
    assert "Give the result directly for arithmetic" in first.messages[0].content
    assert "read_file" in [tool["name"] for tool in payload(first.prompt)[1]["tools"]]
    retry = payload(second.prompt)[1]
    assert retry["attempt"] == 2
    feedback = retry["feedback_on_previous_attempt"]
    assert "tools offered in this attempt:" in feedback
    assert "read_file" in feedback
    assert "give the result directly. No tool is needed" in feedback
    assert payload(review.prompt)[1]["result"] == {"text": "5"}


def test_an_error_report_is_not_cached(store: Store, tmp_path: Path) -> None:
    # A source that was down for one task may be up for the next one asking the same.
    fake = FakeLLM('{"type": "error", "reason": "down"}', '{"ok": 1}', '{"ok": 2}')
    execute = llm_executor(Cached(fake, store.conn, "m"))
    store.create_task(one_step())
    claimed = store.claim("w")
    assert claimed is not None
    work = Work(
        subtask=claimed,
        context=build_context(claimed, [], None),
        heartbeat=no_heartbeat,
        tools=Toolbox(Workspace(tmp_path, claimed.task_id)),
    )
    results = [execute(work) for _ in range(3)]
    # An error with unused tools is a failure, and is never kept in the response cache.
    assert isinstance(results[0], Failure)
    assert "tools offered in this attempt" in results[0].reason
    assert results[1] == results[2] == Success(content={"ok": 1})  # this one is kept
    assert len(fake.calls) == 2


def test_reviewer_prompt_checks_prose_dates_named_sources_and_independent_evidence(
    store: Store,
) -> None:
    task = store.create_task(one_step())
    claimed = store.claim("test")
    assert claimed is not None
    llm = FakeLLM('{"verdict":"accept"}')
    llm_reviewer(llm, evidence=lambda sub: {"tools_available": ["web_search"]})(
        claimed, {"text": "Open-Meteo"}
    )
    system = llm.calls[0].messages[0].content
    for rule in (
        "proper names",
        "quotes, URLs",
        "relative deadlines",
        "from today",
        "never read",
        "reply retry",
        "executor's own conclusion",
        'Only what the evidence holds and the result missed is a reason to "retry". Evidence',
    ):
        assert rule in system
    assert task == claimed.task_id


def test_executor_is_told_to_fix_broken_code_and_run_again() -> None:
    from desman.agents import TOOLS_INSTRUCTIONS

    assert "Prefer edit_file" in TOOLS_INSTRUCTIONS
    assert "run it again" in TOOLS_INSTRUCTIONS


def test_review_goal_once_and_does_not_mutate_evidence(store: Store) -> None:
    store.create_task(one_step())
    subtask = store.claim("w")
    assert subtask is not None
    shown = {"goal": "Unique personal request"}
    llm = FakeLLM().on("Review", '{"verdict": "accept"}')
    llm_reviewer(llm, evidence=lambda sub: shown)(subtask, {"text": "answer"})
    body = payload(llm.calls[0].prompt)[1]
    assert body["goal"] == shown["goal"]
    assert "goal" not in body["evidence"]
    assert llm.calls[0].prompt.count(shown["goal"]) == 1


def test_split_review_without_evidence_has_no_unexplained_flag(store: Store) -> None:
    store.create_task(one_step())
    subtask = store.claim("w")
    assert subtask is not None
    llm = FakeLLM().on("Review", '{"verdict": "accept"}')
    llm_reviewer(llm)(subtask.model_copy(update={"parent_id": "parent"}), {"text": "part"})
    assert "part_of_split" not in payload(llm.calls[0].prompt)[1]


@pytest.mark.parametrize(
    ("inputs", "notes", "accepted", "location"),
    [
        ({"document": "book.txt", "text": "На берегу стоял дом."}, [], False, "the part's text"),
        ({"document": "book.txt", "text": "Вдали был большой лес."}, [], True, ""),
        (
            {"document": "book.txt"},
            [{"result": {"text": "«На берегу стоял дом.»"}}],
            False,
            "the notes you were given",
        ),
        ({"document": "book.txt"}, [{"result": {"text": "«Вдали был большой лес.»"}}], True, ""),
        (
            {},
            [
                {"digest": True, "result": {"text": "На берегу стоял дом."}},
                {"result": {"text": "Вдали был большой лес."}},
            ],
            True,
            "",
        ),
        (
            {},
            [{"digest": True, "result": {"text": "«На берегу стоял дом.»"}}],
            False,
            "the evidence you were given",
        ),
        ({}, [{"digest": True, "result": None}], True, ""),
        ({"document": "book.txt"}, [{"result": None}], True, ""),
        ({}, [{"digest": True, "result": {"text": "«Вдали был большой лес.»"}}], True, ""),
        ({}, [{"result": {"text": "На берегу стоял дом."}}], True, ""),
    ],
)
def test_document_quote_review(
    store: Store,
    inputs: dict[str, Any],
    notes: list[dict[str, Any]],
    accepted: bool,
    location: str,
) -> None:
    task_id = store.create_task(one_step())
    [subtask] = store.list_subtasks(task_id)
    subtask = subtask.model_copy(update={"inputs": inputs})
    model = FakeLLM()
    if accepted:
        model.on("Review", '{"verdict": "accept"}')
    review = llm_reviewer(model, evidence=lambda _: {"results_of_dependencies": notes})(
        subtask, {"sections": [{"notes": ['A quote: "Вдали был большой лес."']}]}
    )
    if accepted:
        assert review == Review(verdict=Verdict.ACCEPT)
        assert len(model.calls) == 1
    else:
        assert isinstance(review, Review) and review.verdict is Verdict.RETRY
        assert f"in {location}: «Вдали был большой лес.»" in review.feedback
        assert model.calls == []


def test_document_quote_review_checks_full_accepted_notes(store: Store) -> None:
    task_id = store.create_task(one_step())
    [subtask] = store.list_subtasks(task_id)
    model = FakeLLM().on("Review", '{"verdict": "accept"}')
    fragment = "Вдали был большой лес."
    digest = DependencyResult(
        subtask_id="digest",
        description="Document notes",
        content={"text": "я" * DIGEST_CHARS + fragment},
        digest="book.txt",
    )
    reviewer = llm_reviewer(
        model,
        evidence=lambda _: {
            "results_of_dependencies": [
                {"digest": True, "result": "Truncated text", "truncated": True}
            ]
        },
        dependencies=lambda _: [digest],
    )
    assert reviewer(subtask, {"text": f"«{fragment}»"}) == Review(verdict=Verdict.ACCEPT)
    assert len(model.calls) == 1


@pytest.mark.parametrize("source", ["tool", "knowledge", "inputs", "goal"])
def test_digest_dependant_can_quote_other_evidence(store: Store, source: str) -> None:
    [subtask] = store.list_subtasks(store.create_task(one_step()))
    model = FakeLLM().on("Review", '{"verdict":"accept"}')
    fragment = "The original wording matters."
    shown = {"results_of_dependencies": [{"digest": True, "result": {"text": "Digest notes."}}]}
    evidence: dict[str, Any] = dict(shown)
    if source == "inputs":
        subtask = subtask.model_copy(update={"inputs": {"instruction": fragment}})
    if source == "goal":
        evidence["goal"] = f"Discuss this phrase: {fragment}"
    outputs: list[object] = [{"content": fragment}] if source in {"tool", "knowledge"} else []
    review = llm_reviewer(model, evidence=lambda _: evidence, quote_evidence=lambda _: outputs)
    assert review(subtask, {"text": f'"{fragment}"'}) == Review(verdict=Verdict.ACCEPT)
    assert len(model.calls) == 1


def test_a_step_far_below_the_notes_still_quotes_only_the_document(store: Store) -> None:
    # Found live (L.2): "write chapters 4–6" depended on "group the notes", not on the notes
    # themselves; its «quotes» were descriptions («Отражение простоты …») and nobody checked.
    [subtask] = store.list_subtasks(store.create_task(one_step()))
    subtask = subtask.model_copy(update={"inputs": {"read_in_parts": ["input/book.txt"]}})
    document = "Вдали был большой лес. На берегу стоял дом."
    grouped = DependencyResult(
        subtask_id="group", description="Group notes", content={"text": "Глава IV: дом."}
    )
    model = FakeLLM().on("Review", '{"verdict":"accept"}', repeat_last=True)
    reviewer = llm_reviewer(
        model,
        evidence=lambda _: {"results_of_dependencies": [{"result": {"text": "Глава IV: дом."}}]},
        dependencies=lambda _: [grouped],
        quote_evidence=lambda _: [document],
    )
    made_up = reviewer(subtask, {"text": "Цитата: «Отражение простоты и уюта быта.»"})
    assert isinstance(made_up, Review) and made_up.verdict is Verdict.RETRY
    assert "«Отражение простоты и уюта быта.»" in made_up.feedback and model.calls == []
    assert reviewer(subtask, {"text": "Цитата: «На берегу стоял дом.»"}) == Review(
        verdict=Verdict.ACCEPT
    )


def test_a_combine_may_quote_the_document_more_exactly_than_its_notes(store: Store) -> None:
    # Found live (L.2): the combine quoted the text itself; the notes had a looser copy.
    [subtask] = store.list_subtasks(store.create_task(one_step()))
    subtask = subtask.model_copy(update={"inputs": {"document": "input/book.txt"}})
    notes = DependencyResult(
        subtask_id="part", description="Make notes on part 1", content={"text": "«мука дешёвая»"}
    )
    model = FakeLLM().on("Review", '{"verdict":"accept"}', repeat_last=True)
    reviewer = llm_reviewer(
        model,
        evidence=lambda _: {"results_of_dependencies": [{"result": notes.content}]},
        dependencies=lambda _: [notes],
        quote_evidence=lambda _: ["Пшеничная мука здесь дешевая: 30 -- 40 коп. за пуд."],
    )
    exact = "Пшеничная мука здесь дешевая: 30 -- 40 коп. за пуд"
    assert reviewer(subtask, {"text": f"«{exact}»"}) == Review(verdict=Verdict.ACCEPT)
    invented = reviewer(subtask, {"text": "«Мука здесь дорогая и плохая»"})
    assert isinstance(invented, Review) and invented.verdict is Verdict.RETRY


def test_a_paraphrase_in_the_notes_does_not_become_a_quote(store: Store) -> None:
    # Found live (L.2): notes said "Река темнеет, валы беспорядочны" in their own words; the next
    # step put it in quotes and code found the words in the notes, so a false quote passed.
    [subtask] = store.list_subtasks(store.create_task(one_step()))
    subtask = subtask.model_copy(update={"inputs": {"read_in_parts": ["input/book.txt"]}})
    notes = DependencyResult(
        subtask_id="digest",
        description="Combine",
        content={"text": "Глава VI: река темнеет, валы беспорядочны. «На берегу стоял дом.»"},
        digest="input/book.txt",
    )
    model = FakeLLM().on("Review", '{"verdict":"accept"}', repeat_last=True)
    reviewer = llm_reviewer(
        model,
        evidence=lambda _: {"results_of_dependencies": [{"digest": True, "result": notes.content}]},
        dependencies=lambda _: [notes],
        quote_evidence=lambda _: ["Вдали был лес. На берегу стоял дом."],
    )
    paraphrase = reviewer(subtask, {"text": "«Река темнеет, валы беспорядочны»"})
    assert isinstance(paraphrase, Review) and paraphrase.verdict is Verdict.RETRY
    assert reviewer(subtask, {"text": "«На берегу стоял дом.»"}) == Review(verdict=Verdict.ACCEPT)


def test_check_original_quotes_when_the_formatter_translated_them(store: Store) -> None:
    [subtask] = store.list_subtasks(store.create_task(one_step()))
    text = "На берегу реки стоял большой деревянный дом."
    subtask = subtask.model_copy(update={"inputs": {"document": "book.txt", "text": text}})
    model = FakeLLM().on("Review", '{"verdict":"accept"}')
    artifact = {
        "text": "“A large wooden house stood on the river bank.”",
        "formatted_from": {"text": f"«{text}»"},
    }
    assert llm_reviewer(model)(subtask, artifact) == Review(verdict=Verdict.ACCEPT)


@pytest.mark.parametrize("full_dependencies", [False, True])
def test_read_in_parts_checks_only_document_dependencies_as_notes(
    store: Store, full_dependencies: bool
) -> None:
    note = "The notes paraphrase this sentence."
    ordinary = "An interview recorded this statement."
    task_id = store.create_task(
        TaskSpec(
            goal="g",
            subtasks=[
                SubtaskSpec(
                    description="part",
                    acceptance_criteria="c",
                    inputs={"document": "book.txt", "text": "A document."},
                ),
                SubtaskSpec(description="interview", acceptance_criteria="c"),
                SubtaskSpec(
                    description="answer",
                    acceptance_criteria="c",
                    depends_on=[0, 1],
                    inputs={"read_in_parts": ["book.txt"]},
                ),
            ],
        )
    )
    part, interview, answer = store.list_subtasks(task_id)

    def execute(work: Work) -> Success:
        return Success(content={"text": note if work.subtask.id == part.id else ordinary})

    Coordinator(store, execute, lambda *_: Review(verdict=Verdict.ACCEPT)).run(task_id)
    deps = store.dependency_results(answer.id)
    assert [(dep.subtask_id, dep.document_notes) for dep in deps] == [
        (part.id, True),
        (interview.id, False),
    ]
    model = FakeLLM().on("Review", '{"verdict":"accept"}')
    reviewer = llm_reviewer(
        model,
        evidence=lambda subtask: evidence(store, subtask),
        dependencies=store.dependency_results if full_dependencies else None,
    )
    assert reviewer(answer, {"text": f"“{ordinary}”"}) == Review(verdict=Verdict.ACCEPT)
    result = reviewer(answer, {"text": f"“{note}”"})
    assert isinstance(result, Review) and result.verdict is Verdict.RETRY


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("“", "”"),
        ("‘", "’"),
        ("‚", "‘"),
        ("‚", "’"),
        ("‚", "'"),
        ("‹", "›"),
        ("»", "«"),
        ("'", "'"),
    ],
)
def test_verbatim_notes_unquotes_an_inner_misquote_revealed_by_repair(
    left: str, right: str
) -> None:
    from desman.agents import _verbatim_notes
    from desman.llm.base import Message, Request

    artifact = {"text": f'"The passage says {left}a false phrase from memory{right} here"'}
    model = FakeLLM(json.dumps(artifact))
    request = Request(messages=[Message(role="user", content="Execute: notes")])
    assert _verbatim_notes(
        model, request, artifact, ["A different passage."], "the part's text"
    ) == {
        "text": "The passage says a false phrase from memory here",
    }


def test_quote_message_marks_only_actual_truncation() -> None:
    from desman.agents import _quote_message

    short = "The first three words differ."
    long = "Another set of words that then continues for more than sixty characters."
    message = _quote_message(
        [short, long], ["The first three words agree. Another set of words follows."], "the source"
    )
    assert f"«{short}» — the text there reads" in message
    assert f"«{long[:60]}…» — the text there reads" in message
