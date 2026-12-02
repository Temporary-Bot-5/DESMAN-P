"""What a node and the registry say to each other (ADR 0004; ROADMAP G.4, G.6, G.7b).

Both sides use these models: the node builds its requests from them (G.5) and the registry
validates every body with them where it enters, like any contract crossing a boundary. Every
request is signed (`net.request`); the bodies carry no secret. A lent module is named by its
provider, its model and the fingerprint of the API key (`openai_compat.key_id`), never the key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import unicodedata
import zlib
from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
    model_validator,
)

from desman.core.models import Kind
from desman.net import seal, sign
from desman.net.seal import message_text
from desman.net.sign import Fingerprint, PublicKeyText, RecordId, SignatureText, Signed, canonical
from desman.tuning_limits import TUNING_BOUNDS

if TYPE_CHECKING:
    from desman import bench

REGISTER: Final = "/v1/nodes/register"
HEARTBEAT: Final = "/v1/nodes/heartbeat"
LEAVE: Final = "/v1/nodes/leave"
TRUST: Final = "/v1/trust"
RELEASES: Final = "/v1/releases"
CLAIM: Final = "/v1/work/claim"
EXTEND: Final = "/v1/work/extend"
HAND_IN: Final = "/v1/work/hand-in"
CHECK_HAND_IN: Final = "/v1/proposals/check"
PROPOSALS: Final = "/v1/proposals"
CLUSTERS_MINE: Final = "/v1/clusters/mine"
CLUSTER_RECORDS: Final = "/v1/clusters/records"

SEARCH_ASK: Final = "/v1/search/ask"
SEARCH_WAIT: Final = 30
SEARCH_SKIPPED: Final = "the lending node could not run this search"
SEARCH_NEXT: Final = "/v1/search/next"
SEARCH_ANSWER: Final = "/v1/search/answer"
SEARCH_STATE: Final = "/v1/search/"
SEARCH_PROVIDER: Final = "searxng"

MAX_BODY: Final = 256 * 1024
MAX_RESULT_BYTES: Final = 160 * 1024
"""A result's text and files together, as JSON strings with every non-ASCII character escaped
(`\\uXXXX`, the longest any serializer writes them): what fits a request (`MAX_BODY`) with
room to spare, however the node encodes it."""
MAX_INPUT_BYTES: Final = 32 * 1024
MAX_PROPOSAL_BYTES: Final = 96 * 1024
MAX_CAPABILITIES: Final = 32
HEARTBEAT_SECONDS: Final = 300
"""How often the registry asks a node to say it is alive."""

ProviderId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]
ModelName = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,200}$")]
KeyId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]


class Capability(BaseModel):
    """A module a node lends, and how much of it a day."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    provider: ProviderId
    model: ModelName | None = None
    key: KeyId | None = None
    """The API key's fingerprint; None for a local model (the person's own hardware)."""
    calls_per_day: int = Field(ge=0, le=10_000_000)
    tokens_per_day: int = Field(ge=0, le=10_000_000_000)

    @model_validator(mode="after")
    def _search_quota(self) -> Capability:
        if self.provider == SEARCH_PROVIDER and (
            self.model is not None or self.key is not None or self.tokens_per_day != 0
        ):
            raise ValueError("search lends only calls")
        return self


def _distinct(capabilities: list[Capability]) -> None:
    names = [(c.provider, c.model, c.key) for c in capabilities]
    if len(set(names)) != len(names):
        raise ValueError("the same module twice")


