# Architecture — module map

What each module of `src/desman/` does, in one or two lines. Rules for working on the code are in
`AGENTS.md`; decisions in `docs/adr/`. Update this map in the same commit that adds, removes or
changes the job of a module.

## Modules


```
src/desman/
├── cli.py         # Click entry point: `desman` (banner, then the chat), `config`, `help`,
│                  #   `init-db`, and the task
│                  #   commands `run`, `resume`, `status`, `list`, `audit` (--json, exit codes),
│                  #   operator decisions `inbox`, `retry`, `accept`, `fail`, `cancel`; `stats`;
│                  #   `worker`: every task's subtasks until stopped (N at once on one database)
│                  #   `proposals`: what the Improvement Analyst proposed (5.4)
├── actions.py     # Bodies of the task commands (data functions + printers), shared by the CLI
│                  #   and the chat's catalog; problems are click.ClickException
├── commands.py    # The chat's catalog of every CLI command (a test checks both ways): about
│                  #   for the model, Args (Pydantic, extra forbidden), class per call (read |
│                  #   change → Proposal shown in a window | input → hidden field / wizard);
│                  #   config_changes() for the operator's journal
├── delegation.py  # Delegation by code: whether a master may (size of the files), and whether
│                  #   a part's result is accepted (quotes, required fields)
├── agents.py      # LLM executor/reviewer behind `desman run`: retry/escalate need feedback,
│                  #   `{"type": "error"}` = can't do it (never accepted, see coordinator)
│                  #   executor calls tools via `{"tool_calls": [...]}` (≤8 rounds per ordinary attempt)
│                  #   a master may delegate parts to the cluster before resuming its work
├── planner.py     # Goal → subtask graph by the model (Plan, ≤8 nodes, DAG, each tagged with its
│                  #   Kind); template on failure; decomposer(): splits a subtask whose retries
│                  #   failed (2–4 parts, untagged ones keep the subtask's kind)
├── config.py      # Config model (schema_version, several keys per provider), ConfigManager
├── config_cli.py  # `config` (wizard), `config show|reset`, `keys list|add|remove|import|check`,
│                  #   `language [CODE]`, `permissions [--grant|--revoke]`, `personalize [on|off]`,
│                  #   `behaviour [--length|--tone|--style|--custom|--reset]`, `usage`; bodies as
│                  #   functions the chat's catalog calls too
├── models_cli.py  # `models show|add MODEL`: a Hugging Face GGUF model for a local server
├── protected_cli.py # `protected show [--diff]|approve [--note]`: bodies shared with the chat
├── nodes_cli.py   # `nodes [list]|show PATH|add PATH|change PATH|remove PATH` (K.4): the person's
│                  #   own knowledge-tree nodes; add/change need personalisation on; bodies
│                  #   shared with the chat (an agent's proposal → the window) and the page
├── improve.py     # Improvement Analyst (5.4): an ordinary task without tools reads failures,
│                  #   names TARGETS (planner prompts in plain constants; never a protected file)
│                  #   with new texts, code builds the diff; or SETTINGS (`Config.tuning`),
│                  #   checked against what it was shown. Applies nothing (applying.py)
├── bench.py       # The benchmark (5.5): fixed goals planned and worked to the end on a DB of
│                  #   its own, no tools; `python -m desman.bench` reports a Result; compare()
│                  #   says which run went better. Protected, like evaluation.py
├── bench_code.py  # Code tasks with hidden tests (L.7, ADR 0026): six goals asking for one
│                  #   Python file, worked with tools on a DB of its own; code runs each case's
│                  #   hidden pytest module after the task (the reviewer's sandboxed runner),
│                  #   no model sees it; Keeper keeps judged cases in `code_checks`, shares()
│                  #   reads the share solved by model for `stats`. Protected
├── bench_cli.py   # `bench code [PROVIDER/MODEL]`: runs bench_code on the person's models
│                  #   (shell_execution + sandbox required), keeps it for `stats`
├── bench_self.py  # SC.4c-1 (ADR 0027): bugs planted in a copy of HEAD (bench_self.toml, left
│                  #   out of the copy), worked by one named executor as a self-change task, judged
│                  #   by hidden tests; outcomes in `self_checks`. Protected, like the .toml
├── automaton.py   # automaton mode: settles the inbox itself (retry x2, then fail), starts queued
│                  #   goals and a periodic scouting self-task; `desman worker --automaton` calls it when idle
├── self_cli.py    # `self check PROVIDER/MODEL`: runs bench_self on a DB of its own, keeps the
│                  #   check for `stats`. Protected
├── evaluation.py  # `proposals evaluate`: current version and proposed one (diff + settings)
│                  #   in git worktrees of HEAD, each run as its own process under bwrap
│                  #   (`Sandbox.program`, S.3: no home, checkout or real DB; real mode: net +
│                  #   a config with only usable keys; no bwrap → nothing evaluated); the diff
│                  #   checked to change only the targets' texts; recorded once in `evaluations`
├── global_cli.py  # `global [status]|join [--registry]|leave|donate P|undonate P|quota P`
│                  #   (G.3): consent to desman-global, the node key, modules lent with daily
│                  #   quotas (`providers.can_donate`: local always, free cloud only if
│                  #   `donatable`, paid never); each change in `network_log`; only `leave`
│                  #   talks to the registry (says goodbye while still on)
├── master_cli.py # `master [list]|check MODEL|admit MODEL|revoke MODEL` (M.3): benchmark checks
│                  #   and the person’s decisions on which models may serve as masters
├── tuning_cli.py  # `tuning`: the model each role asks first, the limits of the workflow
│                  #   (`runs.TUNING_DEFAULTS` when unset); set by the person only
├── proposals_cli.py # `proposals [list]|show N|evaluate N [--real]|apply N|revert N` (and
│                  #   `analyze` in cli.py)
├── selfcode.py    # Tasks on DESMAN's own code (SC.1, ADR 0025): `run --self` (or the chat's
│                  #   self_change task turn, SC.3) exports HEAD into
│                  #   repo/ of the task (no .git), search_code / outline / check_desman (ruff,
│                  #   mypy, pytest under bwrap) for those tasks only; on hand-in code builds the
│                  #   diff and refuses protected files, policy.toml, old migrations, other
│                  #   areas, binaries. Applies nothing. Protected
├── extensions.py  # Tools DESMAN made for itself (SC.4, ADR 0025 §4): a task's propose_tool
│                  #   (extensions switch) records a folder (tool.toml, main.py, tests/) by
│                  #   SHA-256; the person installs it into extensions/ next to the DB after its
│                  #   tests pass in the sandbox (`extensions` table, append-only); ext_NAME runs
│                  #   the approved main.py in the sandbox (code + args on stdin), off when a file
│                  #   changes. Protected
├── tools_cli.py   # `tools [list]|show NAME|add TASK [--name]|approve NAME|remove NAME` (--yes
│                  #   acts); bodies shared with the chat's window. Protected
├── code_proposals.py # A done `run --self` task → proposal of kind code (SC.2, ADR 0025 §2a);
│                  #   builds the proposed version in a worktree of HEAD (git apply, then the
│                  #   rules 1–6 checked); evaluates it: ruff, format, mypy, whole pytest (HEAD's
│                  #   old tests put back) and the benchmark on both versions under bwrap.
│                  #   Protected
├── applying.py    # `proposals apply|revert` (5.6): only the person's command; the diff becomes a
│                  #   git commit built by code in a worktree (as evaluation builds it), then the
│                  #   checkout fast-forwarded; settings into `tuning`; revert = `git revert` the
│                  #   same way. Also installs/reverts root-signed releases (`global update`).
│                  #   Recorded in `applications` (in turn). Protected
├── searxng.py     # Local Docker search component: setup/status/start/stop/remove (ADR 0011)
├── local_models.py # their bodies (look up, size vs free memory, plan, fetch, use), shared by
│                  #   the CLI, the wizard and the chat's catalog
├── wizard.py      # setup wizard (language, provider menu loop, permissions, personalisation
│                  #   consent, how the interlocutor talks, desman-global last)
├── providers.py   # known model providers (cloud; local: Ollama, llama.cpp, ready once
│                  #   their model is set), readiness, key masking, key-file parsing
├── ui.py          # rich output + prompts (arrow menus in a terminal, numbered otherwise);
│                  #   the chat's line (prompt_toolkit: `/` lists the chat's commands, Tab)
├── i18n.py        # t()/tn(): messages, command help and Click's own text in the configured
│                  #   language (ADR 0002); catalogs in locales/ (ru, zh, es, pt, de, fr, ja,
│                  #   ko, pl, tr, uk, hi)
├── info.py        # Banner / project info
├── chat.py        # The chat of bare `desman`: a new session (`-c` continues the last one,
│                  #   `-t` a temporary chat, erased when it ends); /help, /new,
│                  #   /sessions, /rename, /compact, /profile, /delete, /clear, /context, /exit; each message gets the interlocutor's turn; a task turn
│                  #   runs a task of the session while the chat waits, then it is retold; a
│                  #   command turn goes through the catalog: the window and the person's "yes"
│                  #   are code's, the result goes back as an event, changes to operator_log
│                  #   A self_change task turn (SC.3) gets its own window (commit, usual models
│                  #   or master module) and, after the retelling, code names its checks and
│                  #   the code proposal it became
├── interlocutor.py # The interlocutor: Turn (reply | clarify | task | command), no tools;
│                  #   retell() a task's outcome; the catalog is in its prompt. Prompts
│                  #   "Chat turn", "Retell task". Talks as `Config.behaviour` says (always);
│                  #   with `Config.personalize` it also sees the profile and any turn may edit
│                  #   it (`profile`: add | change | forget, ≤3), the chat applies and shows them
│                  #   A `lookup` turn first (≤3 nodes of the knowledge tree; a section → one more) → asked again with their texts
├── manual.py      # The interlocutor's manual (C.10): a short English text per topic of what
│                  #   DESMAN does now (never plans); its prompt lists only the topics. A test
│                  #   checks the commands it names and the size of each topic
├── knowledge.py   # The knowledge tree (ADR 0009, K.1): release nodes built at run time from
│                  #   the catalog (Commands/GROUP), the manual and the repository's docs split by
│                  #   `##` (PROJECT_PLAN, ROADMAP, ADRs marked `plan`); contents() = the table a
│                  #   model chooses from, within its budget; texts never in it. K.3: the
│                  #   planner names ≤3 nodes of task_tree() (no Commands/) per subtask
│                  #   (`SubtaskSpec.knowledge`, audit `context_chosen`), the executor gets
│                  #   their texts in its budget (never a desman-global job), `read_node` tool
├── compaction.py  # A history over the interlocutor's budget: older messages summarised by an
│                  #   ordinary task without tools (`runs.summarizer`), kept as a `summary`
│                  #   message that `covers` them; failed → they fall out of view, with a note
├── diagnostics_cli.py # Local journal status, switch and clear (ADR 0022)
├── diag_report.py # Collect, redact and fit full chat and task reports for preview
├── report_cli.py # Preview and confirm diagnostic reports
├── runs.py        # A run put together from the config (models: a lineup per role, the
│                  #   executor's per subtask Kind, each model
│                  #   paced, backed off, cached; executor access, web tools, coordinator),
│                  #   shared by `run`/`resume`/`worker` and the chat
├── task_files.py  # A task's files for the chat (through Workspace): listed with their folder
│                  #   by code after a retelling, given to the retelling to copy from, copied
│                  #   into a later task of the same chat (`NewTask.files_from` → from-REF/)
├── live.py        # Live progress of a chat task: subtask bar, a line per module (role, calls,
│                  #   tokens, limits left, state); redrawn on coordinator steps and calls
└── core/
    ├── diag.py    # Local, redacted diagnostic journal (ADR 0022)
    ├── states.py  # Subtask state machine: statuses, who may take which edge, transition()
    ├── scheduler.py # Urgency = priority aged by the wait in its queue (`queued_at`), up to
    │              #   CRITICAL − 1; claim and reviews follow it across every task (4.3)
    ├── retry.py   # Failure kinds and retry policy (escalate to human, never give up silently);
    │              #   Strategy per attempt number (feedback, rephrase, other model, decompose →
    │              #   combine), audited as attempt_started; Store.decompose() makes the parts
    ├── db.py      # sqlite3 connection, transactions, append-only migrations
    ├── models.py  # TaskSpec/SubtaskSpec (validated DAG; retry budgets and `Tools` kept with
                   #   the task: `none` = no tools for whoever runs it), Subtask, Priority,
                   #   Kind (text | code | analysis: picks the executor's model)
                   #   `runs_code`: done only through a successful run_command (coordinator
                   #   checks; without the tool → needs_human at once; never split)
    ├── store.py   # Store: create_task, claim (atomic, lease token), transition (CAS + audit),
                   #        record_failure (the task's own retry policy, `TaskSpec.retry`,
                   #        applied atomically; no caller brings one), reserve_review
                   #        heartbeat/checkpoint, preempt (critical work takes over, 4.4),
                   #        recover_expired, resume_due, sweep,
                   #        submit, task_status, cancel_task, failure propagation
                   #        extend (ADR 0010: a continuation appends subtasks after the done ones)
    ├── context.py # What an executor sees: inputs, checkpoint, accepted dependency results
                   #   fitted to a token budget, feedback on the previous attempt
    ├── sessions.py # Chat sessions and messages (append-only: role, text, kind
    │              #   message | summary | event, task link); a session starts with its first message
    │              #   history(): the latest summary and the messages after those it covers
    │              #   a session may be named; deleted = out of the lists, messages kept
    │              #   temporary (C.11): never listed, erase()d when its chat ends, sweep()
    │              #   after a crash; the database refuses to erase any other session
    ├── netlog.py  # network_log: what desman-global did (joined, left, lent, quota); keys by
    │              #   fingerprint, never a secret; append-only
    ├── operator.py # operator_log: what the person did outside tasks (chat commands confirmed
    │              #   or declined, keys by fingerprint, permissions); append-only
    ├── nodes.py   # The person's nodes of the knowledge tree (K.4): path, about, text ≤6000,
    │              #   author (person | interlocutor | task → untrusted); changed and erased in
    │              #   place, each change in operator_log by node number; ≤100 nodes
    │              #   Personal/Profile holds the profile's notes: only the person writes it as a
    │              #   node, and only as notes (`check_profile`)
    ├── profile.py # User's profile (C.7): short notes for the interlocutor (≤20, ≤200 chars),
    │              #   changed and erased in place (personal data); each change in operator_log
    │              #   by note number, never the text; `Config.personalize` off → unseen, unkept
    │              #   K.5: the lines of the node Personal/Profile (number = line, `was` = text seen)
    ├── owner.py   # Lease owner "host:pid"; owner_is_gone() lets resume take a killed run's
                   #   leases at once (only when certain)
    ├── report.py  # TaskReport/SubtaskReport read models for status/list (one snapshot)
    │              #   InboxWatch: what came to wait for the person (worker, chat; 5.1)
    ├── stats.py   # `desman stats` (5.2): outcomes, first tries, retries, verdicts, failures,
    │              #   attempts by strategy, calls/tokens by role and model; read only
    ├── audit.py   # Task history as AuditEntry list; check_history() replays it to prove
                   #   every status change was recorded (D7)
    ├── calls.py   # model_calls log (per provider/key usage, limits seen); `desman usage`;
    │              #   calls.for_(Purpose) attributes calls (role, task/subtask or session)
    ├── workspace.py   # Per-task directory + path guard: all agent file access goes through
    │                  #   Workspace (no absolute paths, `..`, symlinks; atomic writes)
    ├── tools.py   # Tool registry: Tool (args schema, Permission), Registry, built-in file
    │              #   tools; Toolbox per subtask (only allowed tools, lease guard, audit);
    │              #   suggest_model: an agent only suggests a HF model (audit `model_suggested`,
    │              #   shown by `status` and the chat; the person runs `models add`)
    ├── policy.py  # Access = role's tools in `src/desman/policy.toml` ∩ human's `permissions`;
    │              #   refusals audited (tool_refused), admin calls marked elevated
    ├── proposals.py # The analyst's proposals: analysing → proposed | nothing | unusable, settled
    │              #   once, never changed; the failures and plan fallbacks an analysis reads;
    │              #   their evaluations (append-only)
    ├── protected.py # Protected files (5.3): `src/desman/protected.toml` lists them with SHA-256;
    │              #   approved snapshots in the DB; a change nobody approved blocks every run
    │              #   (`runs.guard`) until `desman protected approve`; a new DB takes the release
    ├── effects.py # Call journal (D6): intent → run → result per tool call; a rerun of an
    │              #   interrupted execution replays results (from its checkpoint) instead of acting
    ├── web.py     # web_search and web_fetch: GET only, public addresses only (checked, then
    │              #   connected to), text only, limits, web_cache; results marked untrusted
    ├── search.py  # Search engines: open sources (Wikipedia, Stack Overflow, arXiv, GitHub; no
    │              #   key), the human's SearXNG, Tavily. Official APIs only, never pages for people
    ├── sandbox.py # Generated code runs only under bwrap: no network, only /usr (read-only) and
    │              #   the workspace, cleared env, rlimits, timeout; unavailable → nothing runs
    │              #   workspace quota measured after each run (watched under bwrap and WSL; ADR 0018)
    ├── seccomp.py # The bwrap sandbox's system-call filter: classic BPF written here (deny list,
    │              #   other ABIs killed, x32 refused), x86-64 and aarch64 numbers. Protected
    └── coordinator.py # Loop driving one task (`run`) or every task (`work`, a worker);
                       #   executor/reviewer are pluggable callables; a review is reserved first
                       #   (`Store.reserve_review`), so two workers never pay for one verdict
                       #   an executor's step (heartbeat, tool call) yields to waiting critical
                       #   work (`PreemptedError`), which runs at once; the dropped one resumes
