# AGENTS.md - Guidance for coding agents (Claude Code, Codex) on DESMAN(P)

`CLAUDE.md` is a symlink to this file: Claude Code and Codex read the same rules.

## Two agents, one repository

**Claude Code plans and reviews; Codex writes the code; Devin reviews the PR.**

- One flow: a branch per ROADMAP task (`task/<id>-<name>`), one PR into `master`. Never
  commit to `master` directly.
- Claude Code reads the task, decides the design (ADR when needed) and writes Codex a brief:
  files, contracts, tests, the rules of this file that matter. It runs Codex itself
  (`codex exec -C <checkout>`), reads the diff, runs the checks below and sends fixes back.
  Codex works only on the branch it was given and does not push, open or merge PRs.
- After a push: wait for Devin Review, read every finding, fix the real ones (through Codex),
  re-check. Claude Code then merges the PR itself (the owner allowed it, 2026-11-04): only with
  the local checks green (ruff, format, mypy normal and `--platform win32`, the full pytest; see
  below) and Devin's review present and handled, never before Devin has posted.
- CI (GitHub Actions: Python 3.11–3.13 and Windows) runs only before a release — a `v*` tag —
  or by hand (`gh workflow run ci.yml --ref BRANCH`), not on every PR (owner, 2026-11-07). Run
  it by hand when a change touches platform code (paths, processes, signals, files, encodings):
  Windows is tested nowhere else.
  It tells the owner what was merged and what they must do after (e.g.
  `desman protected approve`).

