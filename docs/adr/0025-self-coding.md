# 0025. DESMAN changes its own code, and makes its own tools

Owner's decision (2026-12-04): DESMAN must learn, as soon as possible, to change its own code
well, so that a person can fix DESMAN from inside DESMAN (the chat), and so that DESMAN can make
itself tools and extend what it can do. This comes before L.6 and L.7 (phase SC in ROADMAP);
L.8 becomes SC.1–SC.2.

What exists: the Improvement Analyst (5.4) proposes only prompt texts (`improve.TARGETS`) and
settings; `proposals evaluate` (5.5) runs both versions in worktrees under bwrap but accepts a
diff only if it changes the targets' texts; `proposals apply|revert` (5.6) commits and reverts
by the person's command; the coding loop (L.4) and the reviewer's own tests run by code (L.5)
exist for ordinary code tasks. Missing: a task that works on DESMAN's own source, and tools that
are not written by people in `core/tools.py`.

The principles stay: a change to DESMAN or a new tool takes effect only after the person's "yes"
in a window built by code; protected files, `policy.toml`, `protected.toml` and `permissions`
are never changed by an agent (checked by code, not asked of the model); generated code runs only
in `Sandbox`; every step is journaled and reversible through git.

## 1. A task on DESMAN's own code (SC.1)

1. **Its copy.** Code exports the checkout's `HEAD` (`git archive`, no `.git`) into `repo/` of
   the task's workspace. No `.git` reaches the agent: a planted hook or config there would run
   later in the person's git. The commit exported is recorded with the task.
2. **Tools to find its way.** `search_code` (a fixed-string or regex search over the copy, results
   capped, paths and line numbers), `read_file` with a line range, `outline` (classes, functions,
   assignments of a Python file, by `ast`). The project map (the "Current State" part of
   `AGENTS.md`) becomes a knowledge-tree node that the planner may choose. All through
   `Workspace`; no new access to the person's files.
3. **Its checks.** `run_command` in the sandbox, with the project's virtual environment mounted
   read-only and `PYTHONPATH=repo/src` (as `evaluation.py` runs a worktree): `ruff`, `mypy` and
   `pytest` on the tests of the changed modules. A subtask that changes code is done only after a
   successful last run (L.4) and the reviewer's own tests (L.5).
4. **Its result is a diff**, built by code (`git diff --no-index` of the export against the
   recorded commit), never written by the model. Code refuses a diff that touches a protected
   file, `protected.toml`, `policy.toml`, a pushed migration (`db.MIGRATIONS` entries that exist
   at the base commit must stay byte for byte), files outside `src/`, `tests/`, `docs/`,
   `locales/`, or binary files. A refused diff is a failure the executor sees as feedback.
