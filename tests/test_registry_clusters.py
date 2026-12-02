"""Clusters in the registry (ADR 0006; ROADMAP T.4b): appointed by DESMAN, led through records."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import FakeClock
from desman.core import db
from desman.net import protocol, sign
from desman.registry import admin, clusters, store, work
from desman.registry.server import Registry
from test_registry import LOCAL, Node, db_path, registry, registry_cli, registry_dir, root, root_pub
from test_registry_work import hand_in, operator

__all__ = ["db_path", "operator", "registry", "registry_dir", "root", "root_pub"]  # fixtures

HOUR = timedelta(hours=1)
TERM = sign.APPOINTMENT_TERM.total_seconds()


@pytest.fixture
def appointer(
    registry_dir: Path, db_path: Path, root: sign.NodeKey, root_pub: Path, clock: FakeClock
) -> sign.NodeKey:
    made = admin.appointer_create(registry_dir / store.APPOINTER_KEY)
    key = sign.load_node_key(registry_dir / store.APPOINTER_KEY)
    assert made.fingerprint == key.fingerprint and made.created
    with store.connection(db_path) as conn:
        admin.assign(conn, root, key.public, {sign.Scope.APPOINT}, days=30, now=clock())
    return key


def add_task(db_path: Path, operator: sign.NodeKey, clock: FakeClock, **spec: Any) -> str:
    task = protocol.ClusterTask(
        goal=spec.pop("goal", "Write a short poem and review it"),
        acceptance_criteria=spec.pop("acceptance_criteria", "A poem of four lines"),
        **spec,
    )
    with store.connection(db_path) as conn:
        return admin.add_cluster_task(conn, operator, task, days=7, now=clock()).id


def member(
    registry: Registry, clock: FakeClock, *, lead: bool = False, owner: str | None = ""
) -> Node:
    """A node that registered, lends a module and claimed once (saying whether it may lead)."""
    found = Node(registry, clock)
    assert found.register([LOCAL]).status_code == 200
    if owner is not None:
        with store.connection(registry.path) as conn:
            work.set_owner(conn, found.fingerprint, owner or found.fingerprint)
    say(found, lead=lead)
    return found


def say(n: Node, *, lead: bool = False, jobs: bool = True) -> dict[str, Any] | None:
    answer = n.call("POST", protocol.CLAIM, {"jobs": jobs, "lead": lead})
    assert answer.status_code == 200, answer.text
    offer: dict[str, Any] | None = answer.json()["work"]
    return offer


def mine(n: Node) -> dict[str, Any]:
    answer = n.call("GET", protocol.CLUSTERS_MINE)
    assert answer.status_code == 200, answer.text
    state: dict[str, Any] = answer.json()
    return state


def row(db_path: Path, task: str) -> clusters.ClusterTaskRow:
    with store.connection(db_path) as conn:
        found = clusters.cluster_task(conn, task)
    assert found is not None
    return found


def actions(db_path: Path) -> list[str]:
    with store.connection(db_path) as conn:
        return [e.action for e in store.entries(conn)]


def cluster_record(
    lead: Node, kind: sign.RecordKind, body: dict[str, Any], *, issued_at: datetime | None = None
) -> sign.Signed:
    return sign.sign(
        lead.key, kind, body, issued_at=issued_at or lead.clock(), lifetime=timedelta(days=2)
    )


def refusal(answer: httpx.Response) -> str:
    assert answer.status_code != 200, answer.text
    error: str = answer.json()["error"]
    return error


def send(lead: Node, signed: sign.Signed) -> httpx.Response:
    return lead.call("POST", protocol.CLUSTER_RECORDS, {"record": signed.model_dump(mode="json")})


NODES: list[dict[str, Any]] = [
    {"description": "Write a poem of four lines", "acceptance_criteria": "Four lines"},
    {
        "description": "Polish the poem",
        "acceptance_criteria": "Four lines, polished",
        "depends_on": [0],
    },
]


def plan(lead: Node, state: dict[str, Any], *, version: int = 1, nodes: Any = None) -> sign.Signed:
    return cluster_record(
        lead,
        sign.RecordKind.CLUSTER_PLAN,
        {
            "cluster": state["cluster"],
            "task": state["task"]["record"]["id"],
            "version": version,
            "nodes": NODES if nodes is None else nodes,
        },
    )


def job(
    lead: Node, state: dict[str, Any], plan_id: str, node: int, *, version: int = 1, **over: Any
) -> sign.Signed:
    spec = {k: v for k, v in NODES[node].items() if k != "depends_on"} | over
    return cluster_record(
        lead,
        sign.RecordKind.CLUSTER_JOB,
        {
            "cluster": state["cluster"],
            "task": state["task"]["record"]["id"],
            "plan": plan_id,
            "version": version,
            "node": node,
            "job": spec,
        },
    )


def heartbeat(*nodes: Node) -> None:
    for n in nodes:
        assert n.heartbeat().status_code == 200


def formed(
    registry: Registry, db_path: Path, operator: sign.NodeKey, clock: FakeClock, **spec: Any
) -> tuple[str, Node, Node, Node]:
    """A cluster task, and the three nodes it was appointed to (leader first)."""
    task = add_task(db_path, operator, clock, **spec)
    lead = member(registry, clock, lead=True)
    a = member(registry, clock)
    b = member(registry, clock)
    assert row(db_path, task).status == "running"
    return task, lead, a, b


# ── Forming a cluster ────────────────────────────────────────────────────────


def test_a_cluster_is_formed_once_three_nodes_are_free(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    a = member(registry, clock)
    lead = member(registry, clock, lead=True)
    assert row(db_path, task).status == "waiting"
    with store.connection(db_path) as conn:
        why = clusters.why_waiting(
            conn, appointer, registry.root, clock(), registry.online, row(db_path, task)
        )
    # Too few nodes, not too few owners: the count says what is missing.
    assert why == ("free", 2)

    b = member(registry, clock)
    found = row(db_path, task)
    assert found.status == "running"
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, found.cluster)
    assert current is not None
    # The only node that may lead leads, though it is not the oldest.
    assert current.operator == lead.fingerprint
    assert sorted(current.members) == sorted([a.fingerprint, b.fingerprint])
    assert "appointed" in actions(db_path)

    state = mine(lead)
    assert state["role"] == "operator" and state["cluster"] == found.cluster
    assert state["task"]["record"]["id"] == task
    assert state["appointment"]["record"]["kind"] == "appointment"
    assert mine(a)["role"] == "member" and mine(a)["appointment"] is not None
    stranger = member(registry, clock)
    assert mine(stranger) == protocol.ClusterState().model_dump(
        mode="json", exclude={"replan", "dropped_nodes"}
    )

    # A node checks the appointment with what the registry hands out.
    trusted = sign.Trust(sign.load_root(sign.ROOT_PUB), clock=clock)
    for kept in lead.call("GET", protocol.TRUST).json()["records"]:
        trusted.receive(kept)
    appointed = trusted.appointment(found.cluster)
    assert appointed is not None and appointed.fingerprint == lead.fingerprint


def test_the_leader_is_the_free_node_with_most_accepted_results(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    older = member(registry, clock, lead=True)
    better = member(registry, clock, lead=True)
    reviewer = member(registry, clock)
    # `better` did a job that another node accepted.
    with store.connection(db_path) as conn:
        job_id = admin.add_job(
            conn, operator, protocol.Job(description="x", acceptance_criteria="y"), days=1,
            now=clock(),
        ).id  # fmt: skip
    lent = say(better, lead=True)
    assert lent is not None and lent["task"]["record"]["id"] == job_id
    assert hand_in(better, lent).status_code == 200
    check = say(older, lead=True)
    assert check is not None and check["stage"] == "recheck"
    assert hand_in(older, check).json()["status"] == "accepted"

    task = add_task(db_path, operator, clock)
    say(reviewer)
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, row(db_path, task).cluster)
    assert current is not None and current.operator == better.fingerprint


def test_who_is_not_free(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    lead = member(registry, clock, lead=True)
    second = member(registry, clock, lead=True)
    # Lends nothing; takes no jobs; silent too long: none of them counts.
    bare = Node(registry, clock)
    assert bare.register([]).status_code == 200
    say(bare)
    idle = Node(registry, clock)
    assert idle.register([LOCAL]).status_code == 200
    say(idle, jobs=False)
    assert row(db_path, task).status == "waiting"
    late = Node(registry, clock)
    assert late.register([LOCAL]).status_code == 200
    with store.connection(db_path) as conn:
        work.set_owner(conn, late.fingerprint, "late")
    clock.advance(registry.online.total_seconds() + 1)
    heartbeat(lead, second)
    say(late)  # takes jobs now, but has not said it is alive for too long
    assert row(db_path, task).status == "waiting"
    heartbeat(late)
    say(late)
    assert row(db_path, task).status == "running"

    # A node in a running cluster is not free for another.
    other = add_task(db_path, operator, clock, goal="Another")
    member(registry, clock, lead=True)
    member(registry, clock)
    assert row(db_path, other).status == "waiting"
    member(registry, clock)
    assert row(db_path, other).status == "running"


def test_no_appointer_no_cluster(
    registry: Registry, db_path: Path, operator: sign.NodeKey, clock: FakeClock
) -> None:
    task = add_task(db_path, operator, clock)
    member(registry, clock, lead=True)
    member(registry, clock)
    member(registry, clock)
    assert row(db_path, task).status == "waiting"
    with store.connection(db_path) as conn:
        why = clusters.why_waiting(
            conn, None, registry.root, clock(), registry.online, row(db_path, task)
        )
    assert why[0] == "no_appointer"


def test_an_appointer_not_assigned_appoint_appoints_nobody(
    registry: Registry,
    registry_dir: Path,
    db_path: Path,
    operator: sign.NodeKey,
    clock: FakeClock,
) -> None:
    admin.appointer_create(registry_dir / store.APPOINTER_KEY)
    task = add_task(db_path, operator, clock)
    member(registry, clock, lead=True)
    member(registry, clock)
    member(registry, clock)
    assert row(db_path, task).status == "waiting"
    key = registry.appointer
    assert key is not None
    with store.connection(db_path) as conn:
        why = clusters.why_waiting(
            conn, key, registry.root, clock(), registry.online, row(db_path, task)
        )
    assert why[0] == "appointer_not_assigned"


# ── The operator's work ──────────────────────────────────────────────────────


def test_the_operator_plans_lends_and_finishes(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(
        registry, db_path, operator, clock, inputs={"source": "Poem brief", "node-0": "Shadowed"}
    )
    state = mine(lead)
    first = plan(lead, state)
    answer = send(lead, first)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "running"
    plan_id = first.record.id

    # A node whose dependency is not accepted yet waits; a job that is not the plan's node too.
    assert refusal(send(lead, job(lead, state, plan_id, 1))) == "not_allowed"
    assert refusal(send(lead, job(lead, state, plan_id, 0, description="Other"))) == "malformed"
    lent0 = job(lead, state, plan_id, 0, inputs={"source": "Poem brief", "node-0": "Shadowed"})
    assert send(lead, lent0).status_code == 200
    assert (
        refusal(
            send(
                lead,
                job(lead, state, plan_id, 0, inputs={"source": "Poem brief", "node-0": "Shadowed"}),
            )
        )
        == "conflict"
    )

    # The operator never executes its own cluster's job; a member does.
    assert say(lead, lead=True) is None
    work_ = say(a)
    assert work_ is not None and work_["task"]["record"]["id"] == lent0.record.id
    assert work_["task"]["record"]["kind"] == "cluster_job"
    result = hand_in(a, work_, output="Roses...", files=[{"path": "poem.txt", "text": "Draft"}])
    assert result.json()["status"] == "recheck"

    # The recheck goes to neither the executor nor the operator.
    assert say(a) is None
    assert say(lead, lead=True) is None
    check = say(b)
    assert check is not None and check["stage"] == "recheck"
    assert hand_in(b, check).json()["status"] == "accepted"

    state = mine(lead)
    assert [j["status"] for j in state["jobs"]] == ["accepted"]
    assert state["jobs"][0]["result"]["record"]["body"]["output"] == "Roses..."
    assert len(state["jobs"][0]["verdicts"]) == 1

    forged = job(lead, state, plan_id, 1, inputs={"node-0": "Unreviewed words"})
    assert refusal(send(lead, forged)) == "malformed"
    accepted = protocol.Result.model_validate(state["jobs"][0]["result"]["record"]["body"])
    lent1 = job(
        lead,
        state,
        plan_id,
        1,
        inputs=protocol.cluster_inputs(
            {"source": "Poem brief", "node-0": "Shadowed"}, [0], {0: accepted}
        ),
    )
    assert send(lead, lent1).status_code == 200
    # Not a member, not the operator: a stranger never executes a cluster job ...
    stranger = member(registry, clock)
    assert say(stranger) is None
    work_ = say(b)
    assert work_ is not None and work_["task"]["record"]["id"] == lent1.record.id
    hand_in(b, work_, output="Roses, polished")
    # ... but may recheck one: any node other than its executor and the operator.
    check = say(stranger)
    assert check is not None and check["stage"] == "recheck"
    hand_in(stranger, check)

    state = mine(lead)
    by_node = {j["job"]["record"]["body"]["node"]: j for j in state["jobs"]}
    wrong = cluster_record(
        lead,
        sign.RecordKind.CLUSTER_RESULT,
        {"cluster": state["cluster"], "task": task, "plan": plan_id, "version": 1,
         "result": by_node[0]["result"]["record"]["id"]},
    )  # fmt: skip
    assert refusal(send(lead, wrong)) == "not_allowed"  # not the last node's result
    final = cluster_record(
        lead,
        sign.RecordKind.CLUSTER_RESULT,
        {"cluster": state["cluster"], "task": task, "plan": plan_id, "version": 1,
         "result": by_node[1]["result"]["record"]["id"], "summary": "Done"},
    )  # fmt: skip
    assert send(lead, final).json()["status"] == "operator"
    found = row(db_path, task)
    assert (found.status, found.reason) == ("operator", "result")
    # The cluster dissolves: its operator has none now.
    assert mine(lead)["role"] == "none"

    with store.connection(db_path) as conn:
        settled = clusters.settle(conn, task, "accept", clock())
    assert settled.status == "accepted"
    log = actions(db_path)
    for action in ("cluster_task_added", "appointed", "cluster_record", "cluster_to_operator",
                   "cluster_settled"):  # fmt: skip
        assert action in log


def test_records_come_only_from_the_operator_in_force(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, _ = formed(registry, db_path, operator, clock)
    state = mine(lead)
    # A member signs no plan; the operator signs no other cluster's.
    assert refusal(send(a, plan(a, state))) == "not_allowed"
    other = dict(state, cluster="e" * 32)
    assert refusal(send(lead, plan(lead, other))) == "not_allowed"
    # Dated back before its appointment.
    backdated = cluster_record(
        lead,
        sign.RecordKind.CLUSTER_PLAN,
        {"cluster": state["cluster"], "task": task, "version": 1, "nodes": NODES},
        issued_at=clock() - HOUR,
    )
    assert refusal(send(lead, backdated)) == "not_allowed"
    # Signed by someone else, handed in by the operator.
    forged = plan(a, state)
    assert refusal(send(lead, forged)) == "unknown_signer"

    first = plan(lead, state)
    assert send(lead, first).status_code == 200
    assert refusal(send(lead, first)) == "replay"
    # A second version needs a job that gave up (or the person's "again").
    assert refusal(send(lead, plan(lead, state, version=2))) == "not_allowed"
    assert refusal(send(lead, plan(lead, state, version=3))) == "malformed"


def test_a_job_that_gives_up_comes_back_to_the_operator_who_splits_it(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    for n in (a, b):
        given = say(n)
        assert given is not None
        hand_in(n, given, outcome="failed", output="")
    with store.connection(db_path) as conn:
        assert work.job(conn, lent.record.id).status == "operator"  # type: ignore[union-attr]
        # Not in the global operator's inbox: the cluster's operator has it.
        assert work.jobs(conn, "operator", cluster=None) == []
    state = mine(lead)
    assert [(j["status"], j["reason"]) for j in state["jobs"]] == [("operator", "failed")]
    assert row(db_path, task).status == "running"

    split: list[dict[str, Any]] = [
        {"description": "Write two lines", "acceptance_criteria": "Two lines"},
        {"description": "Write two more", "acceptance_criteria": "Two lines", "depends_on": [0]},
        NODES[1] | {"depends_on": [1]},
    ]
    second = plan(lead, state, version=2, nodes=split)
    assert send(lead, second).status_code == 200, send(lead, second).text
    with store.connection(db_path) as conn:
        dropped = work.job(conn, lent.record.id)
    assert dropped is not None and (dropped.status, dropped.reason) == ("dropped", "superseded")
    # The old plan's jobs are refused now; the new one's are lent.
    assert refusal(send(lead, job(lead, state, first.record.id, 0))) == "not_allowed"
    piece = cluster_record(
        lead,
        sign.RecordKind.CLUSTER_JOB,
        {"cluster": state["cluster"], "task": task, "plan": second.record.id, "version": 2,
         "node": 0, "job": {k: v for k, v in split[0].items() if k != "depends_on"}},
    )  # fmt: skip
    assert send(lead, piece).status_code == 200


def test_a_job_that_runs_code_and_gives_up_goes_to_the_inbox(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock, code=True)
    state = mine(lead)
    nodes = [{"description": "Run it", "acceptance_criteria": "Exit 0", "runs_code": True}]
    first = plan(lead, state, nodes=nodes)
    send(lead, first)
    lent = cluster_record(
        lead,
        sign.RecordKind.CLUSTER_JOB,
        {"cluster": state["cluster"], "task": task, "plan": first.record.id, "version": 1,
         "node": 0, "job": {k: v for k, v in nodes[0].items()}},
    )  # fmt: skip
    assert send(lead, lent).status_code == 200
    for n in (a, b):
        given = say(n)
        assert given is not None
        hand_in(n, given, outcome="failed", output="")
    mine(lead)
    found = row(db_path, task)
    assert (found.status, found.reason) == ("operator", "job_given_up")

    # The person sends it back. Both members took it once (a node never takes a record
    # twice): it is dropped and the cluster's operator plans it anew.
    with store.connection(db_path) as conn:
        again = clusters.settle(conn, task, "again", clock(), note="Try once more")
        assert again.status == "waiting" and again.note == "Try once more" and again.replan
    assert say(lead, lead=True) is None
    assert row(db_path, task).status == "waiting"
    clock.advance(1)
    successor = member(registry, clock, lead=True)
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, row(db_path, task).cluster)
        dropped = work.job(conn, lent.record.id)
    assert current is not None and current.operator == successor.fingerprint
    assert dropped is not None and (dropped.status, dropped.reason) == ("dropped", "no_member_left")


# ── The role is a lease ──────────────────────────────────────────────────────


def test_the_operator_is_appointed_again_while_it_polls(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    for minute in range(0, 60, 5):
        clock.advance(5 * 60)
        heartbeat(lead, a, b)
        state = mine(lead)
        assert state["role"] == "operator", minute
    assert len(state["appointments"]) > 2
    assert {x["record"]["body"]["key"] for x in state["appointments"]} == {
        sign.encode_public(lead.key.public)
    }
    assert "appointment_renewed" in actions(db_path)
    # A renewal keeps the poll that asked for it as the operator's heartbeat.
    seen = row(db_path, task).operator_seen
    assert seen is not None and db.parse_iso(seen) == clock()
    # A job signed under the first appointment, long past, is still lent and checked.
    given = say(a)
    assert given is not None and given["task"]["record"]["id"] == lent.record.id
    trusted = sign.Trust(sign.load_root(sign.ROOT_PUB), clock=clock)
    for kept in a.call("GET", protocol.TRUST).json()["records"]:
        trusted.receive(kept)
    trusted.receive(given["task"])
    assert row(db_path, task).status == "running"


def test_a_lost_operator_is_replaced_and_its_late_records_refused(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    spare = member(registry, clock, lead=True)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)

    clock.advance(TERM / 2)
    heartbeat(lead, a, b, spare)
    clock.advance(TERM / 2 + 1)  # not seen for one term
    heartbeat(lead, a, b, spare)
    found = row(db_path, task)
    assert found.lost == 1 and found.status == "running"
    successor = mine(spare)
    assert successor["role"] == "operator"
    # The successor continues from the records: the plan is there.
    assert [p["record"]["id"] for p in successor["plans"]] == [first.record.id]
    assert mine(lead)["role"] != "operator"
    late = job(lead, state, first.record.id, 0)
    assert refusal(send(lead, late)) == "not_allowed"
    assert send(spare, job(spare, successor, first.record.id, 0)).status_code == 200
    assert "operator_lost" in actions(db_path)


def test_three_operators_lost_send_the_cluster_task_to_the_inbox(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    leads = [member(registry, clock, lead=True) for _ in range(3)]
    others = [member(registry, clock) for _ in range(2)]
    seen: set[str] = set()
    for _ in range(3):
        with store.connection(db_path) as conn:
            current = clusters.newest(conn, row(db_path, task).cluster)
        assert current is not None and current.operator not in seen
        seen.add(current.operator)
        for half in range(2):
            clock.advance(TERM / 2 + half)
            heartbeat(*leads, *others)
            for n in (*leads, *others):
                say(n, lead=n in leads)
    found = row(db_path, task)
    assert (found.status, found.reason) == ("operator", "operators_lost")
    assert seen == {n.fingerprint for n in leads}


def test_a_node_that_stops_leading_is_replaced(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    spare = member(registry, clock, lead=True)
    say(lead, lead=False)
    assert row(db_path, task).lost == 1
    assert mine(spare)["role"] == "operator"


def test_a_dropped_cluster_task_takes_its_jobs_with_it(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, _ = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    assert say(a) is not None
    with store.connection(db_path) as conn:
        with pytest.raises(clusters.SettleError):
            clusters.settle(conn, task, "accept", clock())
        clusters.settle(conn, task, "drop", clock())
        assert work.job(conn, lent.record.id).status == "dropped"  # type: ignore[union-attr]
    assert mine(lead)["role"] == "none"


# ── Storage ──────────────────────────────────────────────────────────────────


def test_the_cluster_tables_are_append_only(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    _, lead, _, _ = formed(registry, db_path, operator, clock)
    send(lead, plan(lead, mine(lead)))
    with store.connection(db_path) as conn:
        for sql in (
            "UPDATE appointments SET operator = operator",
            "DELETE FROM appointments",
            "UPDATE cluster_records SET version = 2",
            "DELETE FROM cluster_records",
            "DELETE FROM cluster_tasks",
            "UPDATE cluster_tasks SET signed_json = '{}'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)


def test_a_registry_of_the_twelfth_schema_is_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = db.connect(path)
    try:
        db.migrate(conn, store.MIGRATIONS[:12])
        conn.execute(
            "INSERT INTO nodes (fingerprint, public_key, status, registered_at, last_seen)"
            " VALUES (?, 'k', 'active', 'then', 'then')",
            ("a" * 64,),
        )
    finally:
        conn.close()
    with closing(store.open_registry(path)) as upgraded:
        found = store.node(upgraded, "a" * 64)
        assert found is not None and not found.takes_jobs and not found.lead
        assert clusters.cluster_tasks(upgraded) == []
        assert work.jobs(upgraded, cluster=None) == []


# ── The command line ─────────────────────────────────────────────────────────


def test_cli_appointer_cluster_add_clusters_inbox_settle(
    registry: Registry,
    registry_dir: Path,
    db_path: Path,
    root: sign.NodeKey,
    root_pub: Path,
    clock: FakeClock,
) -> None:
    clock.now = datetime.now(UTC)  # the CLI signs with the real time; the registry agrees
    key = sign.create_node_key(registry_dir / store.OPERATOR_KEY)
    with store.connection(db_path) as conn:
        admin.assign(conn, root, key.public, {sign.Scope.TASKS}, days=30, now=clock())

    made = registry_cli("appointer", "create")
    assert made.exit_code == 0, made.output
    appointer_key = sign.load_node_key(registry_dir / store.APPOINTER_KEY)
    public = sign.encode_public(appointer_key.public)
    assert public in made.output and "--scope appoint" in made.output
    again = registry_cli("appointer", "create")
    assert again.exit_code == 0 and appointer_key.fingerprint[:16] in again.output

    added = registry_cli(
        "cluster", "add", "--goal", "A [bold]poem[/bold]", "--acceptance", "Four", "--code"
    )
    assert added.exit_code == 0, added.output
    listed = json.loads(registry_cli("clusters", "--json").output)
    assert len(listed) == 1 and listed[0]["status"] == "waiting"
    task = listed[0]["task"]
    assert row(db_path, task).task.code
    assert "appointer is not assigned" in listed[0]["why"]

    with store.connection(db_path) as conn:
        admin.assign(conn, root, appointer_key.public, {sign.Scope.APPOINT}, days=30, now=clock())
    lead = member(registry, clock, lead=True)
    assert "1 of 3 free nodes" in json.loads(registry_cli("clusters", "--json").output)[0]["why"]
    member(registry, clock)
    member(registry, clock)
    shown = registry_cli("cluster", "show", task[:8])
    assert shown.exit_code == 0, shown.output
    assert "[bold]poem[/bold]" in shown.output and lead.fingerprint[:16] in shown.output
    assert "Nothing waits for the operator." in registry_cli("inbox").output

    refused = registry_cli("cluster", "settle", task[:8], "accept")
    assert refused.exit_code == 1 and "cannot be settled" in refused.output
    assert registry_cli("cluster", "settle", task[:8], "drop").exit_code == 0
    assert json.loads(registry_cli("clusters", "--json").output)[0]["status"] == "dropped"
    assert registry_cli("cluster", "show", "ffffffff").exit_code == 1


# ── Found in review ──────────────────────────────────────────────────────────


def test_a_job_every_member_took_once_goes_back_to_the_operator(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    given = say(a)
    assert given is not None
    hand_in(a, given, outcome="failed", output="")  # failed once: lent again
    assert say(b) is not None  # b takes it and falls silent
    clock.advance(work.LEASE.total_seconds() + 1)
    heartbeat(lead, a, b)
    with store.connection(db_path) as conn:
        found = work.job(conn, lent.record.id)
    assert found is not None and (found.status, found.reason) == ("operator", "no_member_left")
    # The operator may split it: a new plan version is taken.
    assert send(lead, plan(lead, mine(lead), version=2)).status_code == 200


def test_a_job_without_an_independent_reviewer_returns_for_replanning(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
    root: sign.NodeKey,
) -> None:
    _, lead, a, b = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    given = say(a)
    assert given is not None
    hand_in(a, given, outcome="failed", output="")
    given = say(b)
    assert given is not None
    assert hand_in(b, given, output="Roses...").json()["status"] == "recheck"

    no_model = Node(registry, clock)
    assert no_model.register().status_code == 200
    search = Node(registry, clock)
    assert (
        search.register(
            [{"provider": protocol.SEARCH_PROVIDER, "calls_per_day": 10, "tokens_per_day": 0}]
        ).status_code
        == 200
    )
    revoked = member(registry, clock)
    with store.connection(db_path) as conn:
        admin.revoke(conn, root, revoked.fingerprint, "test", now=clock())
    offline = member(registry, clock)
    clock.advance(1000)
    heartbeat(lead, a, b)
    with store.connection(db_path) as conn:
        found = work.job(conn, lent.record.id)
        assert found is not None and found.status == "recheck"
    assert offline.call("POST", protocol.LEAVE).status_code == 200

    mine(lead)
    with store.connection(db_path) as conn:
        found = work.job(conn, lent.record.id)
    assert found is not None and (found.status, found.reason) == ("operator", "no_reviewer_left")
    assert send(lead, plan(lead, mine(lead), version=2)).status_code == 200


def test_settle_again_replans_unreviewable_code_even_with_an_untried_member(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock, code=True)
    nodes = [NODES[0] | {"runs_code": True}]
    for version in range(1, protocol.MAX_PLAN_VERSIONS + 1):
        state = mine(lead)
        planned = plan(lead, state, version=version, nodes=nodes)
        assert send(lead, planned).status_code == 200
        lent = job(lead, state, planned.record.id, 0, version=version, runs_code=True)
        assert send(lead, lent).status_code == 200

        # The second member is still appointed and has never taken this record.
        assert b.heartbeat([]).status_code == 200
        given = say(a)
        assert given is not None
        assert hand_in(a, given, output="Code ran successfully").json()["status"] == "recheck"
        assert say(b) is None

        with store.connection(db_path) as conn:
            found = work.job(conn, lent.record.id)
            assert found is not None
            assert (found.status, found.reason) == ("operator", "no_reviewer_left")
            assert found.result is not None
            assert b.fingerprint in work.cluster_members(conn, task)
            if version == protocol.MAX_PLAN_VERSIONS:
                with pytest.raises(clusters.SettleError, match="no_versions"):
                    clusters.settle(conn, task, "again", clock())
                assert work.job(conn, found.id) == found
                assert row(db_path, task).status == "operator"
                break
            again = clusters.settle(conn, task, "again", clock())
            assert again.status == "waiting" and again.replan
            dropped = work.job(conn, found.id)
            assert dropped is not None and dropped.status == "dropped"
            assert dropped.result == found.result
        clock.advance(1)
        assert lead.heartbeat([]).status_code == 200
        assert b.heartbeat([LOCAL]).status_code == 200
        assert say(b) is None
        lead = member(registry, clock, lead=True)
        assert mine(lead)["role"] == "operator"


def test_a_task_its_old_operators_cannot_lead_does_not_hold_up_a_newer_one(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    old, lead, a, b = formed(registry, db_path, operator, clock)
    say(lead, lead=False)  # the operator stops leading: lost, the task waits again
    found = row(db_path, old)
    assert (found.status, found.lost) == ("waiting", 1)
    newer = add_task(db_path, operator, clock, goal="Another")
    say(lead, lead=True)  # it may lead again, but not the task it was lost on
    assert row(db_path, old).status == "waiting"
    found = row(db_path, newer)
    assert found.status == "running"
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, found.cluster)
    assert current is not None and current.operator == lead.fingerprint


def test_job_settle_leaves_a_cluster_job_to_its_cluster(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    _, lead, _, _ = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    lent = job(lead, state, first.record.id, 0)
    send(lead, lent)
    with store.connection(db_path) as conn, pytest.raises(admin.AdminError, match="cluster"):
        admin.settle(conn, lent.record.id[:8], "drop", now=clock())


def test_an_appointment_that_lapses_while_its_operator_polls_is_noticed(
    registry: Registry,
    registry_dir: Path,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    # The appointer key goes bad: the registry keeps answering and appoints nobody. (Not by
    # chmod: Windows has no POSIX modes, so the mode check never refuses the key there.)
    (registry_dir / store.APPOINTER_KEY).write_bytes(b"not a key")
    fresh = Registry(db_path, clock=clock)
    for n in (lead, a, b):
        n.registry = fresh
    for _ in range(7):
        clock.advance(5 * 60)
        heartbeat(lead, a, b)
        mine(lead)
    found = row(db_path, task)
    assert found.lost == 1 and found.status == "waiting"
    assert "operator_lost" in actions(db_path)


def test_nodes_get_only_the_appointments_they_need(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    _, lead, a, b = formed(registry, db_path, operator, clock)
    state = mine(lead)
    first = plan(lead, state)
    send(lead, first)
    for _ in range(12):  # an hour of renewals
        clock.advance(5 * 60)
        heartbeat(lead, a, b)
        state = mine(lead)
    handed = [
        r for r in lead.call("GET", protocol.TRUST).json()["records"]
        if r["record"]["kind"] == "appointment"
    ]  # fmt: skip
    assert len(state["appointments"]) > 3
    # The one the plan was signed under, and the newest.
    assert [r["record"]["id"] for r in handed] == [
        state["appointments"][0]["record"]["id"],
        state["appointments"][-1]["record"]["id"],
    ]


def test_cluster_seats_require_three_named_owners(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    unnamed = member(registry, clock, lead=True, owner=None)
    leader = member(registry, clock, lead=True, owner="Leader")
    same_owner = member(registry, clock, owner="Leader")
    first = member(registry, clock, owner="First")
    duplicate = member(registry, clock, owner="First")
    assert row(db_path, task).status == "waiting"
    with store.connection(db_path) as conn:
        # naming the unnamed node's owner could seat it: that is what is missing
        assert clusters.why_waiting(
            conn, appointer, registry.root, clock(), registry.online, row(db_path, task)
        ) == ("unnamed_owners", 4)
    registry_cli_free = unnamed  # it stays unnamed: without it, owners are what is missing
    with store.connection(db_path) as conn:
        conn.execute(
            "UPDATE nodes SET takes_jobs = 0 WHERE fingerprint = ?",
            (registry_cli_free.fingerprint,),
        )
        assert clusters.why_waiting(
            conn, appointer, registry.root, clock(), registry.online, row(db_path, task)
        ) == ("too_few_owners", 4)

    other = member(registry, clock, owner="Other")
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, row(db_path, task).cluster)
    assert current is not None and current.operator == leader.fingerprint
    assert same_owner.fingerprint not in current.members
    assert set(current.members) == {first.fingerprint, duplicate.fingerprint, other.fingerprint}


def test_cluster_recheck_excludes_recorded_executor_owner_and_past_operator_owner(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, executor, _ = formed(registry, db_path, operator, clock)
    with store.connection(db_path) as conn:
        work.set_owner(conn, lead.fingerprint, "Former operator")
        work.set_owner(conn, executor.fingerprint, "Executor")
    unnamed = member(registry, clock, owner=None)
    related_executor = member(registry, clock, owner="Executor")
    related_operator = member(registry, clock, owner="Former operator")
    successor = member(registry, clock, lead=True, owner="Successor")
    say(lead)
    clock.advance(1)
    state = mine(successor)
    assert state["role"] == "operator"
    independent = member(registry, clock, owner="Independent")
    planned = plan(successor, state)
    assert send(successor, planned).status_code == 200
    lent = job(successor, state, planned.record.id, 0)
    assert send(successor, lent).status_code == 200
    execution = say(executor)
    assert execution is not None and execution["stage"] == "execute"
    assert hand_in(executor, execution).json()["status"] == "recheck"
    with store.connection(db_path) as conn:
        work.set_owner(conn, executor.fingerprint, "Renamed executor")
        found = work.job(conn, lent.record.id)
        assert found is not None
        reviewers = clusters._untried_reviewers(conn, found)
    for node in (unnamed, related_executor, related_operator, lead, successor):
        assert node.fingerprint not in reviewers
        assert say(node, lead=node is successor) is None
    check = say(independent)
    assert check is not None and check["stage"] == "recheck"
    assert row(db_path, task).status == "running"


def test_reviewer_ranking_uses_owners_at_hand_in(
    registry: Registry, db_path: Path, operator: sign.NodeKey, clock: FakeClock
) -> None:
    executor = member(registry, clock, owner="Executor")
    reviewer = member(registry, clock, owner="Reviewer")
    for result_owner, verdict_owner in [
        ("Executor", "Executor"),
        (None, "Reviewer"),
        ("Executor", None),
        ("Executor", "Reviewer"),
    ]:
        with store.connection(db_path) as conn:
            work.set_owner(conn, executor.fingerprint, result_owner)
            work.set_owner(conn, reviewer.fingerprint, "Temporary reviewer")
            admin.add_job(
                conn, operator, protocol.Job(description="x", acceptance_criteria="y"),
                days=1, now=clock(),
            )  # fmt: skip
        execution = say(executor)
        assert execution is not None and hand_in(executor, execution).json()["status"] == "recheck"
        recheck = say(reviewer)
        assert recheck is not None and recheck["stage"] == "recheck"
        with store.connection(db_path) as conn:
            work.set_owner(conn, reviewer.fingerprint, verdict_owner)
        assert hand_in(reviewer, recheck).json()["status"] == "accepted"
    with store.connection(db_path) as conn:
        assert clusters._accepted_counts(conn) == {executor.fingerprint: 1}


def test_cluster_code_requires_the_signed_task_flag(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    _, lead, _, _ = formed(registry, db_path, operator, clock)
    state = mine(lead)
    code_node = NODES[0] | {"runs_code": True}
    answer = send(lead, plan(lead, state, nodes=[code_node]))
    assert refusal(answer) == "not_allowed"
    planned = plan(lead, state)
    assert send(lead, planned).status_code == 200
    assert (
        refusal(send(lead, job(lead, state, planned.record.id, 0, runs_code=True))) == "not_allowed"
    )


def test_revised_cluster_plan_cannot_add_or_change_code_nodes(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, _, _ = formed(registry, db_path, operator, clock, code=True)
    state = mine(lead)
    code_node = NODES[0] | {"runs_code": True}
    assert send(lead, plan(lead, state, nodes=[code_node, NODES[1]])).status_code == 200
    with store.connection(db_path) as conn:
        conn.execute("UPDATE cluster_tasks SET replan = 1 WHERE id = ?", (task,))
    for nodes in (
        [code_node | {"description": "different code"}, NODES[1]],
        [code_node, NODES[1] | {"runs_code": True}],
        [code_node, NODES[1], code_node],
    ):
        assert refusal(send(lead, plan(lead, state, version=2, nodes=nodes))) == "not_allowed"
    assert send(lead, plan(lead, state, version=2, nodes=[code_node, NODES[1]])).status_code == 200


def test_renewal_refills_only_with_independent_named_owners(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, stay, gone = formed(registry, db_path, operator, clock)
    unnamed = member(registry, clock, owner=None)
    leader_duplicate = member(registry, clock, owner=lead.fingerprint)
    member_duplicate = member(registry, clock, owner=stay.fingerprint)
    replacement = member(registry, clock, owner="Replacement")
    clock.advance(TERM / 2 + 1)
    heartbeat(lead, stay, unnamed, leader_duplicate, member_duplicate, replacement)
    state = mine(lead)
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, row(db_path, task).cluster)
    assert state["role"] == "operator"
    assert current is not None and gone.fingerprint not in current.members
    assert set(current.members) == {stay.fingerprint, replacement.fingerprint}


def test_renewal_without_a_second_owner_keeps_the_members_still_here(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, stay, gone = formed(registry, db_path, operator, clock)
    with store.connection(db_path) as conn:
        before = clusters.newest(conn, row(db_path, task).cluster)
    assert before is not None
    clock.advance(TERM / 2 + 1)
    heartbeat(lead, stay)  # `gone` is late and no node of a third owner is free
    assert mine(lead)["role"] == "operator"
    with store.connection(db_path) as conn:
        current = clusters.newest(conn, row(db_path, task).cluster)
    assert current is not None and current.expires_at > before.expires_at
    assert current.operator == lead.fingerprint and current.members == [stay.fingerprint]


def test_waiting_says_when_naming_owners_is_what_is_missing(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    member(registry, clock, lead=True)
    member(registry, clock)
    member(registry, clock, owner=None)  # online and lending, but nobody named its owner
    assert row(db_path, task).status == "waiting"
    with store.connection(db_path) as conn:
        why = clusters.why_waiting(
            conn, appointer, registry.root, clock(), registry.online, row(db_path, task)
        )
    assert why == ("unnamed_owners", 2)


def test_a_member_of_the_leaders_owner_is_not_counted_as_able_to_execute(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, lead, a, b = formed(registry, db_path, operator, clock)
    with store.connection(db_path) as conn:
        named = store.node(conn, lead.fingerprint)
        assert named is not None and named.owner is not None
        work.set_owner(conn, a.fingerprint, named.owner)
        found = row(db_path, task)
        current = clusters.newest(conn, found.cluster)
        assert current is not None
        leader = store.node(conn, lead.fingerprint)
        renamed = store.node(conn, a.fingerprint)
        other = store.node(conn, b.fingerprint)
        assert leader is not None and renamed is not None and other is not None
        assert not work.may_execute(conn, current.operator, renamed)
        assert work.may_execute(conn, current.operator, other)


def test_unnamed_owners_is_the_reason_only_when_naming_them_would_help(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task = add_task(db_path, operator, clock)
    member(registry, clock, owner="A")
    member(registry, clock, owner="B")
    member(registry, clock, owner=None)  # unnamed, and nobody here may lead
    with store.connection(db_path) as conn:
        why = clusters.why_waiting(
            conn, appointer, registry.root, clock(), registry.online, row(db_path, task)
        )
    assert why == ("no_leader", 2)


@pytest.mark.parametrize("note", ["bad\x1b", "bad\u202e"])
def test_settle_refuses_terminal_controls_in_a_note(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
    note: str,
) -> None:
    task, _, _, _ = formed(registry, db_path, operator, clock)
    with store.connection(db_path) as conn:
        with pytest.raises(clusters.SettleError, match="invalid_note"):
            clusters.settle(conn, task, "drop", clock(), note=note)
        found = clusters.cluster_task(conn, task)
        assert found is not None and found.note is None


def test_settle_takes_a_note_ending_in_crlf(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
) -> None:
    task, _, _, _ = formed(registry, db_path, operator, clock)
    with store.connection(db_path) as conn:
        clusters.settle(conn, task, "drop", clock(), note="line one\r\nline two\r\n")
        found = clusters.cluster_task(conn, task)
        assert found is not None and found.note == "line one\nline two"


@pytest.mark.parametrize("handed", [False, True])
def test_successor_must_be_independent_of_existing_and_pending_verdicts(
    registry: Registry,
    db_path: Path,
    operator: sign.NodeKey,
    appointer: sign.NodeKey,
    clock: FakeClock,
    handed: bool,
) -> None:
    task, lead, executor, reviewer = formed(registry, db_path, operator, clock)
    spare = member(registry, clock, lead=True)
    state = mine(lead)
    first = plan(lead, state)
    assert send(lead, first).status_code == 200
    assert send(lead, job(lead, state, first.record.id, 0)).status_code == 200
    execution = say(executor)
    assert execution is not None
    assert hand_in(executor, execution).json()["status"] == "recheck"
    check = say(reviewer, lead=True)
    assert check is not None and check["stage"] == "recheck"
    if handed:
        assert hand_in(reviewer, check).json()["status"] == "accepted"

    clock.advance(1)
    say(lead)  # withdraw from leadership
    assert mine(spare)["role"] == "operator"
    current = row(db_path, task)
    assert current.lost == 1 and current.status == "running"
    if not handed:
        assert hand_in(reviewer, check).json()["status"] == "accepted"
    successor = protocol.ClusterState.model_validate(mine(spare))
    [accepted] = successor.jobs
    assert accepted.status == "accepted" and reviewer.fingerprint in accepted.verdict_keys