Claude Code and Codex do not remember each other's sessions. They talk
through `HANDOFF.md` in the project root (not in git, so it survives branch switches; from a
worktree use the main checkout's copy). Read it at the start of every session, claim your
area there before working, and update it (state, claim removed, one log line) before you stop.
Uncommitted changes that `HANDOFF.md` does not explain are someone else's: leave them alone
and ask the owner. The rules of the file are at its top.

## Project Context

DESMAN(P) is a **prototype** for a decentralized, fault-tolerant, self-evolving network of small AI agents.

- `PROJECT_PLAN.md` — full specification (authoritative on goals and principles)
- `ROADMAP.md` — ordered task chain; work proceeds one task (≈ one PR) at a time. Tick the box when a task is done.
- `docs/adr/` — architecture decisions. Read `0001-core-rewrite.md` before touching the core.

**Key constraints:**
- Zero budget by default - free-tier LLM APIs (local models via Ollama/llama.cpp are an optional
  extra). Paid providers (`providers.PAID`) exist but are never chosen automatically: only by
  name (`--provider`), never add one to `PREFERENCE`
- Every provider is unreliable and rate-limited
- Must handle intermittent execution (sessions stop/start)
- Human control is mandatory - no silent self-modification
- Accessible to non-developers: after configuration, bare `desman` becomes a chat (ROADMAP
  phase C, after phase 3). Requests become ordinary tasks; changes to DESMAN itself asked in
  the chat take effect only after the human confirms them in a field rendered by code. An
  explicit `/COMMAND` (or `!COMMAND`) typed by the person runs immediately, like the CLI.

## Architecture Principles (from PROJECT_PLAN.md)

1. **Durable state first** - SQLite persistence for all tasks, subtasks, artifacts, logs
2. **Resumability** - Every nontrivial task = checkpoints; crash → resume from last valid checkpoint
3. **Fault tolerance** - Detect stale tasks via leases/timeouts; reassign safely; avoid duplicate side effects
4. **Prioritization/preemption** - Explicit priority levels; critical tasks interrupt lower-priority work
5. **Minimal agent communication** - Structured task records only; no free-form agent chat
6. **Human control** - Human = final authority; no silent rewrites of security rules/permissions/evaluation
7. **Controlled self-evolution** - Propose → test in isolation → compare → record → approve → apply; all reversible via git
8. **Budget awareness** - Degrade gracefully; pause when quotas exhausted

## Current State

The old core was removed (still in git history at `3d10a5e`). The module map — what each file
of `src/desman/` does — is in `docs/architecture.md`: read it before looking for where something
lives, and update it in the same commit when a module is added, removed or changes its job.

Database: `~/.local/share/desman/desman.db`, task workspaces in `workspaces/` next to it
(override the directory with `DESMAN_DATA_DIR`). Never touch files on an agent's behalf except
through `Workspace`, and let executors act only through tool calls (`Work.tools`): a new
capability is a new `Tool` with the permission it needs, never a direct call in an agent.
Confirmed handovers (ADR 0023, `handover.py`) can create folders and new files on the person's
computer only after the person confirms the window. They never replace anything.
Tools DESMAN makes for itself (ADR 0025 §4, `extensions.py`) are only proposed by agents;
the person installs them, and they run only in `Sandbox` with their approved hashes.
A commit that changes a file listed in `src/desman/protected.toml` updates its hash there
(`tests/test_protected.py` prints the line); agents never touch that list or its approvals. Every tool call is journaled (`core/effects.py`); a tool safe to run twice declares `repeatable`. Generated code runs only through `Sandbox` (the `run_command` tool), never with `subprocess` directly.
The chat's start of a change to DESMAN's own code (ADR 0025 §3) is code's, before any agent has
the task: it exports the copy into a `staging-*` folder of the workspaces root and renames it into
the new workspace inside the transaction that creates the task.
For L.5 (ADR 0019), `runs.py` creates and removes its own disposable scratch directory under the
workspaces root, separate from the agent's workspace. It writes the copied files and the
reviewer's tests through `Workspace`, runs the tests through the same Sandbox, and records
their source and outcome in `review_tests` notes committed with the verdict or failure. A
verified pass allows acceptance. Test call failures retry execution. Stopped runs, full
workspaces and ambiguous outcomes retry review within its transient budget. Missing executor
imports can skip tests when their top-level names are on the curated PyPI list. Required sandbox
outages and low disk space pause review without spending attempts. Program output in review
context is untrusted. Deliberate tampering by code that shares the review sandbox is still
possible. Never edit a migration in `db.MIGRATIONS` once it has been pushed to any branch; append a new one (with a
backfill if needed) and test upgrading a database built with the previous migrations. Keep the `subtasks.status` CHECK in
sync with `SubtaskStatus` (a test enforces it). All status changes go through `Store._apply()` (state-machine check, CAS,
audit in one place) — public entry points are `claim()`, `transition()`, `record_failure()`,
`submit()`, `cancel_task()` and the housekeeping methods. Never `UPDATE subtasks SET status`
anywhere else; `claim()` is the one other writer. Give each audit entry a meaningful `action`;
record events that change no status (e.g. discarded work) with `Store.note()`. Contracts crossing a boundary (executor /
reviewer results, provider data) are Pydantic models validated where they enter.

The core is rebuilt following `ROADMAP.md` phase by phase (0–3, then C — chat, then 4–5, then
G — desman-global). Do not jump ahead of the current phase (no chat, multiple workers, routing,
preemption, self-improvement or network features before their phase).

## Configuration

- Single source: `config.json` via `ConfigManager` (`language`, `api_keys`, `settings`,
  `permissions`, `personalize`, `behaviour`, `tuning`, `network`), opened with `open_config()`. It lives in the project folder (git-ignored,
  0600); an installed package without one uses `~/.config/desman/config.json`. Override the
  directory with `DESMAN_CONFIG_DIR`.
- No `.env`. Do not add a second configuration path.
- The file is the `Config` model; a schema change bumps `schema_version` and adds a step to
  `upgrade()`. A file that does not load is a `ConfigError`, never "unconfigured".
- Never print or log an API key; show it through `providers.mask()`.
- `permissions` are set by the human only (`desman config`, `desman permissions`, or a chat
  request the human confirms in the window). Agents must never write them; they are the
  upper bound of the tool policy (`src/desman/policy.toml`, which is code: changed by people
  through git, never by an agent). `network` (desman-global) likewise: set by the human only,
  off by default; anything that talks to the registry gets its address from `net.registry()`; the one
  exception is operator mode (ADR 0016), which uses `net.operator_registry()` and only while
  the person has installed an operator key. Registry discovery (`net/catalog.py`, T.6zd) is
  the other one: it fetches the root-signed catalog and probes the listed registries'
  `/healthz` only when the person asks (`global registries`, joining in the wizard, CLI or
  Settings), and sends nothing else to them.
- A new CLI command also gets an entry in `commands.CATALOG` (a test requires it); the chat
  calls the same body function as the CLI, never the CLI itself.
- A change that alters what DESMAN does for the person also updates the topic of
  `src/desman/manual.py` that describes it, in the same commit (the interlocutor answers from it).
- Subcommands must stay non-interactive; only bare `desman` (the chat, from phase C), `desman config`, `config reset`
  (confirmation, `--yes` skips it), `inbox` in a terminal, and `keys add` (the hidden key;
  `--stdin` for scripts) may
  prompt. `docker install --yes` and `sandbox setup --wsl --yes` run the system's
  installers attached to the terminal (Windows may ask for administrator rights), so
  their own questions (sudo's password, Windows' UAC, winget/Homebrew) reach the person
  (ADR 0013); without `--yes` it only prints the plan. A key is never accepted as a
  command-line argument.

## Code Style & Conventions (ADR 0001)

- Python 3.11+ (dev on 3.12), type hints everywhere, `mypy --strict`
- **Synchronous** code. No asyncio/anyio. Concurrency later = separate worker processes.
- Storage: stdlib `sqlite3`, explicit SQL, numbered migrations, WAL + busy_timeout
- Pydantic v2 for all contracts (specs, LLM responses, review verdicts)
- Click for CLI; all human-facing output and prompts through `ui.py` (rich, one theme).
  Prompts must keep working without a terminal (numbered fallback) so tests can drive them.
  `--json` output stays plain `json.dumps`.
- Every human-facing string goes through `i18n.t()` / `tn()` with a literal English text, and
  gets a translation in every catalog in `locales/` (12 languages; a plural needs each of the
  language's forms; `tests/test_i18n.py` lists what is missing). Not
  translated: `--json` output, audit entries and reasons stored in the DB, prompts to models,
  messages raised in `core/`.
- `httpx` for LLM calls (OpenAI-compatible protocol), no `openai` SDK
- Ruff for lint/format, pytest for tests
- Keep dependencies minimal: adding one needs a reason (ADR if non-trivial)

## Testing Requirements

- Every task in ROADMAP lands with tests
- Tests never touch the real config (autouse fixture sets `DESMAN_CONFIG_DIR`) or real LLM APIs
  (HTTP goes through `httpx.MockTransport`)
- Time in tests is `conftest.FakeClock` (pass `clock.sleep` to anything that waits); no real sleeps
  except in lock-contention tests, the subprocess crash and reassignment tests (`tests/test_crash.py`, `tests/test_reassign.py`, `tests/test_gui_workers.py`) and the
  real sandbox runs (`tests/test_sandbox.py` and the reviewer's test runs in
  `tests/test_coordinator_review_tests.py` and the code tasks' hidden tests in
  `tests/test_bench_code.py`, skipped without bubblewrap except in CI, and
  `tests/test_sandbox_wasi.py`, skipped without wasmtime or the pinned files, and
  `tests/test_sandbox_wsl.py`, skipped unless Windows has the desman-sandbox distribution)
- LLM behaviour is tested through a scripted fake provider (ROADMAP 1.8)
- Fault test: kill executor mid-task → verify resume from checkpoint
- Fault injection (`tests/faults.py`, ROADMAP 4.6): seeded simulation of several workers with
  crashes, hangs and provider failures, then invariants; a failing seed replays with
  `DESMAN_FAULT_SEED=N pytest tests/test_faults.py`. A change to the coordinator or the store
  is worth a longer hunt: `DESMAN_FAULT_SEEDS=500`
- Idempotency test: re-run same subtask → no duplicate side effects

## What NOT To Do

- ❌ Don't add Kubernetes, p2p, message brokers, blockchain
- ❌ Don't let agents modify their own permissions/safety/evaluation (a chat request is applied
  only after the human's confirmation in a field built by code, never on the model's word)
- ❌ Don't let an API key reach a model, the chat history, or the logs
- ❌ Don't run generated code with broad system access
- ❌ Don't implement silent self-modification
- ❌ Don't assume free API quotas are stable
- ❌ Don't build complex UI before CLI is stable
- ❌ Don't create hundreds of agents - start with 1 planner, 1 executor, 1 reviewer, 1 coordinator
  (plus 1 interlocutor for the chat in phase C)

## Commands for Development

```bash
# Setup
uv venv -p python3.12 .venv && uv pip install -e ".[dev]"
pre-commit install

# Checks (before every merge; CI runs the same before a release)
ruff check .
ruff format --check .
mypy
pytest
```