class Register(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    capabilities: list[Capability] = Field(default_factory=list, max_length=MAX_CAPABILITIES)

    @model_validator(mode="after")
    def _once_each(self) -> Register:
        _distinct(self.capabilities)
        return self


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    capabilities: list[Capability] | None = Field(default=None, max_length=MAX_CAPABILITIES)
    """None: as before."""

    @model_validator(mode="after")
    def _once_each(self) -> Heartbeat:
        _distinct(self.capabilities or [])
        return self


class NodeState(BaseModel):
    """The registry's answer to register and heartbeat."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node: Fingerprint
    heartbeat_seconds: int


class Left(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    node: Fingerprint
    changed: bool


class TrustState(BaseModel):
    """Assignments still in their term and every revocation, oldest first, then the newest
    trust list in its term (G.6c): what a node checks on every poll (`sign.Trust.receive`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    records: list[Signed]


class Releases(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    records: list[Signed] = Field(max_length=5)


class Problem(BaseModel):
    """Any refusal. `error` is a `sign.Reason` or one of the registry's own words."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error: str
    detail: str = ""


class BenchmarkCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=32)
    plan: str = Field(min_length=1, max_length=32)
    plan_error: str | None = Field(default=None, max_length=1000)
    subtasks: int = Field(ge=0, le=1000)


class BenchmarkSnapshot(BaseModel):
    """The bounded result of one local proposal benchmark run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    mode: Literal["fake", "real"]
    source: str = Field(min_length=1, max_length=500)
    cases: list[BenchmarkCase] = Field(max_length=100)
    stats: dict[str, Any]
    limits: dict[str, int] | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_limits(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("limits") is not None:
            limits = data["limits"]
            if not isinstance(limits, dict) or any(name not in TUNING_BOUNDS for name in limits):
                raise ValueError("unknown workflow limits")
            for name, value in limits.items():
                low, high = TUNING_BOUNDS[name]
                if type(value) is not int or not low <= value <= high:
                    raise ValueError("workflow limit outside its integer bounds")
        return data


class ProposalChange(BaseModel):
    """One target text the proposal changes (as `improve.render` records it)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: str = Field(min_length=1, max_length=200)
    file: str = Field(min_length=1, max_length=200)
    old: str = Field(max_length=MAX_PROPOSAL_BYTES)
    new: str = Field(max_length=MAX_PROPOSAL_BYTES)


class ProposalDetails(BaseModel):
    """What another node needs to check the diff: the targets it may touch, each file's
    SHA-256 when it was made, the expected effect. Never the analyst's `evidence` (it quotes
    the person's own tasks) nor `settings` (`Config.tuning` is this machine's)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    changes: list[ProposalChange] = Field(min_length=1, max_length=32)
    base: dict[str, str]
    expected_effect: str = Field(default="", max_length=2000)


PROPOSAL_KIND: Final = "proposal_submission"
"""Inside every signed submission, so its signature can never pass for another node-signed
body (a record, a request)."""
MAX_PROPOSALS_PER_DAY: Final = 5
"""Submissions the registry keeps from one node in 24 hours."""
PROPOSAL_LIMIT: Final = "proposal_limit"
"""The registry's word (`Problem.error`) when a node is over `MAX_PROPOSALS_PER_DAY`."""


class ProposalSubmission(BaseModel):
    """What a person approved for sending to the registry (ROADMAP G.7). Only target texts:
    a proposal of settings stays on its machine."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["proposal_submission"] = PROPOSAL_KIND
    proposal: int = Field(ge=1)
    evaluation: int = Field(ge=1)
    base_commit: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    summary: str = Field(min_length=1, max_length=2000)
    details: ProposalDetails
    diff: str = Field(min_length=1, max_length=MAX_PROPOSAL_BYTES)
    verdict: Literal["better", "worse", "same"]
    mode: Literal["fake", "real"]
    base: BenchmarkSnapshot
    candidate: BenchmarkSnapshot

    @model_validator(mode="after")
    def _same_mode(self) -> ProposalSubmission:
        if self.base.mode != self.mode or self.candidate.mode != self.mode:
            raise ValueError("benchmark modes do not match the evaluation")
        return self


class SignedProposalSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    submission: ProposalSubmission
    signer: Fingerprint
    signature: SignatureText


class SubmitProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    signed: SignedProposalSubmission


class ProposalReceived(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    proposal: int
    evaluation: int
    status: Literal["submitted"]


# ── Work (G.6) ───────────────────────────────────────────────────────────────
#
# A job is one self-contained subtask (no dependencies), the body of a `task` record an
# operator signed. The registry lends it to one node at a time with a lease and its token,
# like `Store.claim()`: first to be done (stage `execute`), then, the result in hand, to a node
# of another owner to be reviewed (stage `recheck`). What a node hands in is a `result` or a
# `verdict` record signed by its own key.

LeaseToken = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Stage = Literal["execute", "recheck"]
InputName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
FilePath = Annotated[
    str,
    StringConstraints(
        pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*){0,7}$"
    ),
]


def _encoded(*texts: str) -> int:
    """Bytes the texts take as JSON strings at worst (ASCII-escaped)."""
    return sum(len(json.dumps(text, ensure_ascii=True)) for text in texts)


class Job(BaseModel):
    """The body of a `task` record: what a node is asked to do."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = Field(min_length=1, max_length=4000)
    acceptance_criteria: str = Field(min_length=1, max_length=2000)
    inputs: dict[InputName, str] = Field(default_factory=dict, max_length=16)
    kind: Kind = Kind.TEXT
    runs_code: bool = False

    @model_validator(mode="after")
    def _inputs_fit(self) -> Job:
        if _encoded(*self.inputs.values()) > MAX_INPUT_BYTES:
            raise ValueError(f"the inputs are over {MAX_INPUT_BYTES} bytes")
        return self


class Claim(BaseModel):
    """A node opts into jobs (by default) and fake proposal checks independently (G.7b)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    jobs: bool = True
    proposals: bool = False
    lead: bool = False
    """The node may be appointed to lead a cluster (`network.lead`, ADR 0006)."""


class Work(BaseModel):
    """Work lent to a node until `expires_at`, unless extended (`EXTEND`) with its token."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lease: LeaseToken
    expires_at: datetime
    stage: Stage
    task: Signed
    """The operator's `task` record, or a cluster operator's `cluster_job` (ADR 0006), as the
    node checks it (`sign.Trust`; a cluster job's appointment comes with the trust state)."""
    result: Signed | None = None
    """For `recheck`: the result to review, signed by the node that did the work."""
    result_key: PublicKeyText | None = None
    """For `recheck`: that node's public key, so the reviewer checks the signature itself."""

    cluster_task: Signed | None = None
    cluster_plan: Signed | None = None
    appointments: list[Signed] = Field(default_factory=list, max_length=sign.MAX_APPOINTMENTS)

    @model_serializer(mode="wrap")
    def _wire(self, serialize: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = serialize(self)
        if self.task.record.kind is not sign.RecordKind.CLUSTER_JOB:
            for field in ("cluster_task", "cluster_plan", "appointments"):
                data.pop(field, None)
        return data

    @model_validator(mode="after")
    def _cluster_evidence(self) -> Work:
        if self.task.record.kind is sign.RecordKind.CLUSTER_JOB:
            if self.cluster_task is None or self.cluster_plan is None:
                raise ValueError("a cluster job requires its signed task and plan")
        elif self.cluster_task is not None or self.cluster_plan is not None or self.appointments:
            raise ValueError("only a cluster job carries cluster evidence")
        return self

    @model_validator(mode="after")
    def _recheck_has_result(self) -> Work:
        if (self.stage == "recheck") != (self.result is not None and self.result_key is not None):
            raise ValueError("a recheck, and only a recheck, comes with a result and its key")
        return self


class ProposalWork(BaseModel):
    """A submitted proposal lent for one independent fake benchmark check."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    lease: LeaseToken
    expires_at: datetime
    proposal: LeaseToken
    submission: SignedProposalSubmission
    submitter_key: PublicKeyText


class ProposalCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["proposal_check"] = "proposal_check"
    proposal: LeaseToken
    lease: LeaseToken
    submission: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    outcome: Literal["refused", "failed", "unable", "checked"]
    reason: str = Field(default="", max_length=1000)
    mode: Literal["fake"] = "fake"
    commit: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    verdict: Literal["better", "worse", "same"] | None = None
    base: BenchmarkSnapshot | None = None
    candidate: BenchmarkSnapshot | None = None
    matches_submission: bool | None = None

    @model_validator(mode="after")
    def _results(self) -> ProposalCheck:
        complete = self.verdict is not None and self.base is not None and self.candidate is not None
        if (self.outcome == "checked") != complete:
            raise ValueError("only a checked proposal has a verdict and both snapshots")
        if self.outcome != "checked" and self.verdict is not None:
            raise ValueError("no verdict without a completed check")
        if self.outcome in ("refused", "unable") and (
            self.base is not None or self.candidate is not None
        ):
            raise ValueError("a refused or unavailable check has no snapshots")
        if any(s.mode != "fake" for s in (self.base, self.candidate) if s is not None):
            raise ValueError("checks run only the fake benchmark")
        if self.outcome != "checked" and self.matches_submission is not None:
            raise ValueError("only completed checks can match a submission")
        return self


class HandInCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    lease: LeaseToken
    record: Signed


class CheckReceived(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    proposal: LeaseToken
    status: str


class Offer(BaseModel):
    """The answer to a claim: work, or none for now."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    work: Work | None = None
    check: ProposalWork | None = None

    @model_validator(mode="after")
    def _one(self) -> Offer:
        if self.work is not None and self.check is not None:
            raise ValueError("an offer lends either a job or a proposal check")
        return self


class Extend(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    lease: LeaseToken


class Lease(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    lease: LeaseToken
    expires_at: datetime


class ResultFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: FilePath
    text: str


class Result(BaseModel):
    """The body of a `result` record: a node's work on a job."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job: RecordId
    lease: LeaseToken
    outcome: Literal["done", "failed"]
    """`failed`: the node could not do it (its models said so, or its retries ran out)."""
    output: str = Field(default="", max_length=MAX_RESULT_BYTES)
    files: list[ResultFile] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def _fits(self) -> Result:
        if len({f.path for f in self.files}) != len(self.files):
            raise ValueError("the same file twice")
        if _encoded(self.output, *(f.text for f in self.files)) > MAX_RESULT_BYTES:
            raise ValueError(f"the result is over {MAX_RESULT_BYTES} bytes")
        return self


MARKER: Final = "\n[truncated]"


def inputs(values: dict[str, str]) -> dict[str, str]:
    """Fit escaped JSON bytes, with a visible cut marker and at most sixteen inputs."""
    out: dict[str, str] = {}
    remaining = MAX_INPUT_BYTES
    items = list(values.items())
    if len(items) > 16:
        name, value = items[15]
        items = items[:15] + [
            (
                name,
                "[additional inputs folded into this entry]\n"
                + value
                + "\n"
                + json.dumps(dict(items[16:]), ensure_ascii=False),
            )
        ]
    for i, (name, value) in enumerate(items):
        budget = remaining // (len(items) - i)
        if len(json.dumps(value, ensure_ascii=True)) > budget:
            lo, hi = 0, len(value)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(json.dumps(value[:mid] + MARKER, ensure_ascii=True)) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            value = value[:lo] + MARKER
        out[name] = value
        remaining -= len(json.dumps(value, ensure_ascii=True))
    return out


def cluster_inputs(
    task_inputs: dict[str, str], depends_on: list[int], results: dict[int, Result]
) -> dict[str, str]:
    """Build the signed job inputs from the task and its accepted dependencies."""
    values: dict[str, str] = {}
    for dep in depends_on:
        result = results[dep]
        values[f"node-{dep}"] = result.output + "".join(
            f"\n{f.path}: {f.text}" for f in result.files
        )
    for name, value in task_inputs.items():
        values.setdefault(name, value)
    return inputs(values)


class Verdict(BaseModel):
    """The body of a `verdict` record: a node's review of another node's result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job: RecordId
    lease: LeaseToken
    result: RecordId
    """The `result` record reviewed."""
    accept: bool
    reason: str = Field(default="", max_length=2000)


class HandIn(BaseModel):
    """A signed `result` (stage `execute`) or `verdict` (stage `recheck`) and its lease."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lease: LeaseToken
    record: Signed


class Received(BaseModel):
    """The registry kept what was handed in; `status` is the job's now."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job: RecordId
    status: str


# ── Clusters (ADR 0006) ──────────────────────────────────────────────────────
#
# A cluster task is a goal the global operator signs (`cluster_task`, scope `tasks`). The
# registry appoints a node to lead it (`sign.Appointment`); that operator signs the plan, one
# `cluster_job` per node of the plan, and the final `cluster_result`. Every record of a
# cluster names its cluster and its cluster task first (`sign.ClusterRef`), which is how
# `sign.Trust` checks it against the appointment.

MAX_PLAN_NODES: Final = 8
MAX_PLAN_VERSIONS: Final = 3
"""The first plan and at most two new versions (a failed node split)."""


class ClusterTask(BaseModel):
    """The body of a `cluster_task` record: a goal to plan, not one subtask."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    goal: str = Field(min_length=1, max_length=4000)
    acceptance_criteria: str = Field(min_length=1, max_length=2000)
    code: bool = False
    """The person allows code to run in the cluster (ADR 0021). Left out of the signed body
    when false, so nodes of the release before it still read such a task."""
    inputs: dict[InputName, str] = Field(default_factory=dict, max_length=16)

    @model_serializer(mode="wrap")
    def _without_default_code(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.code:
            data.pop("code", None)
        return data

    @model_validator(mode="after")
    def _inputs_fit(self) -> ClusterTask:
        if _encoded(*self.inputs.values()) > MAX_INPUT_BYTES:
            raise ValueError(f"the inputs are over {MAX_INPUT_BYTES} bytes")
        return self


class PlanNode(BaseModel):
    """One subtask of a cluster's plan; it depends only on nodes before it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = Field(min_length=1, max_length=4000)
    acceptance_criteria: str = Field(min_length=1, max_length=2000)
    depends_on: list[int] = Field(default_factory=list, max_length=MAX_PLAN_NODES)
    kind: Kind = Kind.TEXT
    runs_code: bool = False


def code_runs_kept(before: list[PlanNode], after: list[PlanNode]) -> bool:
    """A later plan version never adds or changes a code run (ADR 0021): each `runs_code` node
    of `after` is one of `before`'s, with the same description, criteria and kind, each used
    once. A split may move or re-wire it, never rewrite it."""
    left = Counter((n.description, n.acceptance_criteria, n.kind) for n in before if n.runs_code)
    for node in after:
        if node.runs_code:
            key = (node.description, node.acceptance_criteria, node.kind)
            if not left[key]:
                return False
            left[key] -= 1
    return True


class ClusterPlan(BaseModel):
    """The body of a `cluster_plan` record. A new version keeps every node of the one before
    it whose result was accepted (ADR 0010: history is not rewritten); the last node gives
    the final result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cluster: RecordId
    task: RecordId
    version: int = Field(ge=1, le=MAX_PLAN_VERSIONS)
    nodes: list[PlanNode] = Field(min_length=1, max_length=MAX_PLAN_NODES)

    @model_validator(mode="after")
    def _a_graph_in_order(self) -> ClusterPlan:
        for index, node in enumerate(self.nodes):
            if len(set(node.depends_on)) != len(node.depends_on):
                raise ValueError(f"node {index} names a dependency twice")
            if any(not 0 <= d < index for d in node.depends_on):
                raise ValueError(f"node {index} depends on a node not before it")
        return self


class ClusterJob(BaseModel):
    """The body of a `cluster_job` record: one node of a plan, lent like a job. Its inputs
    are the accepted results of the node's dependencies, copied by code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cluster: RecordId
    task: RecordId
    plan: RecordId
    """The `cluster_plan` record the node belongs to."""
    version: int = Field(ge=1, le=MAX_PLAN_VERSIONS)
    node: int = Field(ge=0, lt=MAX_PLAN_NODES)
    job: Job


class ClusterResult(BaseModel):
    """The body of a `cluster_result` record: the cluster task is done."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cluster: RecordId
    task: RecordId
    plan: RecordId
    version: int = Field(ge=1, le=MAX_PLAN_VERSIONS)
    result: RecordId
    """The accepted `result` record of the plan's last node."""
    summary: str = Field(default="", max_length=2000)


ClusterRole = Literal["none", "operator", "member"]
ClusterJobStatus = Literal["execute", "recheck", "accepted", "operator", "dropped", "expired"]


class ClusterHandIn(BaseModel):
    """A cluster operator hands in one record of its cluster (`CLUSTER_RECORDS`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record: Signed


class ClusterReceived(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cluster: RecordId
    record: RecordId
    kind: str
    status: str
    """Where the cluster task is now."""


MAX_VERDICT_KEYS: Final = 8


class ClusterJobState(BaseModel):
    """A job of the cluster as the registry holds it: what was lent, what came back."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    job: Signed
    """The `cluster_job` record."""
    status: ClusterJobStatus
    reason: Annotated[str, Field(max_length=2000), AfterValidator(message_text)] | None = None
    """Why it came back to the operator (`failed`, `leases_lost`, `disputed`)."""
    result: Signed | None = None
    """The result being rechecked, accepted or disputed."""
    result_key: PublicKeyText | None = None
    verdicts: list[Signed] = Field(default_factory=list)
    verdict_keys: dict[Fingerprint, PublicKeyText] = Field(
        default_factory=dict, max_length=MAX_VERDICT_KEYS
    )


class ClusterState(BaseModel):
    """The answer to `CLUSTERS_MINE`: the caller's cluster, if it has one. Its operator gets
    everything it needs to continue from the records (a successor too, ADR 0006 decision 7);
    a member only learns which cluster it is in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: ClusterRole = "none"
    cluster: RecordId | None = None
    task: Signed | None = None
    """The `cluster_task` record."""
    appointment: Signed | None = None
    """The appointment in force (a renewed one when the old is past half its term)."""
    appointments: list[Signed] = Field(default_factory=list)
    """Every appointment of the cluster, oldest first: the operator checks earlier records."""
    plans: list[Signed] = Field(default_factory=list)
    jobs: list[ClusterJobState] = Field(default_factory=list)
    result: Signed | None = None
    note: Annotated[str, Field(max_length=2000), AfterValidator(message_text)] | None = None
    """What the global operator said when sending the cluster task back."""
    dropped_nodes: list[Annotated[int, Field(ge=0, lt=MAX_PLAN_NODES)]] = Field(
        default_factory=list, max_length=MAX_PLAN_NODES
    )
    replan: bool = False
    """The registry allows and expects a new plan version."""


def submission_hash(submission: ProposalSubmission) -> str:
    """Bind a check to the exact unsigned contents approved by the submitter."""
    return hashlib.sha256(canonical(submission.model_dump(mode="json"))).hexdigest()


def benchmark_snapshot(result: bench.Result) -> BenchmarkSnapshot:
    """One shared conversion for local uploads and independent checks (G.7b)."""
    return BenchmarkSnapshot.model_validate(result.model_dump(mode="json"))


Release = sign.Release


# Reports share one endpoint and one signature domain (G.9).
REPORTS: Final = "/v1/reports"
MAX_REPORT_BYTES: Final = 64 * 1024
REPORT_LIMIT: Final = "report_limit"
REPORT_POOL_FULL: Final = "report_pool_full"
MAX_REPORTS_PER_DAY: Final = 5
# Reports from keys that are not active nodes (a node that lends nothing never registers, but
# its person may still report a problem): all such keys together, per rolling day.
MAX_UNREGISTERED_REPORTS_PER_DAY: Final = 200


class SubtaskSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: str
    status: str
    description: str = Field(max_length=300)
    attempts: dict[str, int]
    failure: str | None = None
    cause: str | None = Field(default=None, max_length=500)


class TaskSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: str
    goal: str = Field(max_length=500)
    subtasks: list[SubtaskSnapshot] = Field(max_length=50)


class BugReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["bug"] = "bug"
    text: str = Field(min_length=1, max_length=4000)
    version: str = Field(min_length=1, max_length=64)
    commit: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] | None = (
        None
    )
    python: str
    system: str = Field(max_length=200)
    language: str
    task: TaskSnapshot | None = None


class MemoryShare(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["memory"] = "memory"
    since: str
    stats: dict[str, Any] | None = None
    failures: list[dict[str, Any]] | None = None
    plan_fallbacks: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _parts(self) -> MemoryShare:
        if self.stats is None and self.failures is None:
            raise ValueError("choose stats or failures")
        if (self.failures is None) != (self.plan_fallbacks is None):
            raise ValueError("failures and plan fallbacks go together")
        start = datetime.fromisoformat(self.since)
        offset = start.utcoffset()
        if (
            offset is None
            or offset.total_seconds() != 0
            or any((start.hour, start.minute, start.second, start.microsecond))
        ):
            raise ValueError("since must be UTC midnight")
        return self


DiagnosticScope = Literal["chat", "task"]
ReportKind = Literal["bug", "memory", "diagnostic"]
MAX_DIAGNOSTIC_CONTENT: Final = 4 * 1024 * 1024


class DiagnosticMeta(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    version: str = Field(max_length=64)
    commit: str | None = Field(default=None, max_length=64)
    python: str = Field(max_length=64)
    system: str = Field(max_length=200)
    language: str = Field(max_length=32)
    data_schema: int = Field(ge=0)
    config_schema: int = Field(ge=0)
    text: str = Field(max_length=4000)
    at: str = Field(max_length=40)
    scope: DiagnosticScope
    id: str = Field(max_length=64)


class DiagnosticSession(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    id: str = Field(max_length=128)
    created_at: str = Field(max_length=40)
    title: str | None = None
    messages: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    chat_turns: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    model_calls: list[dict[str, Any]] = Field(
        default_factory=list, max_length=MAX_DIAGNOSTIC_CONTENT
    )


class DiagnosticTask(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    id: str = Field(max_length=128)
    goal: str = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    priority: int
    tools: str = Field(max_length=64)
    created_at: str = Field(max_length=40)
    status: str = Field(max_length=64)
    subtasks: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    audit_log: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    model_calls: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    effects: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    artifacts: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)


class DiagnosticContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    meta: DiagnosticMeta
    config: dict[str, Any] = Field(max_length=32)
    environment: dict[str, bool | None] = Field(max_length=16)
    session: DiagnosticSession | None
    tasks: list[DiagnosticTask] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    operator_log: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    network_log: list[dict[str, Any]] = Field(max_length=MAX_DIAGNOSTIC_CONTENT)
    journal: list[dict[str, Any]] = Field(max_length=10_000)
    truncated: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict, max_length=10)

    @model_validator(mode="after")
    def _scope(self) -> DiagnosticContent:
        if self.meta.scope == "chat" and self.session is None:
            raise ValueError("chat report requires a session")
        if self.meta.scope == "task" and (self.session is not None or len(self.tasks) != 1):
            raise ValueError("task report requires exactly one task")
        return self


class DiagnosticReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    kind: Literal["diagnostic"] = "diagnostic"
    version: str = Field(max_length=64)
    commit: str | None = Field(default=None, max_length=64)
    python: str = Field(max_length=64)
    system: str = Field(max_length=200)
    language: str = Field(max_length=32)
    scope: DiagnosticScope
    payload: str = Field(min_length=1, max_length=MAX_BODY)
    content_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def pack(content: DiagnosticContent) -> tuple[str, str]:
    raw = canonical(content.model_dump(mode="json"))
    if len(raw) > MAX_DIAGNOSTIC_CONTENT:
        raise ValueError("diagnostic content is too large")
    return base64.b64encode(zlib.compress(raw, 9)).decode("ascii"), hashlib.sha256(raw).hexdigest()


def unpack(report: DiagnosticReport) -> DiagnosticContent:
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(
            base64.b64decode(report.payload, validate=True), MAX_DIAGNOSTIC_CONTENT + 1
        )
    except zlib.error as exc:
        raise ValueError("invalid diagnostic compression") from exc
    if len(raw) > MAX_DIAGNOSTIC_CONTENT or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid diagnostic stream")
    if hashlib.sha256(raw).hexdigest() != report.content_sha256:
        raise ValueError("diagnostic checksum mismatch")
    content = DiagnosticContent.model_validate_json(raw)
    if any(
        getattr(report, field) != getattr(content.meta, field)
        for field in ("version", "commit", "python", "system", "language", "scope")
    ):
        raise ValueError("diagnostic metadata mismatch")
    return content


Report = Annotated[BugReport | MemoryShare | DiagnosticReport, Field(discriminator="kind")]


class SignedReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    report: Report
    signer: Fingerprint
    signature: SignatureText


class SubmitReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    signed: SignedReport


class ReportReceived(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    kind: ReportKind


def report_limit(report: Report) -> int:
    return MAX_BODY if report.kind == "diagnostic" else MAX_REPORT_BYTES


def report_content(report: Report) -> bytes:
    return canonical({"kind": "report_submission", "report": report.model_dump(mode="json")})


# ── Messenger (G.10) ─────────────────────────────────────────────────────────

Handle = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{2,31}$")]
MESSENGER_KEY: Final = "/v1/messenger/key"
MESSENGER_PEER: Final = "/v1/messenger/peer"
MESSENGER_NAME: Final = "/v1/messenger/name"
MESSENGER_CONTACT: Final = "/v1/messenger/contact"
MESSENGER_SEND: Final = "/v1/messenger/send"
MESSENGER_INBOX: Final = "/v1/messenger/inbox"
MESSENGER_COMPLAIN: Final = "/v1/messenger/complain"
MAX_MESSAGES_PER_DAY: Final = 200
MAX_CONTACT_REQUESTS_PER_DAY: Final = 20
MAX_COMPLAINTS_PER_DAY: Final = 5
MESSAGE_DAYS: Final = 30
AWAY: Final = "away"
SUSPENDED: Final = "suspended"
MODERATION_DAYS: Final = 30
MAX_MODERATION_DAYS: Final = 365


class MessengerBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Moderation(MessengerBody):
    node: Fingerprint
    action: Literal["suspend", "lift"]
    reason: Annotated[str, Field(min_length=1, max_length=500), AfterValidator(message_text)]
    complaints: list[str] = Field(default_factory=list, max_length=20)
    lifts: RecordId | None = None

    @model_validator(mode="after")
    def _target(self) -> Moderation:
        if (self.action == "lift") != (self.lifts is not None):
            raise ValueError("only a lift must name a suspension")
        return self


class Suspension(MessengerBody):
    until: datetime
    reason: str
    record: str
    operator: Fingerprint


class SetName(MessengerBody):
    name: Handle


class MessengerName(MessengerBody):
    name: Handle


class ContactAction(MessengerBody):
    name: Handle
    action: Literal["add", "remove", "block", "unblock"]


class ContactState(MessengerBody):
    name: Handle
    state: Literal["contact", "asked", "none", "blocked"]


class PublishKey(MessengerBody):
    key: seal.MessengerKey


class KeyPublished(MessengerBody):
    pass


class PeerQuery(MessengerBody):
    name: Handle


class Peer(MessengerBody):
    name: Handle
    node_public: PublicKeyText
    key: seal.MessengerKey


class SendMessage(MessengerBody):
    to: Handle
    sealed: seal.Sealed


class MessageSent(MessengerBody):
    id: int
    sent_at: datetime


class InboxQuery(MessengerBody):
    after: int | None = Field(default=None, ge=0)
    with_name: Handle | None = None


class Message(MessengerBody):
    id: int
    sender: Handle
    recipient: Handle
    text: seal.Text | None = None
    sealed: seal.Sealed | None = None
    sent_at: datetime

    @model_validator(mode="after")
    def _payload(self) -> Message:
        if (self.text is None) == (self.sealed is None):
            raise ValueError("exactly one message payload required")
        return self


class Inbox(MessengerBody):
    suspended: Suspension | None = None
    name: Handle | None
    contacts: list[Handle]
    asked: list[Handle]
    asking: list[Handle]
    blocked: list[Handle]
    messages: list[Message] = Field(max_length=100)
    peers: list[Peer] = Field(default_factory=list, max_length=200)


class Complain(MessengerBody):
    content_key: seal.Raw32 | None = None
    name: Handle
    text: Annotated[str, Field(min_length=1, max_length=2000), AfterValidator(message_text)]
    message: int | None = Field(default=None, ge=1)


class ComplaintReceived(MessengerBody):
    id: str


def _search_query(query: str) -> str:
    if any(unicodedata.category(char) == "Cc" for char in query):
        raise ValueError("search query contains a control character")
    query = query.strip()
    if not 1 <= len(query) <= 300:
        raise ValueError("search query must have 1–300 characters")
    return query


def _search_url(url: str) -> str:
    if any(char.isspace() or unicodedata.category(char) == "Cc" for char in url):
        raise ValueError("search hit URL contains whitespace or a control character")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("search hit URL must use HTTP or HTTPS")
    return url


class SearchAsk(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    query: Annotated[str, AfterValidator(_search_query)]
    count: int = Field(default=8, ge=1, le=10)


class SearchAsked(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: LeaseToken
    wait_seconds: int = Field(ge=1, le=60)


class SearchJob(SearchAsk):
    id: LeaseToken
    expires_in: float = Field(gt=0, le=SEARCH_WAIT)


class SearchJobs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    jobs: list[SearchJob] = Field(max_length=4)


class SearchPoll(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    limit: int = Field(ge=1, le=4)


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    title: str = Field(max_length=300)
    url: Annotated[str, StringConstraints(max_length=2000), AfterValidator(_search_url)]
    snippet: str = Field(max_length=1000)


class SearchAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: LeaseToken
    hits: list[SearchHit] = Field(max_length=10)
    error: str | None = Field(default=None, max_length=200)


class SearchState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: LeaseToken
    state: Literal["waiting", "answered", "expired", "gone"]
    hits: list[SearchHit] | None = Field(default=None, max_length=10)
    error: str | None = Field(default=None, max_length=200)


OPERATOR_PREFIX: Final = "/v1/operator/"
OPERATOR_WHOAMI: Final = OPERATOR_PREFIX + "whoami"
OPERATOR_INBOX: Final = OPERATOR_PREFIX + "inbox"
OPERATOR_JOBS: Final = OPERATOR_PREFIX + "jobs"
OPERATOR_JOB: Final = OPERATOR_PREFIX + "job"
OPERATOR_JOB_ADD: Final = OPERATOR_PREFIX + "job/add"
OPERATOR_JOB_SETTLE: Final = OPERATOR_PREFIX + "job/settle"
OPERATOR_CLUSTERS: Final = OPERATOR_PREFIX + "clusters"
OPERATOR_CLUSTER: Final = OPERATOR_PREFIX + "cluster"
OPERATOR_CLUSTER_ADD: Final = OPERATOR_PREFIX + "cluster/add"
OPERATOR_CLUSTER_SETTLE: Final = OPERATOR_PREFIX + "cluster/settle"
OPERATOR_COMPLAINTS: Final = OPERATOR_PREFIX + "complaints"
OPERATOR_COMPLAINT: Final = OPERATOR_PREFIX + "complaint"
OPERATOR_COMPLAINT_DISMISS: Final = OPERATOR_PREFIX + "complaint/dismiss"
OPERATOR_MODERATION: Final = OPERATOR_PREFIX + "moderation"
OPERATOR_SUSPENSIONS: Final = OPERATOR_PREFIX + "suspensions"
OPERATOR_REPORTS: Final = OPERATOR_PREFIX + "reports"
OPERATOR_REPORT: Final = OPERATOR_PREFIX + "report"
OPERATOR_NODES: Final = OPERATOR_PREFIX + "nodes"
OPERATOR_OWNER: Final = OPERATOR_PREFIX + "owner"
OPERATOR_LOG: Final = OPERATOR_PREFIX + "log"

OperatorPrefix = Annotated[str, StringConstraints(min_length=1, max_length=64)]
OperatorDecision = Literal["accept", "again", "drop"]
JobStatus = Literal["execute", "recheck", "accepted", "operator", "dropped", "expired"]
ClusterStatus = Literal["waiting", "running", "operator", "accepted", "dropped", "expired"]


class OperatorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class OperatorEmpty(OperatorRequest):
    pass


class OperatorRef(OperatorRequest):
    id: OperatorPrefix


class OperatorJobQuery(OperatorRequest):
    status: JobStatus | None = None


class OperatorClusterQuery(OperatorRequest):
    status: ClusterStatus | None = None


class OperatorRecord(OperatorRequest):
    record: Signed


class OperatorSettle(OperatorRef):
    decision: OperatorDecision


class OperatorClusterSettle(OperatorSettle):
    note: str | None = Field(default=None, max_length=2000)


class OperatorComplaintsQuery(OperatorRequest):
    all: bool


class OperatorReportQuery(OperatorRequest):
    kind: ReportKind | None = None


class OperatorOwner(OperatorRequest):
    node: OperatorPrefix
    owner: str | None = Field(min_length=1, max_length=64)


class OperatorLogQuery(OperatorRequest):
    limit: int = Field(ge=1, le=500)


class OperatorReply(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)


class OperatorDismissed(OperatorReply):
    id: OperatorPrefix


class OperatorIdentity(OperatorReply):
    fingerprint: Fingerprint
    scopes: list[sign.Scope]
    until: datetime


class OperatorJob(OperatorReply):
    job: str
    signer: str
    status: JobStatus
    reason: str | None
    result: str | None
    created_at: str
    expires_at: str
    task: Job
    cluster: str | None


class OperatorHanded(OperatorReply):
    id: str
    node: str
    kind: str
    outcome: str
    received_at: str
    body: dict[str, Any]


class OperatorJobDetail(OperatorJob):
    handed_in: list[OperatorHanded]


class OperatorJobs(OperatorReply):
    jobs: list[OperatorJob]


class OperatorCluster(OperatorReply):
    task: str
    cluster: str
    status: ClusterStatus
    reason: str | None
    note: str | None
    signer: str
    lost: int
    created_at: str
    expires_at: str
    goal: ClusterTask
    operator: str | None
    members: int
    plan_version: int
    jobs: int
    accepted: int
    why: str | None
    free: int | None


class OperatorClusterDetail(OperatorCluster):
    members_list: list[str]
    plan: ClusterPlan | None
    job_list: list[OperatorJob]
    result: ClusterResult | None
    output: str | None = None


class OperatorClusters(OperatorReply):
    clusters: list[OperatorCluster]


class OperatorInbox(OperatorJobs, OperatorClusters):
    job_results: dict[str, str] | None = None
    cluster_results: dict[str, str] | None = None


class ModerationRow(OperatorReply):
    id: str
    node: str
    action: Literal["suspend", "lift"]
    lifts: str | None
    signer: str
    issued_at: str
    expires_at: str
    lifted: bool
    in_force: bool | None = None


class ComplaintRow(OperatorReply):
    id: str
    from_node: str
    about_node: str
    from_name: str | None
    about_name: str | None
    message_id: int | None
    created_at: str
    status: str
    count: int


class ComplaintDecision(OperatorReply):
    complaint: str
    decision: str
    record: str | None
    note: str | None
    decided_at: str


class ComplaintDetail(ComplaintRow):
    text: str
    message_text: str | None
    decisions: list[ComplaintDecision]


class OperatorComplaints(OperatorReply):
    complaints: list[ComplaintRow]


class OperatorSuspensions(OperatorReply):
    suspensions: list[ModerationRow]


class OperatorReport(OperatorReply):
    id: str
    node: str
    kind: ReportKind
    created_at: str


class OperatorReportDetail(OperatorReport):
    report: SignedReport
    content: DiagnosticContent | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_content(self, serialize: SerializerFunctionWrapHandler) -> dict[str, Any]:
        record: dict[str, Any] = serialize(self)
        if self.content is None:
            record.pop("content", None)
        return record

    def display(self) -> dict[str, Any]:
        record = self.model_dump(mode="json", exclude={"content"})
        if self.report.report.kind == "diagnostic":
            content = self.content or unpack(self.report.report)
            record["report"] = content.model_dump(mode="json")
        return record


class OperatorReports(OperatorReply):
    reports: list[OperatorReport]


class OperatorNode(OperatorReply):
    node: str
    name: str | None = None
    status: Literal["active", "left", "revoked"]
    capabilities: list[Capability]
    registered_at: str
    last_seen: str
    owner: str | None
    takes_jobs: bool
    lead: bool


class OperatorNodes(OperatorReply):
    nodes: list[OperatorNode]


class OperatorLogEntry(OperatorReply):
    seq: int
    ts: str
    action: str
    node: str | None
    details: dict[str, Any]


class OperatorLog(OperatorReply):
    entries: list[OperatorLogEntry]
