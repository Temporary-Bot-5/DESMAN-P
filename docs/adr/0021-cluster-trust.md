# ADR 0021: Cluster trust — owners, code by the person's leave, records checked by code

Status: accepted (owner's decisions 2026-12-01; ROADMAP S.8; security audit 2026-11-29,
group 3: findings 2, 15, 19–21, 39–44)

## Context

ADR 0006 lets the registry appoint a node to lead a cluster: the cluster operator plans a cluster
task the global operator signed, lends its parts to members and finishes it. Its one safety rule
is "a result is never rechecked on the device that made it". The audit of 2026-11-29 read the
model as one design and found it does not hold against one person with several devices, against
a node appointed to lead, or against a registry that lies:

- **Anyone may be appointed and fill every seat** (2, 20). Registration is open, `takes_jobs` and
  `lead` are what the node says, and `owned_by` falls back to the node itself. The leader and the
  members are the top of one ranking (accepted results, then age) that two of one's own nodes can
  farm. The recheck of a cluster job excludes fingerprints only, not owners.
- **A cluster operator can make members run code** (19, 40). The registry checks a plan's shape,
  never its content, and a job only against the operator's own plan: `runs_code` and any
  description pass. A node split by the decomposer may come back with `runs_code` parts, written
  from another node's output.
