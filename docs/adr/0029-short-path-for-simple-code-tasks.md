# 0029. A short path for a simple code task: code checks, not a reviewer with tests

Status: rejected (2026-12-20), code removed. The check almost never fired (it wanted pytest's
`N passed`, executors test with plain scripts or `unittest`), it trusted the journal instead of
re-running tests, and skipping the reviewer goes against the stricter review of PR #259.

## Context

The log analysis of 2026-12-17 (`model_calls` in `~/desman-compare`, six code tasks, one master):
about 11 executor calls per task at ~5.9k prompt tokens each (history is resent every round), and
a reviewer *with tests* (`review_tests_enabled`, `needs_review_tests`, ADR 0025 for the idea)
whose answer is 8-13k completion tokens and 60-110 s. For a one-file task whose executor already
wrote and ran its own tests, that review judges what code can already tell: did the tests the
executor ran exit 0, and is the file the one asked for. The result report also repeats the whole
file (~1400 tokens). Aider solves the same tasks in ~6k tokens in total.

## Decision

1. **What is "simple".** Decided by code from features of the subtask, never by a model:
   `kind` is CODE, no network origin, no `self_base`, the executor wrote at most one source file
   (plus its tests), and the subtask's acceptance criteria name no behaviour outside that file.
   Anything else takes the path of today. One predicate, `is_short_path(subtask, ...)`, next to
   `needs_review_tests` in `core/coordinator.py`, so a reader finds both in one place.
2. **Acceptance by code.** On the short path the coordinator runs the tests the executor wrote,
   through `Sandbox` (as `_review_test_skip` already does for the reviewer's tests), and reads the
   exit code. Exit 0 and at least one test collected: accept, with no reviewer call. Anything
   else: the ordinary reviewer path runs, so a failing or empty test run is never accepted on the
   short path and costs one extra call at most.
3. **A short report.** On the short path the executor's final report names the files and the test
   result; it does not repeat file contents. The text lives in the instructions as a whole
   block chosen by the predicate, not as a reworded rule (`prompt-rule-texts-fragile`, PR #222:
   rewording lost conditions).
4. **No re-read.** After a successful `write_file`, the executor is not told to read the file
   back; the tool result already says it was written. Reading stays available.
5. **A flag, off first.** `short_path` is an ordinary setting of the coordinator, default off
   until measured. Humans set it; no agent does (CLAUDE.md: permissions and safety are not for
   agents to change). Turning it on by default is a separate change after point 6.
6. **Measured, not believed (ADR 0028, point 8).** 3 runs x 6 `bench code` cases against the
   MB.6 baseline (master alone: ~64 executor calls, ~380k prompt tokens per 6 cases). Kept only
   if executor+reviewer tokens fall and the share solved does not. If it does not fall, the code
   is removed, not left behind a flag.

## What does not change

Permissions, the sandbox (the tests run in it, not through `subprocess`), the workspace guard,
the call journal (the test run is a journaled call, `repeatable`), protected files, human
confirmation of changes to DESMAN, the roles. The reviewer stays for everything code cannot
check, and for any short-path run that fails the check.

## Consequences

- A simple task saves the reviewer-with-tests call (the largest single call) and some executor
  rounds; a hard one pays at most one extra sandbox run.
- Risk: the executor writes weak tests and they pass. The reviewer-with-tests (MB.7) wrote its
  own tests for that reason. Mitigation: the predicate excludes tasks whose criteria go beyond
  the one file, and point 6 compares the share solved on hidden tests (`bench code`), which are
  not the executor's. If the share falls, the short path is dropped.
- Steps: (a) predicate + tests on FakeLLM; (b) code acceptance + fallback to the reviewer;
  (c) short-report block and no re-read; (d) measurement with new keys; (e) default on or removal.

## Implementation note (2026-12-18, audit + /code-review of PR #254)

Step (b) landed (`effects.short_path_passed`, `Coordinator(short_path=...)`) with two gaps against
the Decision above. Fix them before step (d), or the measurement means nothing:

- **Not wired (point 5).** Nothing in `src/` passes `short_path=True`: no config key, no CLI flag.
  Only `tests/test_short_path.py` turns it on. Humans have no way to set it yet.
- **Journal trusted, not re-run (point 2).** Acceptance reads the journaled `run_command` output
  for `N passed` and exit 0. The journal keeps no arguments, so `echo "3 passed"` or a test that
  never imports the written file passes. Point 2 says the coordinator runs the tests itself
  through `Sandbox`; do that (as `_review_test_skip` does) and require a collected test.
- The predicate lives in `core/effects.py`, which is not in `protected.toml`; the call site is.
  Move `short_path_passed` into a protected file or protect `effects.py` before the flag is on.
