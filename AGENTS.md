# AGENTS.md - Guidance for coding agents on DESMAN(P)

`CLAUDE.md` is a symlink to this file. This is the short version, loaded with every session;
the full text of each rule is in `docs/dev/agent-rules.md` — read its section before changing that
area (workflow, core/store, workspaces/sandbox/tools, config/network, CLI, tests).

## Workflow

- A branch per ROADMAP task (`task/<id>-<name>`), one PR into `master`; never commit to
  `master`. Merge only with the local checks green (ruff, format, mypy normal and
  `--platform win32`, full pytest) and the PR's review handled (now `/code-review`; Devin and
  Codex are no longer available). Tell the owner what was merged and what they must do after
  (e.g. `desman protected approve`).
- CI (3.11–3.13 + Windows) runs only on a `v*` tag or by hand
  (`gh workflow run ci.yml --ref BRANCH`); run it by hand when platform code changes.
- `HANDOFF.md` (project root, not in git): read at session start, claim your area, update
  state + one log line before stopping. Unexplained uncommitted changes are someone else's.

## Project

DESMAN(P): prototype of a decentralized, fault-tolerant, self-evolving network of small AI
agents. Spec: `PROJECT_PLAN.md`; task chain: `ROADMAP.md` (tick done tasks; never jump ahead
of the current phase); decisions: `docs/adr/` (`0001-core-rewrite.md` before the core);
module map: `docs/architecture.md` (update it when a module is added/removed/changes job).

Zero budget: free-tier APIs; paid providers only by name (`--provider`), never in `PREFERENCE`.
Providers are unreliable. Sessions stop/start. Human control is mandatory: no silent
self-modification; chat changes to DESMAN apply only after a confirmation field built by code.

## Hard rules (details: docs/dev/agent-rules.md)

- Files only through `Workspace`; agents act only via tool calls; a new capability = a new
  `Tool` with its permission. Generated code only through `Sandbox`, never `subprocess`.
  Every tool call is journaled; one safe to run twice declares `repeatable`.
- A commit changing a file in `src/desman/protected.toml` updates its hash there; agents never
  touch that list or its approvals.
- Never edit a pushed migration in `db.MIGRATIONS`; append one (+ backfill, upgrade test).
  All status changes through `Store._apply()` (via `claim()`, `transition()`, ...); keep the
  `subtasks.status` CHECK in sync with `SubtaskStatus`. Pydantic models at every boundary.
- Config: only `config.json` via `ConfigManager`/`open_config()`; no `.env`, no second path;
  schema change bumps `schema_version` + `upgrade()`. `permissions` and `network` are set by the
  human only. Never print/log an API key (`providers.mask()`); never let one reach a model.
- New CLI command → `commands.CATALOG` entry; behaviour change → its `manual.py` topic.
  Subcommands stay non-interactive (exceptions listed in docs/dev/agent-rules.md).
- Every human-facing string via `i18n.t()`/`tn()` + all 12 catalogs in `locales/`.

## Style

Python 3.11+, type hints, `mypy --strict`; synchronous (no asyncio); stdlib `sqlite3` with
explicit SQL; Pydantic v2; Click; human output via `ui.py` (prompts work without a terminal;
`--json` is plain `json.dumps`); `httpx` (no `openai` SDK); ruff; minimal dependencies.

## Tests

Every task lands with tests. No real config (autouse `DESMAN_CONFIG_DIR`), no real LLM APIs
(`httpx.MockTransport`), time via `conftest.FakeClock` (real sleeps only where listed in
docs/dev/agent-rules.md). Core/store changes: `DESMAN_FAULT_SEEDS=500 pytest tests/test_faults.py`.

Not allowed: Kubernetes/p2p/brokers/blockchain, agents changing their own permissions/safety/
evaluation, generated code with broad system access, more agents than the planned roles.

```bash
ruff check . && ruff format --check . && mypy && mypy --platform win32 && pytest -q
```
