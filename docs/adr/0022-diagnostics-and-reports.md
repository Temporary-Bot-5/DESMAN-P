# ADR 0022: Diagnostic journal and full reports of a chat or a task

Status: accepted (owner's decisions 2026-12-02; ROADMAP T.8)

## Context

The owner tests DESMAN on their own laptop. Problems appear that are hard and slow to describe
in words. `global report TEXT [--task ID]` (G.9) sends a description, the version and a short
snapshot of one task (≤50 subtasks, last failure cause). It has no chat, no audit history,
no model calls, no tracebacks and nothing about what the program did between them. Much of that
already sits in the database (`messages`, `audit_log`, `model_calls`, `effects`,
`operator_log`), but errors shown to the person, exceptions, start-up and environment are
recorded nowhere.

The owner asked for:

1. DESMAN records what it does from the start, by code (no model involved), and the person can
   switch it off.
2. The person says "report this chat" or "report this task", and DESMAN sends everything
   relevant, enough to find and fix the bug.

Owner's decisions (2026-12-02): reports go to the registry, **only while desman-global is on**
(as `global report` today); a chat report carries the **full text** of the chat (the person sees
what leaves and confirms); Claude signs the registry release tag and updates the live registry.

## Decision

### 1. The diagnostic journal (`core/diag.py`)

- Local files only: `<data dir>/logs/diagnostics-YYYY-MM-DD.jsonl` (UTC date), directory 0700,
  files 0600. One JSON object per line: `at` (UTC ISO), `pid`, `event`, and the event's fields;
  `session` and `task` when the code knows them (a context set by the chat and the
  coordinator). The journal skips events within a temporary chat's context.
- Written by code at fixed points (below), never by a model, never sent anywhere by itself.
- **Never breaks DESMAN.** Any failure to write is swallowed silently. Appending is one `write` of one line opened with
  `O_APPEND`, so several processes (workers, the page) share the file without a lock. No
  renaming: a new day starts a new file; files older than 7 days are deleted when a process
  starts; a day's file stops growing at 5 MiB (one `cap_reached` line, then nothing that day).
- **Secrets.** Every string goes through `providers.redact_keys(text, config)` before it is
  written; the person's home directory is written as `~`. The node key, operator key, HF token
  and API keys never appear (a test plants each and greps the files).
- **Switch.** `Config.diagnostics: bool = True` (schema 16, `upgrade()` step adds it as `true`).
  On by default (the owner: "изначально"). `desman diagnostics [status]|on|off|clear`: `off`
  stops writing at once (this process; others at their next config read), `clear` deletes the
  files. The worker reads the switch each tick, including with desman-global off, and keeps
  the last good setting if the config cannot be loaded. Set by the person only (CLI, chat window, settings page), like `personalize`; each change
  in `operator_log`. The wizard says one sentence that it is on and how to turn it off.
- **What is recorded** (bounded: each string field ≤ 4000 characters, a traceback ≤ 20 000):
  - `start`: DESMAN version, git commit, Python, OS, the command path (`desman run`, `chat`,
    `worker`, `gui`), option names given (never their values, never free text).
  - `error_shown` / `warning_shown`: what `ui.error` / `ui.warn` showed the person.
  - `exception`: any exception that reaches the CLI's top, the chat loop's turn handler, the
    coordinator's step guard, a worker loop or the page server's request handler: type,
    message, traceback. CLI usage errors record only the exception type and command path
    so argument and option values cannot enter the journal through Click’s error text.
  - `chat_turn`: session, turn kind (reply | clarify | task | command | lookup | profile,
    or unknown if the turn failed before its kind was known), duration, outcome (ok | failed | cancelled); no text (the text is in `messages`).
  - `provider_error`: provider, model, failure kind, HTTP status, duration (no body, no key).
  - `sandbox_unavailable`, `sandbox_outcome` (exit status, stopped/timeout/quota), without the
    program's output.
  - `command`: a chat/page command from the catalog: name, class, confirmed or declined, outcome.
  - `config_changed`: which top-level section changed (never values).

### 2. Full reports: `desman report chat|task`

- `desman report chat [--session ID] [TEXT]` defaults to the kept chat with the most recent
  message, regardless of pins. `desman report task ID [TEXT]` selects a task. With either
  command, `--confirm SHA256` sends exactly the previewed payload, as with `global report`,
  and `--json` returns JSON. In the chat, `/report [TEXT]` and `/report chat [TEXT]` select
  the current chat, `/report chat --session ID [TEXT]` lets the person explicitly select
  a kept session, and `/report task ID [TEXT]` selects a task. A model's catalog turn can
  select the current chat or one of its tasks. Network jobs are excluded from reports.
  A temporary chat can be reported only from inside that chat, with its tasks included in
  the chat report. The chat's offer to report a malfunction (T.6zc) selects the current
  chat. The catalog has one `change` entry with `scope` = chat | task and a confirmation
  window built by code.
- Needs desman-global on and a registry address, like `global report`: otherwise the same error
  and nothing is built.
- **Contents** (`protocol.DiagnosticContent`, built by code from the database and the journal
  in one read snapshot):
  - `meta`: version, commit, Python, OS, language, DESMAN data/config schema versions, the
    description `TEXT` (optional, ≤4000), when, what was reported (chat | task, short id).
  - `config`: language, providers with a key (names and key count, never keys or
    fingerprints), local models set, permissions, settings, tuning, personalize, behaviour,
    network on/off and registry address; no API keys, no profile notes.
  - `environment`: bwrap / WSL sandbox / Docker / SearXNG availability as DESMAN already
    detects it (no new probes that take long; each probe ≤ 2 s).
  - `session` (chat scope): every message of the session in order (role, kind, text, created,
    task link), chat turns (settled / cancelled).
  - `tasks`: the reported task, or every task the session started: goal, status, priority,
    tools, created; subtasks (description, kind, status, attempts, result text ≤ 2000,
    checkpoint size), the whole `audit_log` of the task (action, actor, details), `model_calls`
    of the task (role, provider, model, status, failure, tokens, latency; no key fingerprint),
    `effects` (tool, state, arguments and result ≤ 1000 characters each), artifact names and
    sizes (no contents), `model_suggested`/`tool_refused` notes are in the audit already.
  - `operator_log` and `network_log` entries in the window.
  - `journal`: diagnostic lines in the window [start of the session or creation of the task
    − 10 minutes, now] that carry a wanted session or task ID. If the same PID logged a
    wanted ID in that window, ID-less lines may include provider errors, startup, config
    changes, journal-cap markers and type-only CLI/page usage errors. Warnings, displayed
    errors and exceptions with messages or tracebacks require a wanted ID. The journal
    is omitted when diagnostics are off.
- **Redaction and refusal.** Every string through `providers.redact_keys`; home → `~`. Then
  `_refuse_secrets` as today: if a configured key is still found, nothing is sent.
- **Size.** The content is canonical JSON compressed with zlib (level 9) and base64 in
  `DiagnosticReport.payload`; the signed body stays within `protocol.MAX_BODY` (256 KiB). The
  builder fits it: oldest journal lines first, then effects' texts, then model calls, then the
  oldest messages are dropped, and `truncated` counts say what was cut. Uncompressed content
  ≤ 4 MiB (the registry refuses more when it decompresses: no zip bomb).
- **Preview.** The window starts with the chat or task ID and its title or goal. For an
  unnamed chat, it uses the first message. This label is limited to 60 characters with
  control and formatting characters removed. The window and CLI preview show the registry,
  counts, sizes, omissions, and a warning that chat text and task results leave the computer.
  The local file (`<data dir>/reports/report-<hash12>.json`, 0600) holds the uncompressed
  content that will be sent. Declining or cancelling a window or a failed send deletes that
  window's preview file. A report of a temporary chat stays in memory. Its confirmation
  shows the same summary and does not include the full content.
  CLI previews also save a pending signed payload for
  `--confirm`. The confirmation hash binds the signed body and destination. Preview and
  pending files retained on disk are pruned after seven days when building a report.
- `protocol.DiagnosticReport`: `kind: "diagnostic"`, `version`, `commit`, `system`,
  `scope: chat | task`, `payload` (base64), `content_sha256`. Signed by the node key in the
  report domain like the other reports, 5 a day per node (existing limit per kind).
- **Registry.** Accepts the new kind, checks `payload` decodes, decompresses within 4 MiB and
  matches `content_sha256` and `DiagnosticContent`; stores it like other reports.
  `desman-registry reports --kind diagnostic`, `report show ID` prints the decompressed
  content, `--save FILE` writes it. The operator API and page show it the same way.
- `global report` stays as it is (short report without the journal).

## Consequences

- The person's chat text, task results and the program's journal reach the registry operator
  (the owner) when the person confirms a report. The window says so; nothing leaves otherwise.
- The journal is on by default and local; `diagnostics off` stops it, `clear` deletes it.
- A registry older than this ADR refuses the new kind (`malformed`): the live registry is
  updated with the release (root-signed tag, ADR 0020).
- The journal is best effort: a write may be lost (full disk, rights) without anyone noticing.
- ADR 0005 said the page server keeps no logs. Its errors and tracebacks now go to this local,
  redacted journal while diagnostics are on; still nothing is printed and nothing is sent
  without a report the person confirms.
- Sandbox events are not recorded: the `run_command` wrapper and the sandbox are protected
  files, and their outcomes already reach the task's audit and effects.
- Chat reports include the chat's own model calls (interlocutor, compaction, retelling).
- **Reports need no registration** (2026-12-02, found on the owner's laptop: `not_registered`).
  A node registers only while it lends a cloud key and runs a worker (owner's rule of
  2026-11-28), so most people could never send a report. The registry now stores a signed
  report from any key that is not revoked, registered or not; that never registers the key
  or gives it work. Keys that are not active nodes share one limit of
  `MAX_UNREGISTERED_REPORTS_PER_DAY` (200) reports a rolling day, besides each key's 5 a day
  per kind; `report_received` in the registry journal says `registered` true or false. The node
  still sends only while desman-global is on, after the person's confirmation.
  Only `bug` and `diagnostic` are taken from such keys (shared memory still needs an active
  node, `not_registered`); a full pool answers `report_pool_full`. Each stored report records
  whether its sender was an active node then (`reports.registered`, migration), so a node that
  leaves later does not eat the pool. Accepted residual: keys are free, so someone who knows
  the registry's address can fill the pool (the day's unregistered reports are then refused)
  or add up to about 50 MB a day to the append-only table; the address is not published yet
  (`DEFAULT_REGISTRY` is None). Before it is, a per-source limit or a retention rule for
  unregistered reports should follow.