5. **The model.** Free models by default. The person may name a stronger model for such a task
   (`--model`, `--provider`, the chat's window): a paid one only by name, never on its own; a
   model admitted as master (M.3) may hold the whole goal.

## 2. Evaluation and applying (SC.2)

1. A finished task of this kind settles into a proposal of kind `code` (`core.proposals`, a new
   migration): the diff, the base commit, the task, the checks it ran.
2. `proposals evaluate N` checks a code proposal the same way, with `_check_changes` replaced by
   the rules of 1.4 for this kind. Both versions run in worktrees under bwrap: `ruff`, `mypy`, the
   **whole** `pytest`, then the benchmark. The tests that judge it are the base commit's tests
   (`tests/` of HEAD) plus the new test files of the proposal; a changed or deleted existing test
   is listed first in what the person reads (the lesson of DGM's forged logs: what judges the
   candidate is not the candidate's to change).
3. `proposals apply N` and `revert N` stay as they are (5.6): only the person's command, one git
   commit built by code, `git revert` to undo. A diff that no longer applies to HEAD is refused.

### 2a. The rules of SC.2, as built (2026-12-07)

**Where a proposal comes from.** Every command that reads proposals first settles what ended
(`improve.settle`); it also adopts each self-change task that is done and has no proposal yet:
the newest accepted result of the task that holds `desman_change` becomes a proposal of kind
`code`, `proposed` at once (no `analysing` step), with the diff, `base` (the exported commit),
`files` and `task`. Its summary is the task's goal (the person's words), never the model's. A
self-change task that failed or was cancelled leaves no proposal; one that became a proposal is
not continued (`task extend`/redo): its proposal would keep the older diff. A code proposal is never sent
to desman-global (`global propose` refuses it: the registry's protocol carries text proposals
only).

**How the proposed version is made** (`code_proposals.build`, the same for evaluate and apply),
in a fresh worktree of HEAD; any rule broken → refused, nothing recorded:

| # | Rule | Refused because |
|---|------|-----------------|
| 1 | `base` is a commit of this checkout | the diff cannot be compared with what it was made from |
| 2 | each file of `files` is the same at `base` and at HEAD (bytes, or absent in both) | it answers other versions of those files: run the task again |
| 3 | `git apply` of the diff (no hooks, no config) succeeds in the worktree | it no longer applies |
| 4 | git sees exactly `files` changed, added or removed, nothing else, none of them ignored by the checkout (`.gitignore`, `.git/info/exclude`); each is a regular file | the patch did more than it shows, or git would not commit it |
| 5 | the diff built again by code from HEAD's files and the worktree's (`selfcode._diff`) is the proposal's, to the byte (so modes, renames, binary parts cannot hide) | what would run is not what the person reads |
| 6 | SC.1's refusals hold against **HEAD's** `protected.toml` and db.py (areas, protected files, `policy.toml`, old migrations, text only, size) | the list or a migration may have grown since the task |

**What judges it** (evaluate): both versions, in worktrees of HEAD under bwrap without network,
with the Python DESMAN runs on, read-only: `ruff check`, `ruff format --check`, `mypy` (the
project's config), the **whole** `pytest` (`--continue-on-collection-errors`, failing test ids
read from its summary, compared in full), then the benchmark (`--real` as for any proposal). In
the proposed version, every existing file under `tests/` that the proposal changed or removed is
put back as HEAD has it before anything runs; the files it adds under `tests/` are moved out
while HEAD's tests run (a new `conftest.py` or module could change how they run), then its new
test modules (`test_*.py`, `*_test.py`) run in a pytest of their own. HEAD's tests failing only on
the proposed version run once more there, alone (at most 20): those that pass are shown to the
person as "passed alone", without changing the verdict (a test may fail only after others ran,
from state the change leaks; a run alone does not tell that from a flaky test). The
changed old tests are listed first when the person reads the proposal and its evaluation.

| Verdict | When |
|---------|------|
| failed | a check or the benchmark of the **current** version could not finish (timeout, no result): this machine's trouble, not the proposal's |
| worse | a check that passed on the current version fails on the proposed one; one of HEAD's tests fails that did not; fewer of HEAD's tests ran (passed or failed) than before; one of its new tests fails; a pytest run or the benchmark of the proposed version did not finish; the benchmark compares worse |
| better | not worse, and a test or check failing on the current version passes, or the benchmark compares better |
| same | otherwise |

**Applying** builds the version by the same rules (1–6) in a worktree of HEAD, without putting
tests back, stages exactly `files` (added, changed, removed) and commits as 5.6 does, then
fast-forwards. Reverting is 5.6's `git revert`, except for a proposal that added a migration:
every DESMAN command opens the database with the new code, which runs it, so the code a revert
would leave could not open the database. That revert is refused; applying a change to db.py
warns of it first. The person goes back with git and a backup.

**What it does not stop.** The proposed code runs in the same pytest as HEAD's tests (that is
what is tested), so code written to defeat the evaluation (patching pytest when imported, say)
can make it lie, as in ADR 0019's residual risk. The evaluation guards against mistakes and
careless changes; the person still reads the diff, and nothing applies without them.

## 3. From the chat (SC.3)

"Fix this in DESMAN" in the chat is a `task` turn of the self-change kind. The chat shows the
window built by code: what will be changed (in words, from the request), which model works on it
(the person may pick another), go / cancel. The retelling says what was changed, the checks and
their outcome, and offers evaluate and apply as change commands, each with its own window. The
interlocutor's manual (`manual.py`) gets a topic on this.

