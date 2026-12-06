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
   the network or the person's files (`bench_code.access`). It runs only while the person's
   `shell_execution` is on and the sandbox can run; otherwise the command refuses.
3. **Judged by code, after the task.** When a case's task stops, code runs its hidden tests
   against the files the task left, through the reviewer's sandboxed runner (ADR 0019: a
   throwaway copy, an isolated pytest, a sealed JUnit report). Like the reviewer's run, this is
   code's own check, not a tool call. No model sees the hidden tests: they are in no prompt, and
   the run happens after the work is over. A case is solved when its task is done and every
   hidden test passed in a verified run. The residual risk of ADR 0019 (code under test that
   patches pytest in process) stays.
4. **Kept by model.** `desman bench code [PROVIDER/MODEL]` runs the set on the person's models
   (or one named model), spending their quota, and appends each case to `code_checks`
   (append-only): status, tests passed and failed, and the executor's model of the task's last
   successful call. `desman stats` shows, for the newest case set and real runs, the share of
   finished cases each model solved. A case a provider's limit left unfinished is not counted.
5. **Protected.** `bench_code.py` and `bench_cli.py` are protected files: an agent cannot change
   the tests, their run or the record of it.
6. **Not in `proposals evaluate` yet.** The proposal benchmark's `Result` is part of the
   registry's protocol (G.7b checks compare it). The code set joins the evaluation of code
   proposals in SC.2, with a version of its own; until then the proposal benchmark and its
   protocol are unchanged.

## Consequences

- A fake run (scripted model writing the references) shows the whole way from plan to hidden
  tests works; it measures nothing about models and is never recorded by the command.
- One real run is noisy; the share over several runs is what to read.
- Changing a case's goal or tests changes what is measured: bump `bench_code.VERSION`, so older
  runs are not counted with newer ones.
