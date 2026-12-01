"""The bodies of cluster records (ADR 0006, ROADMAP T.4a)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from desman.net import protocol
from desman.net.protocol import ClusterJob, ClusterPlan, ClusterResult, ClusterTask, Job

CLUSTER = "c" * 32
TASK = "d" * 32
PLAN = "e" * 32


def node(*depends_on: int) -> dict[str, Any]:
    return {"description": "do", "acceptance_criteria": "done", "depends_on": list(depends_on)}


def plan(nodes: list[dict[str, Any]], version: int = 1) -> ClusterPlan:
    return ClusterPlan.model_validate(
        {"cluster": CLUSTER, "task": TASK, "version": version, "nodes": nodes}
    )


def test_a_plan_is_a_graph_in_order() -> None:
    made = plan([node(), node(0), node(0, 1)])
    assert [n.depends_on for n in made.nodes] == [[], [0], [0, 1]]
    for nodes in ([node(0)], [node(), node(2), node()], [node(), node(0, 0)], [node(-1)]):
        with pytest.raises(ValidationError):
            plan(nodes)


def test_a_plan_has_limits() -> None:
    with pytest.raises(ValidationError):
        plan([])
    with pytest.raises(ValidationError):
        plan([node() for _ in range(protocol.MAX_PLAN_NODES + 1)])
    with pytest.raises(ValidationError):
        plan([node()], version=protocol.MAX_PLAN_VERSIONS + 1)


def test_a_cluster_task_keeps_its_inputs_small() -> None:
    ClusterTask(goal="g", acceptance_criteria="c", inputs={"a": "x"})
    with pytest.raises(ValidationError):
        ClusterTask(goal="g", acceptance_criteria="c", inputs={"a": "x" * protocol.MAX_INPUT_BYTES})
    with pytest.raises(ValidationError):
        ClusterTask(goal="g", acceptance_criteria="c", extra=1)  # type: ignore[call-arg]


def test_a_cluster_job_and_result_name_their_cluster() -> None:
    job = ClusterJob(
        cluster=CLUSTER,
        task=TASK,
        plan=PLAN,
        version=1,
        node=0,
        job=Job(description="d", acceptance_criteria="c"),
    )
    assert job.job.kind == "text"
    with pytest.raises(ValidationError):
        ClusterJob.model_validate(job.model_dump() | {"node": protocol.MAX_PLAN_NODES})
    ClusterResult(cluster=CLUSTER, task=TASK, plan=PLAN, version=1, result="f" * 32)
    with pytest.raises(ValidationError):
        ClusterResult(cluster=CLUSTER, task=TASK, plan=PLAN, version=1, result="nothex")


def test_cluster_task_signs_code_only_when_allowed() -> None:
    plain = protocol.ClusterTask(goal="g", acceptance_criteria="a")
    # Left out when false: nodes of the release before ADR 0021 still read the task.
    assert "code" not in plain.model_dump(mode="json")
    assert protocol.ClusterTask.model_validate(plain.model_dump(mode="json")) == plain
    allowed = protocol.ClusterTask(goal="g", acceptance_criteria="a", code=True)
    assert allowed.model_dump(mode="json")["code"] is True
    assert protocol.ClusterTask.model_validate(allowed.model_dump(mode="json")).code


def test_a_later_plan_may_move_a_code_run_but_never_add_or_rewrite_one() -> None:
    def n(text: str, *deps: int, code: bool = False) -> protocol.PlanNode:
        return protocol.PlanNode(
            description=text, acceptance_criteria="ok", depends_on=list(deps), runs_code=code
        )

    before = [n("A"), n("B", 0, code=True)]
    # A split of A moves B to index 2 and re-wires it: the same code run.
    assert protocol.code_runs_kept(before, [n("A1"), n("A2", 0), n("B", 1, code=True)])
    assert protocol.code_runs_kept(before, [n("A1"), n("A2", 0)])  # dropped: allowed
    assert not protocol.code_runs_kept(before, [n("A"), n("B, then more", 0, code=True)])
    assert not protocol.code_runs_kept(before, [n("A", code=True), n("B", 0, code=True)])
    assert not protocol.code_runs_kept(before, [n("B", code=True), n("B", 0, code=True)])
