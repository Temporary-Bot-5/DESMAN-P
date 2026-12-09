# 0027. Admission to self-change: models change DESMAN's code only after a check

Status: accepted (Claude, 2026-12-09, ROADMAP SC.4c; owner's answers the same day)

## Context

`run --self` (SC.1) and the chat's self-change window (SC.3) give the work to the usual models.
Live trials on 2026-12-08/09 showed that most free models cannot change DESMAN's code: Groq's
gpt-oss-20b handed in a half-wrong diff, gpt-oss-120b looped or hit Groq's per-request limit,
Gemini was overloaded; NVIDIA's nemotron-3-ultra did the same task right (PR #230). Today the
first model in the lineup gets the work and fails, and the person must know to name a good one.
The owner (2026-12-09) chose: a check gives **admission**, the **person** admits, and the check
uses **bugs planted in DESMAN's own code**.

## Decision

1. **A fixed set of planted bugs** (`bench_self.py`, protected). Each case names one
   unprotected module of DESMAN, an exact text replacement that plants a bug (the original text
   must occur once in HEAD), a goal written like a person's report of the bug ("X does Y when
   Z; fix it and add a test"), and a hidden pytest module that fails with the bug and passes
   without it. Four cases, different modules and kinds (a wrong condition, a missing rollback or
   cleanup, an off-by-one, a wrong error). Our tests check, on the current HEAD, that every
   original text occurs once, that each hidden module passes on HEAD and fails with the bug
   planted; a refactor that breaks a case fails CI, and the case is rewritten with it.
   `VERSION` changes whenever a case does.
2. **The check** (`desman self check PROVIDER/MODEL`) works each case as a `run --self` task on a
   database of its own: the copy of HEAD gets the bug planted before the task starts (by code;
   the model is told only the goal), the named model is the only executor, the reviewer is the
   usual one. After the task, code applies the handed-in diff to a fresh planted copy and runs
   the hidden module plus the touched test files in the same sandbox as the reviewer's tests;
   no model sees the hidden tests. A case is solved when they pass and the diff passed the SC.1
   rules. Provider stops (limits, outages) make the check `unfinished`, never `failed`. Outcomes
   are kept append-only in `self_checks` (model, version, outcome, cases). It needs
   shell_execution and the sandbox, like `bench code`.
3. **Pass**: 3 of the 4 cases solved, no case unjudged.
4. **Admission is the person's** (`desman self admit|revoke MODEL`, `desman self [list]`; the
   chat gets catalog windows like `master`). `admit` needs the model's latest check on the
   current `VERSION` to be a pass. Kept in `config.json` (`self_change.admitted|revoked`, schema
   18); agents never write it, like `permissions`.
5. **Effect**: a self-change subtask's executor uses only admitted models (the role's lineup
   filtered to them; the master module too). None admitted → the task is refused with the hint to
   check and admit one. A model the person names for the run (`--provider/--model`, or the chat
   window's choice) is the person's decision for that run and is used even if not admitted; the
   window says so. Other tasks are unchanged.

## Consequences

- Self-change work goes to models that showed they can do it; the cost is a check of four
  tasks per model (free quota; minutes to tens of minutes).
- The planted cases follow the code: refactors may need a case rewritten (CI says which).
- A model passing the check can still fail a real change: the reviewer, the SC.1 rules, SC.2's
  evaluation and the person's apply stay as they are.
- Steps: SC.4c-1 `bench_self.py` + `self check` + `self_checks` (+ `stats`); SC.4c-2 config,
  `admit|revoke|list`, the gate in routing and the chat window, manual, 12 languages.