└── llm/
    ├── base.py    # Provider interface: Request/Completion, ProviderError subclasses carry a
                   #   FailureKind (the coordinator maps them; agents just let them propagate)
    ├── fake.py    # FakeLLM: scripted steps (replies, garbage, timeouts, 429, quota, 5xx, 4xx),
                   #   routes by prompt, JSON scripts, seeded chaos. All model tests use it.
    ├── openai_compat.py # HTTP client for every cloud provider: typed errors, key rotation,
                   #   CallRecord per attempt (hashes and key fingerprint, never the key)
    ├── structured.py # complete_json(): JSON from a reply, validated by a Pydantic schema,
                   #   one repair request showing the model its errors, then StructuredOutputError
    ├── cache.py   # Cached: accepted replies by exact request (response_cache, 7 days);
                   #   complete_json() accepts, garbage is never kept; --no-cache skips it
    ├── catalog.py # Models per provider (default first): context, strict JSON, strengths
                   #   (code, text, analysis), free-tier rpm; need(): what each role asks (the
                   #   executor: what its subtask's Kind asks); `master`: qualified to hold a
                   #   whole goal (ADR 0015, `run --master`): starting list; admitted/revoked in Config.master
    ├── router.py  # lineup(): a role's models, best first (need, JSON, PREFERENCE, catalog);
                   #   --provider narrows it, --model pins one; other_lineup() for "other model"
                   #   Fallback: a call moves to the next model on a limit, outage, refused key,
                   #   too small a context (not on the model's own failure, nor a slow one)
                   #   Backoff: quick blips (5xx, drops, limits ≤10 s) retried before they cost an
                   #   attempt; slow failures never (a lease is not renewed while waiting)
    ├── limiter.py # Token bucket per provider/model in the DB (rate_buckets), limits a provider
                   #   reported kept as blocked_until: shared by workers, outlives restarts;
                   #   Local: a local server paced by the machine (one request at a time, a
                   #   file lock; not while the load is high; left alone after no answer)
    ├── check.py   # `desman keys check`: is a key accepted, limits reported, catalog models the
                   #   provider does not list; a local server: running, serves its model;
                   #   spends no tokens
    └── hub.py     # Hugging Face: parse author/model[:quant], inspect (GGUF files, size,
                   #   gated), check_access, free RAM/video memory, Ollama's pull; HF_TOKEN
                   #   goes to huggingface.co only. Downloads nothing unless the person said yes