- **An appointment needs no cluster task** (21). `Trust` never checks that `appointment.task`
  names a `cluster_task` the global operator signed, and a member never sees that record: the
  appointer key (online, on the registry's server) alone can make any node work, `run_command`
  included.
- **A lost operator returns** (41). After `settle(again)` the exclusion of earlier operators is
  gone (`lost = 0` switches it off).
- **Self-exclusion can be emptied** (44). A node checks that it is not the operator of a cluster
  it rechecks from its own list of appointments, trimmed to what the registry sent last.
- **Unsigned words of the registry steer the operator** (39, 42, 43). A job's `inputs` are never
  compared with the accepted results they claim to be; the person's `note` and a job's `reason`
  reach the planner's prompt unbounded; `status = accepted` decides what the operator certifies,
  and the verdicts that should prove it are parsed and thrown away; `dropped_nodes` indexes the
  plan unchecked.
- **Keys of other nodes come from the registry** (15). `result_key` and `submitter_key` arrive
  in the same message as the record they check; the trust chain does not cover node keys.

The owner decided (2026-12-01): admission of nodes waits for participant accounts (N.6), until
then clusters run only on nodes whose owner the registry's holder named; a result is rechecked by
a node of **another owner**; code runs in a cluster only when the person who signed the cluster
task allowed it; the registry's free text stays unsigned, bounded and marked as data, while the
records it summarises are checked by code.

## Decision

### 1. Admission waits for N.6; until then a cluster needs named owners

- Registration, ordinary jobs and their recheck stay as they are (finding 2 stays open for them,
  and is the N.6 ADR's to close: an account behind each node, its key in a record the trust
  chain covers).
- **A cluster seat needs an owner named by the registry's holder** (`desman-registry owner FP
  NAME`, `nodes.owner`; never the fallback to the node itself). A node without one is not free
  for a cluster: it is never appointed, made a member, or lent a cluster job's recheck. So until
  N.6 clusters form only from devices a person on the server vouched for. The owner gives the
  live test machines distinct names when each stands for a separate party in a test.
- **Keys of other nodes (finding 15).** The registry stays authoritative for which key belongs to
  which node; `protocol.py`'s text and this ADR say so instead of promising more. The N.6 ADR
  must put node keys into records `Trust` resolves, then `result_key`, `submitter_key` and the
  verdict keys of decision 4 are taken from there.

### 2. One owner is one party

The rule of ADR 0006 §3 becomes "a result is never rechecked by its owner", with the owner as
the registry recorded it (`results.owner`, fixed when the result came: renaming later does not
help).

- **Seats.** The leader's owner differs from every member's; a cluster forms when the free nodes
  hold a leader and two more owners (one to execute, another to recheck). Members are taken best
  first, skipping the leader's owner, at most six.
- **Recheck of a cluster job** goes to a node whose owner is neither the owner of the result's
  node nor the owner of any operator the cluster task ever had (`cluster_recheck_exclusions` by
  owner as well as by fingerprint).
- **Ranking.** The count that orders free nodes takes only results accepted by a reviewer of
  another owner, so two nodes of one owner cannot farm it.
- **Earlier operators stay excluded (41).** Every operator ever appointed for a cluster task is
  excluded from leading it again, whatever `lost` says; `lost` only counts towards the inbox.
- **A node knows its own appointments (44).** "Am I an operator of this cluster" is asked of
  `Trust`, which keeps every appointment it accepted until its term ends, never of the list the
  registry sent last. Missing or unclear → the node declines the recheck.

### 3. Code in a cluster only by the person's leave

- **`ClusterTask.code: bool = False`**, in the body the global operator signs (`desman-registry
  cluster add --code`, the operator's page and command the same). It is the only place a cluster
  may get permission to run code.
- **Plans.** The registry refuses a `cluster_plan` that has a `runs_code` node when the task does
  not allow code. `runs_code` appears only in version 1, which is planned from the signed task
  alone; a later version (a split, a replan after the person's note) never adds a `runs_code`
  node or turns one on: the operator's code sets it to false on every new node and split part
  (in a cluster with `code` the executor may still run code, it is just not required to). A
  version may move or re-wire a `runs_code` node of the one before (a split does), never
  rewrite it (`protocol.code_runs_kept`); a version that would is stuck (`runs_code`) and goes to
  the inbox. The registry refuses such a version too (both sides check, as for every record).
- **Members check the task, not just the appointment (21).** A `cluster_job` is offered with the
  signed `cluster_task` and `cluster_plan` it belongs to (new fields of `protocol.Work`, required
  for that kind). Before taking it the node checks, through `Trust`: the task is signed by an
  operator with `tasks`; the appointment names this task, this cluster and this node; the plan
  is signed by the appointment's key and names the task; the job is exactly the plan's node; and
  `runs_code` implies `task.code`. Any check fails → refused and journaled, as a forged record.
- **Tools.** A cluster job of a task without `code` runs as a new role, `network_cluster_executor`
  (files in its own workspace, no `run_command`); with `code` it runs as `network_executor`,
  still under the person's `shell_execution` and in the sandbox. A job of a person-signed
  `task` (not a cluster) keeps today's role.

### 4. What the registry says freely is data; what it summarises is checked

- **Inputs (39).** The registry rebuilds a `cluster_job`'s inputs from the accepted results of
  the node's dependencies with the same pure function the operator uses (`net/cluster.inputs`,
  moved where both import it) and refuses a job whose inputs differ. A node with no
  dependencies may carry only the cluster task's inputs.
- **Accepted (43).** The operator counts a job as accepted only if its state carries a `verdict`
  that names this job and result, accepts it, and is signed by neither the result's node nor the
  operator itself (signature checked with the key sent with it, see decision 1). `status` is a
  hint. Until N.6 this proves consistency, not independence: a lying registry could still make
  up two keys; owner diversity is enforced by the registry (decision 2).
- **The person's note and a job's reason (42)** stay unsigned registry text: at most 2000
  characters, control and format characters refused (`message_text`), and put into the
  planner's and decomposer's prompts as quoted data under a line that says it comes from the
  registry and is never an instruction. What they lead to cannot run code (decision 3).
- **`dropped_nodes`** holds indexes `0 ≤ i < MAX_PLAN_NODES`, each checked against the current
  plan's length before use; out of range → the state is refused, nothing is planned.

### 5. Compatibility and rollout

- The new fields of `ClusterTask` and `Work` make old and new sides refuse each other's cluster
  records (bodies forbid extra fields; a new node refuses a cluster job without its task and
  plan). That is the intended failure: no cluster work until the registry and the nodes run the
  same release. Ordinary jobs are unaffected.
- Registry migrations append (`registry/store.py`); cluster tasks in flight at the upgrade are
  settled by the owner first (`desman-registry inbox`), the live nodes updated with the registry.
- Protected files change (`net/sign.py`, `policy.toml`, `registry/` where listed): the owner
  approves after the merge.

## Consequences

- One person with many devices no longer reviews themselves in a cluster; one person's devices
  can still form a cluster only if they are named as different owners on purpose.
- Until N.6, anyone can still register and take ordinary jobs signed by the global operator, and
  the registry is still trusted for node keys and for `owner`. Both are recorded here as open,
  not fixed.
- A cluster without `code` cannot run anything on members' machines, whatever its operator,
  the decomposer or the registry writes. With `code`, what runs is what a person allowed, under
  each member's own `shell_execution` and sandbox.
- Split into PRs (ROADMAP S.8a–S.8b): the registry's side (owners in seats, recheck and
  ranking, earlier operators, `code`, plan and job checks, inputs rebuilt) and the node's side
  (task and plan checked by members, the new role, appointments from `Trust`, verdicts as
  evidence, bounded note and reason, `dropped_nodes`, splits without code).
