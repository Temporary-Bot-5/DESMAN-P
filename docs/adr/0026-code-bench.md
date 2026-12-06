# 0026. Code tasks with hidden tests: the measure of how well DESMAN writes code

Status: accepted (Claude, 2026-12-06, ROADMAP L.7; the owner asked for L.7 before SC.2)

## Context

The benchmark of proposals (`bench.py`, 5.5) runs four goals without tools: it measures prompts
and the workflow, not code. Whether DESMAN writes working code was judged only by the reviewer's
tests (L.5), which a model writes and which change with every attempt. SC.2 (code proposals) and
SC.5 need a fixed measure that no model writes and no model sees, and the person wants to know
which of their models writes code well.

## Decision

1. **A fixed set, apart from the proposal benchmark.** `bench_code.py` holds six cases (Roman
   numerals, merging intervals, an expression calculator without `eval`, an LRU cache, word
   frequencies, CSV column statistics). Each is a goal asking for one Python file, a hidden
   pytest module, and a reference solution. The goals spell out every behaviour the tests check
   (edge cases and errors included), so a failure is the code's, not an unclear goal's. Our own
   tests check that every reference passes its hidden tests and that a wrong solution fails them.
2. **Worked like any task.** Each case is planned by the planner and worked by the executor and
   the reviewer (with its own tests, L.5) on a database of its own, in a folder next to the
   person's database. The executor gets the workspace and `run_command` in the sandbox, never
   the network or the person's files (`bench_code.access`). The workflow's limits are the
   defaults whatever the person tuned (only the models and keys each role asks first are
   theirs, as in the master check), so runs stay comparable. It runs only while the person's
   `shell_execution` is on and the sandbox can run; otherwise the command refuses. The switch
   and the tool policy are read live: turned off mid-run, `run_command` stops at once. The goals
   ask for the standard library only.
3. **Judged by code, after the task.** When a case's task stops, code runs its hidden tests
   against the files the task left, through the reviewer's sandboxed runner (ADR 0019: a
   throwaway copy, an isolated pytest, a sealed JUnit report). Like the reviewer's run, this is
   code's own check, not a tool call. No model sees the hidden tests: they are in no prompt, and
   the run happens after the work is over. A case is solved when its task is done and every
   hidden test passed in a verified run. A run that hangs, crashes or leaves no verified
   report counts against the code (the hidden tests are known to pass on the reference). The
   residual risk of ADR 0019 (code under test that patches pytest in process) stays. With bwrap,
   the sandbox can read the system's folders: if DESMAN is installed in one of them, the
   command refuses, since the measured code could read the cases there.
4. **Kept by model.** `desman bench code [PROVIDER/MODEL]` runs the set on the person's models
   (or one named model), spending their quota, on a database of its own whose protected-file
   check uses the person's latest approval (`protected.carry`; the master check does the same),
   and appends each case to `code_checks`
   (append-only): status, tests passed and failed, and the executor's model of the task's last
   successful call. Each case is kept as soon as it is judged, so a run broken off keeps what
   it spent quota on. A short pause (a per-minute limit, up to 15 minutes) is waited for, as in
   `desman run`. A case says nothing about the model, and is not kept, when a longer pause of a
   provider or of the sandbox left its task unfinished (the run stops there: the next cases
   would meet the same limit), when a provider failed its task (a limit, an outage or a refusal
   that used up the retries: the run stops there too), when no executor call of its task got
   an answer (the case shows the named model or the one the code executor asks first), when the
   person turned `shell_execution` off at any moment of the case (the run stops before the
   work's code runs again), or when the
   hidden tests could not run for a reason outside the code (no sandbox, a disk low on space:
   other programs write to it too; the run stops there). A package outside the standard
   library and files over the sandbox's quota (copied, or written while the tests ran) count
   against the code. A model the person named keeps their label, whatever name the provider
   answers with. `desman stats` shows, for the newest case set and
   real runs, the share of the kept cases each model solved.
5. **Protected.** `bench_code.py` (the cases, their run, the record and the share read back
   for `desman stats`) and `bench_cli.py` are protected files: an agent cannot change the
   tests, their run or the record of it. A skipped hidden test counts as a failure (none skips
   by itself). A provider's failure is told from the work's by the task's latest model call:
   a refusal or interruption while it failed is the provider's.
6. **Not in `proposals evaluate` yet.** The proposal benchmark's `Result` is part of the
   registry's protocol (G.7b checks compare it). The code set joins the evaluation of code
   proposals in SC.2, with a version of its own; until then the proposal benchmark and its
   protocol are unchanged.
7. **The chat hears no reasons.** In the chat, the outcome given to the interlocutor (which may
   be a model being measured) leaves out each case's reason, which can name hidden tests; the
   person still sees the whole table.

## Consequences

- A fake run (scripted model writing the references) shows the whole way from plan to hidden
  tests works; it measures nothing about models and is never recorded by the command.
- One real run is noisy; the share over several runs is what to read.
- A run killed outright leaves its folder next to the person's database; the next run removes
  folders nothing was written to for two days.
- Changing a case's goal or tests changes what is measured: bump `bench_code.VERSION`, so older
  runs are not counted with newer ones.