└── net/           # desman-global, the node's side (ADR 0004); never runs while it is off
    │              #   (except catalog.py: registry discovery the person asked for)
    ├── __init__.py # registry(config): the registry's address, None while it is off — the
    │              #   one way to it; DEFAULT_REGISTRY (None until the owner's registry runs)
    ├── sign.py    # Ed25519: node.key (0600, shown by fingerprint only), canonical JSON, Signed
    │              #   Record; Trust.receive(): schema, signer, signature, scope, term, replay;
    │              #   root → operator (assignment) → record; revocations; Refused(Reason).
    │              #   Protected
    ├── request.py # Signed requests to the registry: method, path, body hash, time, nonce by the
    │              #   node key; verify_request() refuses forged, stale, replayed. Protected
    ├── protocol.py # Paths and bodies node ↔ registry (Pydantic): capabilities lent (provider,
    │              #   model, key fingerprint, quotas), never a key
    ├── node.py    # The node in the network (G.5): `Node.poll()` between a worker's steps —
    │              #   register with what is lent, heartbeat, trust list checked by `Trust`;
    │              #   config re-read before each contact; backoff; revoked → silent;
    │              #   `tell_left` for `global leave`; all in `network_log`. G.6b: asks for a
    │              #   job only while idle, checks it, extends its lease, hands in the record
    ├── updates.py # Receives root-signed releases; rechecks signatures before manual installation
    ├── jobs.py    # A job lent (G.6b) as a task of origin `network` (`network_work`): LOW,
    │              #   after and preempted by the person's own work; worked by the crew
    │              #   (`runs.network_crew`: lent models within `Quota`, `network_*` roles);
    │              #   a recheck replays the other node's result for review; `ending()` → a
    │              #   signed result/verdict; seen record ids kept (`Seen`); never in the inbox
    └── root.pub   # The root's public key (its private half: the owner's server). Protected
