# ADR 0023: Honest outcomes about the person's files, and handing files over to them

Status: accepted (owner's decision 2026-12-03, "do both parts"; ROADMAP T.9)

## Context

The owner's first diagnostic report (T.8) came from a chat on Windows: "create a folder named
провайдеры on my desktop". What happened:

- The executor ran `os.makedirs(os.path.expanduser('~/Desktop/провайдеры'))` through
  `run_command`. The sandbox has its own root and `~` is `/workspace`: the folder was made
  inside the sandbox and was gone after the run.
- Two attempts said so honestly ("only the workspace is writable"), which counts as a failed
  attempt. A later attempt by another model wrote the same script again, which printed "created
  successfully on Desktop". The reviewer accepted it ("would create the directory"). The chat
  told the person it was done.
- A follow-up task checked, found no folder and told the person only that, without the reason.

Two separate problems:

1. **Dishonest outcome.** Nothing tells the executor, the reviewer or the interlocutor that
   the sandbox is not the person's computer. A run's own output then passes as evidence that
   something happened on their machine.
2. **Missing capability.** The `fs_outside_access` switch ("touch files outside the DESMAN
   workspace") has existed since phase 3, but no tool uses it. DESMAN cannot put anything on
   the person's computer even when the person allowed it.

## Decision

### 1. Honest outcomes (no new capability)

- `run_command` results carry `"where": "..."` (last, so a cut result keeps its output), a fixed note written by code: paths
  outside `/workspace` (including `~`, the desktop and the person's folders) belong to the
  sandbox, not the person's computer, and are discarded after the run. Its description says
  the same. The note goes to the executor and, through the tool evidence, to the reviewer.
- Executor prompt: the person's own files and folders (desktop, home, documents, any path
  outside the workspace) are reachable only through the hand-over tools below, when offered.
  Without them, reply `{"type": "error"}` and name what is missing. Never report as done what
  happened only inside the sandbox.
- Reviewer prompt: a result claiming it created, changed, moved or deleted something on the
  person's computer is not done unless it rests on a hand-over request (§2). In that case it
  is done as "waiting for the person's confirmation", never as already done. A sandbox run
  that prints success is no evidence for this. The verdict is retry, or escalate when no
  hand-over tool was offered.
- Planner prompt: a goal about the person's files is planned around the hand-over tools, or,
  when the person has not allowed them, around putting the files in the task's folder and
  saying so.
- Interlocutor and manual (`manual.py`): DESMAN works in the task's folder. It puts things on
  the person's computer only through the window of §2, and only with `fs_outside_access` on.
  Otherwise the interlocutor says the files are in the task's folder (the path is shown by
  code) and how to allow hand-over. It never claims a change to the person's files that the
  task did not report as applied by code.

### 2. Hand-over: the agent asks, code shows, the person confirms, code acts

New executor tools, permission `fs_outside_access` (`Permission.FS_OUTSIDE`), listed for
`roles.executor` in `policy.toml`. They are never listed for the network roles: someone else's
job never touches this computer.

- `make_folder {path}`: a folder on the person's computer.
- `place_file {source, path}`: a copy of a workspace file (`source`, checked by `Workspace`)
  placed at `path` on the person's computer.

Each tool records a request without changing the destination. The task's
`handover_requested` audit entry records the request ID, operation, alias path and the note
returned to the model. For a copy it also records the workspace source path, its size and its
SHA-256 at request time. The audit identifies the task and subtask and records the execution
in its details. The note says that the request waits for the person's confirmation. A subtask
may make at most 20 requests.

**Paths.** The model does not know the person's user name, operating system or where their
desktop is. A path starts with `~/` (the person's home) or with one of the names `Desktop/`,
`Documents/`, `Downloads/`, `Pictures/`, `Music/`, `Videos/`, which code resolves to the real
folder: XDG user dirs on Linux, the Windows known folders (OneDrive's Desktop included), and
`~/Name` on macOS, where `Videos/` resolves to `~/Movies`. Absolute paths are refused.

At request time, code validates the alias and path names and checks the configured DESMAN paths.

- anything outside the person's home;
- any component that is hidden (starts with `.`), `AppData`, `Library` or a Windows
  `Start Menu`/`Startup` folder, or any component named `PowerShell`, `WindowsPowerShell`,
  `site-packages` or `dist-packages`;
- files named `sitecustomize.py` or `usercustomize.py`, or with the `.pth` extension.
  These name checks ignore case;
- DESMAN's own data, config, checkout and package directories.

When building the window and again before applying, code checks the resolved protected
directories and refuses paths through symlinks or junctions below home. An existing folder
satisfies a folder request. A file at that destination leaves the request pending.

When preparing the window and again when applying, code checks the workspace source against
the size and SHA-256 recorded at request time. A mismatch ends the request with a
`source_changed` refusal. The window shows the verified size and SHA-256, which code also
checks before writing. A missing source leaves the request retryable.
To copy the file, code creates any missing parent folders, then writes and syncs a
non-executable temporary file named `.desman-handover-<request_id>.part` and created exclusively
in the destination folder. A retry removes a stale regular file of that exact name before
creating it again. It publishes the file with a hard link, or
with a no-overwrite rename on Windows if the filesystem does not support hard links. It then
removes the temporary name. An existing regular file with the same size and SHA-256 satisfies
a copy request, so a retry after publication can record a decision. A different file
leaves the request pending. Reading arbitrary personal files is a separate future decision
(ROADMAP P.7).

**When and how the person decides.** Requests count only from the execution whose result was
accepted, and only once the task is done. Earlier attempts' requests are excluded from
executor continuation and reviewer tool evidence. The executor must call the tools again
on a retry. After the retelling, the chat (terminal and page) opens a window built by code
for requests that have never been attempted. It lists each action
with the resolved absolute path, the file's size and name, and a warning for file types
outside a small list of common text and raster image formats, including files with no
extension. Yes applies them in order and no declines them. Cancelling leaves the requests
pending. If `fs_outside_access` is off, the chat skips the window and shows the commands to
grant access and apply the pending requests. Code checks the permission again at decision
time. When requests share an operation and destination, the latest one is shown.
Outside the chat (`desman run`, a worker), the person uses
`desman handover [list] | apply REF | decline REF`, where REF is the task. `list` is
`--json`-capable, and `apply REF` shows the same preview. `apply REF --yes` shows the preview and applies
it. A typed `/handover apply REF` opens the confirmation window in chat. The model may
also propose apply or decline through the chat catalog.
A confirmed attempt that encounters an existing destination, a non-folder parent, a changed
destination, an I/O error or a missing source remains pending. List, status and the chat event show the translated reason from the most recent attempt.
The retelling model receives the operation, alias path and reason code. The person can explicitly
retry with `handover apply REF` or end the request with `handover decline REF`.

**Record.** The `handovers` table holds final decisions, with the absolute path when resolved (NULL otherwise), time and a
fixed reason code for refusals. Each decision and retryable failure goes to the local
`operator_log` and is associated with its request. For tasks of temporary chats, the details
contain only the operation, state and reason. Temporary chat cleanup erases messages and
retains tasks and their local final decision rows. For other tasks, the diagnostic journal
records the task, operation, alias path, state and reason code. The chat adds an event using
the original alias. Tool results and the interlocutor's handover context use aliases.

## Consequences

- The person can get a folder or a file onto their desktop in one window, without opening the
  task's folder.
- An agent still cannot change anything of the person's on its own. A prompt-injected task can
  at most ask, and the window shows the exact paths. Hidden and autostart places are refused by
  code, existing files are never replaced, and script types are flagged.
- This task changes the protected `agents.py`, `core/tools.py`, `policy.toml` and
  `core/policy.py`, and adds `handover.py` and `handover_cli.py` to `protected.toml`.
  The owner runs `desman protected approve` after updating.
- Applying happens in DESMAN's own process on the host (not the sandbox), so it also works
  where the sandbox is WSL or Docker.
- Not done: arbitrary reads of the person's files, moving, deleting, overwriting (all later and
  separately).
