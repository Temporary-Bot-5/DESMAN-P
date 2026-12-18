# 0028. The master spares the strong model: delegate what code can check

Status: proposed (Claude, 2026-12-12, ROADMAP MB.0; the owner's decision of the same day: phase MB
comes before the rest of SC). Becomes accepted when the owner has read it.

## Context

Many weak models do not replace one strong one in everything (the agent comparison of
2026-12-10: DESMAN's quality on nemotron-3-ultra was not worse than Aider's, but it cost
about 60 times the input tokens on code tasks, ROADMAP SC.4f). The cluster of small models
is still worth having for price and fault tolerance. What it can add to a strong model is
relief: reading, searching and drafting that the strong model would otherwise pay for in
tokens. ADR 0015 gave the master module (one strong model works a whole goal) and `delegate`
(it hands parts to the cluster). Nothing yet measures what that saves, decides in code what
to hand over, or checks what comes back without the master reading it.

## Decision

1. **The metric.** Tokens of the strong model per solved task, at the same share of tasks
   solved. Price, time and fault tolerance are second. A change in this phase is kept only if
   the metric falls and the share solved does not.
   *Strong model tokens* are the tokens of calls made for a master subtask (`subtasks.master`
   = 1, the whole-goal subtask of ADR 0015). Everything else on the task (parts handed over,
   reviews, summaries) is *module tokens*. `desman stats` and `--json` show both per task
   (MB.1), and a table in `docs/` holds the baseline "master alone" before any change.
2. **What is delegated.** Only work that can be split off *and* checked by code: reading or
   searching that returns excerpts with quotes (checked as in L.2), a test run, a linter run,
   output of a fixed schema. Small things the master does itself: a task whose brief, criterion
   and review would cost more than the work is not handed over. Writing into one coherent piece
   of code is done by one executor; reading and checking go in parallel.
3. **The threshold is code.** `delegation.py` (MB.3) decides from features of the task: size
   of what must be read, number of files, whether a check exists. No model decides whether to
   delegate; the master may delegate below the threshold only if the person set it.
   Owner, 2026-12-13 (MB.5): the master keeps all its tools and is strongly advised to use
   free modules; code tells it which models are free and offers no delegation when none is.
   A master with web tools may delegate whatever the size of the task's files.
   Owner, 2026-12-14: the advice is now a requirement, first in the master's instructions: it
   must use the modules before doing such work itself. Only the prompt says so; the tools stay.
   The limit of 2 delegations is gone (owner, 2026-12-14): a delegation costs one of the
   attempt's tool rounds, spent rounds do not come back after it, and the master is told how
   many are left after each step.
4. **A brief and a short result.** A part has a goal, its inputs, and an acceptance check that
   code can run (MB.2). A module returns a short result (a summary or excerpts); its full trace
   stays in the store. The master sees the summary, never the raw output of modules, and may
   ask for a fragment of the trace by reference (a tool, read-only, journaled).
5. **Acceptance by code.** The result is accepted when the brief's check passes (tests,
   linter, schema, quotes found in the source), not when the master finds it convincing: a
   convincing wrong answer outweighs a right one. The reviewer's role is unchanged for what
   code cannot check.
6. **Escalation.** A part that fails twice is not tried a third time by modules: it goes to
   the master, or, if the master already had it, to `needs_human`. This replaces the retry
   strategies for delegated parts only; the retry policy of ordinary tasks does not change.
7. **What does not change.** Permissions, the sandbox, the workspace guard, the call journal
   (every tool call, `repeatable` where safe), protected files and their approvals, the human's
   confirmation of changes to DESMAN, and the planned roles: no new role is added. Delegation
   stays inside one task and never reaches desman-global (ADR 0015, point 6).
8. **Measured, not believed.** MB.6 runs the same tasks with the master alone and with modules
   (tokens of the strong model, share solved, price, time), by class of task, and a table
   "what to delegate" decides which rules of point 3 stay. A rule that does not lower the metric
   is removed.

## Consequences

- The master's prompt shrinks for reading tasks; the cost moves to free modules and to code
  that checks. Each hand-over still costs a brief and a check, which is why small tasks stay
  with the master.
- A weak module's wrong result costs a check and a retry in modules, not a strong-model read.
- More code decides (threshold, acceptance, escalation), so more is tested without a model:
  FakeLLM for the flow, real runs only in MB.1 and MB.6.
- Steps: MB.1 metric and baseline; MB.2 brief and short result; MB.3 threshold; MB.4 acceptance
  and escalation; MB.5 reading and searching on modules; MB.6 comparison and the table.