└── registry/      # desman-registry (G.4), the owner's server; reads no config.json, keeps no key
    ├── store.py   # Its own SQLite and migrations (core.db helpers): nodes, root-signed records
    │              #   handed out, nonces, registry_log (append-only)
    ├── server.py  # Registry.handle() (tests: MockTransport) behind ThreadingHTTPServer on
    │              #   127.0.0.1; every request verified first, refusals journaled
    ├── work.py    # Jobs (G.6): an operator's `task` record lent with a lease and token
    │              #   (claim | extend | hand-in), done, then rechecked by another owner's node;
    │              #   rejected, failed or leases lost → the operator's inbox (`job settle`)
    ├── clusters.py # Clusters (ADR 0006, T.4b): cluster tasks; appointments the registry signs
    │              #   itself with appointer.key (3 free nodes, one may lead); the operator polls
    │              #   (`/v1/clusters/mine`, renewed past half its 30 min) and hands in plan, jobs,
    │              #   result; lost → replaced; given up / result → `inbox`, `cluster settle`
    ├── admin.py   # assign / revoke signed by root.key (checked against root.pub and as a node
    │              #   would), backup (SQLite backup API); job add / settle, owner
    └── cli.py     # `desman-registry serve|backup|assign|revoke|nodes|log|job|jobs|inbox|owner`
                   #   ($DESMAN_REGISTRY_DIR, $DESMAN_REGISTRY_LANGUAGE); docs/registry-deploy.md