As built (2026-12-07): the interlocutor marks the task turn `"self_change": true`; the run
command never offers it (a typed `/run --self` starts at once, as the person typed it). The
window is a choice, Cancel by default: start with the usual models (the first one named) or with
the master module (offered when one is ready; the only start in a master session). The task is
the one `run --self` makes. After the retelling, code (not the model) tells the last outcome of
each check the work ran on its copy, and the proposal the task became with `/proposals show`,
`evaluate` and `apply`; a task that ends without a change says there is no proposal. The
manual's `proposals` topic covers it (no new topic: each topic's name costs the turn prompt).
The chat refuses a change where `check_desman` cannot run (not Linux, no bubblewrap). Code, not
on an agent's behalf (no agent has the task yet), writes the copy into a `staging-*` folder of
the workspaces root before the transaction that creates the task, which only renames it into the
new workspace (hundreds of writes would hold the database's write lock). A start killed while
exporting leaves a staging folder, swept (when an hour old) by the next change the chat
starts; one killed between the rename and the
commit leaves a workspace folder without a task (not swept: a folder is never removed by
guessing it has no task). The task's goal stays the request: it is the proposal's summary.

## 4. Tools DESMAN makes for itself (SC.4)

1. **An extension** is a folder `extensions/<name>/` next to the database: `tool.toml` (name,
   what it does for the model, the JSON schema of its arguments, `network = []` or the hosts it
   needs), `main.py`, `tests/`. Not in the repository, not in `policy.toml`.
2. **Made by a task.** A code task writes it in its workspace; the reviewer's tests (L.5) and the
   extension's own tests run in the sandbox. An agent may only propose it (`propose_tool`, like
   `suggest_model`); installing it is the person's command (`desman tools add TASK`, the chat's
   window, the page), which shows the manifest, the files and the hosts asked for. Code copies the
   files, records their SHA-256 in the database (`extensions`, append-only history) and each
   change in `operator_log`.
3. **How it runs.** The executor sees each approved extension as a tool (`ext_<name>`), behind
   one core `Tool` with its own permission (`extensions`, granted only by the person, in
   `policy.toml` for the roles that may use it). Each call runs `main.py` in `Sandbox`: arguments
   as JSON on stdin, the result on stdout (capped, marked untrusted), the task's workspace as the
   only writable folder, cleared environment, limits, journaled in `effects` like any call. Files
   whose hashes differ from the approved ones → the tool is off until approved again.
4. **Network (SC.4b), by the person's permission.** The sandbox's network is the host's, with its
   loopback services (SearXNG, the registry), so an extension never gets it directly. It gets a
   proxy run by code that lets through only the hosts the person approved for that extension, only
   public addresses (checked as `core/web.py` checks them, then connected to), with size and time
   limits, each request journaled. The window says plainly that a tool with network can send out
   what it is given.
5. `desman tools [list]|show NAME|add TASK|remove NAME|approve NAME`; catalog entries, manual,
   12 languages. Removing an extension keeps its history.
6. **As built (2026-12-08).** `propose_tool` needs the `extensions` switch too (proposing is
   offered only when the person wants tools made), and only the accepted execution's calls
   count, as with hand-over requests. An extension is `tool.toml`, one `main.py` (standard
   library) and flat `tests/*.py`; arguments are strings, integers, numbers or booleans, checked
   as a Pydantic model before each call. The sandbox gets no folder of DESMAN's: a fixed
   bootstrap (`python3 -c`) reads the approved `main.py` and the arguments from stdin, so what
   runs is exactly what was hashed, on every backend. `tools add` refuses files that changed
   since the proposal, runs the tests on a copy in the sandbox and installs only if they pass;
   `approve` runs them again. A manifest with hosts is refused until SC.4b. `policy.toml` gives
   installed extensions to a role by `extensions = true` (the executor only; code refuses them
   to any other role, like `fs_outside_access`), never by name; only extensions may be named
   `ext_*`. A running worker sees tools installed after it started at its next start.

## 5. Measure (SC.5)

L.7 (code tasks with hidden tests in `bench.py`, run by code) becomes the measure of SC.1–SC.4.
After it, the Improvement Analyst may propose code changes from real failures (E.1) through the
same path as SC.2; evaluation still decides nothing, the person applies.

## Not now

No automatic applying, ever. No change of protected files through this path (they stay with
`protected approve` after a person's commit). No extension that runs outside the sandbox. No
packages from PyPI inside the task (L.6, later): the project's own environment is enough to work
on DESMAN.

**SC.4d (2026-12-10).** The checks being "passed" was only the executor's word: a live
`self check` ended done with a failing test. Code now runs pytest on the test files the change
added or touched before the result is submitted (`Coordinator._self_tested`, through
`check_desman`, so journaled and under `shell_execution`); a failure is a failed attempt. A
change that touches no test file is not checked this way.
