# ADR 0019: The reviewer's own tests decide whether code is accepted

Status: accepted (Claude, 2026-11-27, ROADMAP L.5; the owner reviews it with PR #189)

## Context

A live probe (2026-11-19) accepted a `calc.py` whose fifteen tests, written by the executor,
all passed, although four plain inputs broke it: a trailing space, `2^-1`, `(-8)^0.5` (a complex
result) and `10^1000` (an overflow traceback). The reviewer accepted on the executor's tests and
its own reading. L.5 asks that code is accepted only on the result of a run, not on a model's
word.

Until now generated code ran only as the executor's `run_command` tool call: journaled
(`core/effects.py`), in the task's workspace, under the role's policy and the person's
permissions. The reviewer has no tools.

## Decision

1. **The reviewer writes tests, code runs them.** For a subtask that must run code
   (`runs_code`), or a code or master subtask (ADR 0015) that wrote a .py file or produced Python with a top-level function or class,
   the reviewer's accept must carry a
   pytest module (validated: parses, has collectable tests, ≤20 000 chars). The coordinator, not
   the model, runs it and decides.
2. **Same sandbox, a throwaway copy.** The run goes through the `Sandbox` the `run_command` tool
   uses, with the same limits, only while the task grants tools and the person's
   `shell_execution` is on. It runs in a copy of the workspace made by `runs.py` under the
   workspaces root (files written through `Workspace`), so the tests cannot change what the
   person gets; the copy is removed after the run and stale copies are swept. Each copy limit is the
   greater of the sandbox quota and the initial workspace usage, plus room for reviewer
   files. Python from non-.py outputs and from Python or untagged result fences is copied into
   named Python modules in the review copy. The reviewer gets the import names and their origins.
   pytest is started isolated (`-I -B`, its own ini, no `conftest.py`, no `addopts`), and results come from a
   JUnit report cross-checked with pytest's summary. The runner receives a fresh HMAC key
   over stdin, detaches stdin before loading pytest, and seals the exit status and exact JUnit
   bytes after the JUnit session-finish hook writes the report. The host requires exactly one
   seal line in retained stdout and verifies it against the report and exit status. The seal
   shows that the report the host reads was present at pytest's session end in a run that
   reached it. Rewriting the report, summary and exit status outside pytest is refused. Code
   under test that patches pytest, the runner or builtins in process can still make tests
   appear to pass. The owner accepted this residual risk on 2026-12-02. Seal lines are stripped
   from the output shown to the reviewer and operator.
3. **Not a tool call.** The run is code's own check, recorded as a `review_tests` note
   (counts, the reviewer's module, a bounded output tail, the attempt), not in the call journal:
   the note and the verdict or failure commit together. An interrupted review runs it again. This
   is the one exception to "generated code runs only through the `run_command` tool"; AGENTS.md says so.
4. **One decision table.**
   - A. A verified pass → accept.
   - B. A test failure or an import or setup error in the executor's own file → back to the executor.
     A timeout is attributed to the executor after four consecutive complete faulthandler
     dumps spanning at least 15 seconds show the same reviewer test function or collection
     frame, with the innermost workspace frame in a copied executor file in every dump.
     The runner starts dumping stacks every five seconds before importing pytest. It
     disables pytest's faulthandler plugin so an earlier failure cannot cancel the watchdog.
     If termination cuts off the final dump, the four-dump window ends at the preceding
     dump. Timeout feedback keeps up to 2,000 characters from the last complete dump
     alongside pytest output.
     An executor import that hangs can therefore go back to the executor. A run the produced
     code kills (a segfault or abort: the runner's faulthandler prints the stack, no report is
     written) goes back the same way.
   - C. Ambiguous results (reviewer collection or setup errors, zero tests, missing reports,
     other timeouts, stopped runs and full workspaces) → back to the reviewer, who fixes its
     test or names the executor's defect. If a script reads its command line or input when
     imported and fails with an input-related exception, the reviewer is asked to run it with
     subprocess, including when a test imports the script in its body. For `SystemExit`,
     `EOFError` and pytest's stdin capture error at import time, the whole file is checked
     for argument or input reads so a usage check can exit on a separate line. For
     `IndexError` and `ValueError`, the read must appear on the failing line. A
     `runpy` frame means the reviewer ran the file as a script, so ordinary error
     attribution applies. When the reviewer's own subprocess call cannot start a
     process, the reviewer is asked to use `runpy.run_path` with patched arguments and
     input. Genuine failures in the same run still go back to the executor.
   - D. Tests that cannot run (permissions, sandbox unavailable, missing package, copy over
     quota) → the model's verdict stands with the reason recorded. Required runs (`runs_code`)
     go to the person. A missing import counts as a package only when its top-level name is
     on the curated common PyPI import list.
   - Low disk space pauses every qualifying review, including when copying fails. Reviews
     skip the model call while free space remains below the recorded threshold. An unavailable
     sandbox also pauses required reviews. After ten consecutive outage pauses, a continuing
     outage goes to the person with the current cause and the duration of the current run of that kind
     in whole minutes (at least one). Each gap between pauses, including the gap to escalation,
     contributes at most twice the retry interval. A non-outage test note or any
     verdict resets the count for that execution attempt.

## Consequences

- A correct program can still be sent back by a wrong reviewer test; the prompt limits tests to
  stated behaviour, and the next reviewer sees its previous tests and their output.
- The watchdog samples the stack every five seconds. If the run changes frames after the
  final sample, attribution may still point to work that finished before termination.
  Parametrized cases can share the same reviewer function and line and executor file and line,
  so four such samples can be attributed as one hang.
- An import-time `SystemExit` in a file that reads argv under a `__main__` guard can send the
  tests back to the reviewer once.
- The copy is read from the live workspace without a lock: a sibling subtask running at the
  same time may be changing a file being copied (as it already could during the executor's
  own runs).
- The seal verifies that the report the host reads was present at pytest's session end in a run
  that reached it. The host refuses a rewrite of the report, summary and exit status from
  outside pytest. Code under test that patches pytest, the runner or builtins in process can
  still make tests appear to pass. The owner accepted this residual risk on 2026-12-02.
- Under the WebAssembly sandbox (WASI) faulthandler cannot run (no threads), so a run that hits
  the time limit there always goes back to the reviewer, never to the executor; a standard
  module the sandbox lacks (e.g. `_sqlite3` under WASI) means the tests cannot run (row D).
- Python only: other languages are tested only when they must run (`runs_code`), by starting
  the program from a test.
- Packages beyond the standard library arrive with L.6.