```

## Smaller modules

Modules not drawn in the tree above (the first line of each one's docstring).

- `__main__.py` — Entry point for DESMAN(P) CLI.
- `_searxng_service.py` — Entry point executed by the SearXNG virtual environment.
- `cli_args.py` — Click arguments that accept trailing prose.
- `core/atomic.py` — Atomic file replacement and bounded retries for Windows sharing violations.
- `core/choices.py` — The person's replaceable choices for one task or chat; changes are journaled atomically.
- `core/filelock.py` — Exclusive process locks on an open descriptor; unlock before closing it.
- `core/holds.py` — Operator-owned module exclusions and the task pauses owned by a stop (ADR 0008).
- `core/wasi_runner.py` — Trusted child process for executing a single Wasmtime store.
- `core/webguard.py` — What `web_fetch` may open (ROADMAP S.1): the web must not become a way out for the task's data.
- `docker_cli.py` — Inspect Docker and plan or perform installation with the operator's consent.
- `documents.py` — Split long task inputs into exact slices and build the work that reads them.
- `gui/app.py` — Run the page dispatcher, session runners and supervised task workers.
- `gui/front.py` — Thread-safe browser events and synchronous input for the front in ADR 0005.
- `gui/markdown.py` — A chat reply's Markdown as escaped HTML (no raw HTML, images or anchors; links shown as text + address).
- `gui/module_view.py` — One safe card per section/source/model, with short work references (ADR 0008).
- `gui/panels.py` — Read-only panel snapshots; no application authority is held by the HTTP thread.
- `gui/runners.py` — Session-owned synchronous turns, dispatched independently of the browser input loop.
- `gui/settings.py` — Read-only settings data and translation of human fields into existing command bodies.
- `gui/shortcuts.py` — Non-interactive launch shortcuts; no server or configuration access.
- `gui/workers.py` — Page-owned worker processes; supervision never uses the chat's connection.
- `handover.py` — Requests to copy a workspace file or create a folder after the person confirms.
- `handover_cli.py` — List and decide hand-overs through the CLI and the chat.
- `llm/tool_calls.py` — Tool-call contracts and normalization, without tool runtime dependencies.
- `llm/waiting.py` — Bounded provider waits for model calls made without a task lease.
- `messenger_cli.py` — Messenger command bodies shared with the chat catalog (G.10a).
- `modules_cli.py` — Scoped module choices, with plain data functions shared by the CLI and page.
- `net/checks.py` — Independent fake proposal benchmarks (G.7b), checked before running and durably signed.
- `net/cluster.py` — Node-side cluster supervision: all continuation state comes from signed registry records.
- `net/messenger.py` — One-shot signed messenger calls; no message can cause an action (G.10a).
- `net/operator_records.py` — Build signed operator records on the machine that holds the private key.
- `net/seal.py` — Authenticated end-to-end messenger envelopes; no storage or network access.
- `net/search_lend.py` — Execute borrowed searches within the lender's local UTC daily quota.
- `operator_cli.py` — Operator commands shared by the terminal and command catalog.
- `prompting.py` — Time supplied to models, using the caller's clock when available.
- `quotes.py` — Check quoted fragments against the text they were copied from.
- `registry/checks.py` — Independent proposal checks (G.7b): leases, signed hand-ins and operator-visible results.
- `registry/messenger.py` — Human correspondence, inside the route's single write transaction (G.10a).
- `registry/moderation.py` — Operator decisions about correspondence; signed locally, never sent as trust records.
- `registry/operators.py` — Read-only activity reports for the registry's root owner.
- `registry/releases.py` — Operator decisions and root-signed releases (ADR 0004 decision 8; ROADMAP G.7c).
- `registry/update.py` — Release-tag updates for the owner's registry, with schema consent and rollback.
- `result_prose.py` — Pure prose selection shared by executor final answers and human rendering.
- `sandbox_cli.py` — Inspect and prepare the sandbox used to run generated code.
- `search_cli.py` — Commands for the local search component.
- `searxng_native.py` — Pinned native SearXNG install and local service lifecycle.
- `settings_actions.py` — Config-independent contracts for human settings fields (also imported by registry UI).
- `stdio.py` — UTF-8 text streams for Windows commands and piped keys.
- `thread_output.py` — Scoped stdout/stderr routing without changing another thread's destination.
- `tuning_limits.py` — Numeric workflow bounds shared by config and the config-independent network protocol.
- `uninstall_cli.py` — Hand an installer-owned installation back to its uninstaller after exit.
