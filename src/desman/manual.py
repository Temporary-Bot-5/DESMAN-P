"""The interlocutor's manual of DESMAN (ROADMAP C.10): what it may tell the person about how
DESMAN works, so that it never has to make it up. G.7b describes independent fake proposal checks.

Short texts for the model, in English like every prompt, one per topic. The interlocutor's
prompt lists only the topics, a line each (small models have little context); the topics are
nodes of the knowledge tree (`desman.knowledge`, ADR 0009), which a `lookup` turn opens
(`desman.interlocutor`).

The manual says only what DESMAN does now: never plans (those are in ROADMAP.md, written for
developers). A change of code that changes what a topic says changes the topic in the same
commit. A test checks it against the code: every command it names (written `/COMMAND` in
backticks, with its options and upper-case placeholders for arguments) is in the CLI and the
catalog, every chat command (`/...`) is the chat's, and each topic fits
`TOPIC_CHARS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from desman import messenger_cli

TOPIC_CHARS: Final = 1600
"""The longest a topic's text may be: the few a lookup opens have to fit a small model's context."""


@dataclass(frozen=True)
class Topic:
    name: str
    about: str
    """What it is about, in the line the interlocutor's prompt lists it with."""
    text: str


_TOPICS = (
    Topic(
        "page",
        "the browser page, panels, settings, problem reports and desktop shortcuts",
        "`/gui` opens this chat in the browser. New tabs need the latest address in the launch terminal. A temporary chat is erased and the page starts a fresh chat. Chats answer independently; tasks run in background workers. Results and provider pauses arrive in their own chats; others show unread marks. Workers wait for a model and restart after protected changes are approved. Settings → Concurrent page chat turns (1–8, default 4) caps answers; others wait FIFO with a position. Input cards wait in their own chat. While answering, a line names DESMAN's step and model; an empty line's send button stops it. Stop drops late replies and hides stopped inputs from the model; the transcript marks them. Replies render Markdown; messages have a copy button. Pending turns recover once at page startup. /clear hides earlier messages on screen; the model and /context still see them. Page catalog commands open General Terminal, which saves their output. Sidebar marks answering, queued, waits for you and unread. Background workers (1–8, default 3) applies on next page start. The right column has Tasks and Modules. Its footer confirms bulk actions: Delete all tasks hides finished unpinned tasks, keeping history; Stop all modules pauses unfinished unpinned tasks. Pin tasks to protect them. Paused tasks have Continue. Module cards show roles, model, source, usage, chats and tasks; edit them in Settings → Roles. Report a problem shows the payload for confirmation. `/gui shortcut` creates Windows/Linux shortcuts to start DESMAN. `/interface MODE` (gui) makes the page the default.",
    ),
    Topic(
        "tasks",
        "how work is planned, run and checked; the states of tasks and subtasks",
        "Planner: 1 subtask for simple work, up to 8 for tools/dependencies; template fallback. Simple code changes and tests share one subtask. Executors work; reviewers check. Dependencies form a DAG. Stopped work resumes from checkpoints with `/resume TASK`; done work is kept. `/worker` works across unfinished tasks. The page queues tasks for its worker pool and retells results once in their chats. States: pending (dependencies), ready, running, review, done, paused (temporary limit), needs_human, failed, blocked, cancelled. `/run GOAL` and `/status TASK` show full text answers (data inside) and file folders; status --json includes the full result, files and folder. `/list` shows visible tasks (with --subtasks, --all: hidden too). `/status TASK`, `/audit TASK` and `/stats` retain access to history. `/task pin TASK` and `/task unpin TASK` control a task's pin and its modules' pin. `/task hide TASK` hides finished work only; `/task hide --finished` hides finished unpinned ones; nothing is erased. `/task pause TASK` pauses unfinished work; `/task pause --all` pauses unfinished unpinned tasks. Paused tasks are not scheduled; running executors yield at their next step, keeping checkpoints and replaying recorded effects on resume. `/resume TASK` clears the operator pause and continues. `/task extend TASK GOAL` and `/task redo SUBTASK NOTE` add subtasks starting from its result; done work stays. Retellings may propose these (window first). Subtasks get ≤3 knowledge nodes (see status). "
        "Status shows the latest review test outcome and attempt. Audit keeps the source and output tail.",
    ),
    Topic(
        "master",
        "the whole goal given to one strong model (master module), not split",
        "`/run --master GOAL` gives the whole goal to one qualified model, with up to "
        "24 tool rounds per attempt by default (8–48 with `/tuning --master-rounds N`). In chat, ask for one agent or type /master on "
        "to enable master mode for this session until the chat ends. The master "
        "delegates to free modules (web work, or over 5 files or 80 KB; costs a round), resumes with "
        "their results (a long one from a file); code checks asked quotes and fields, a part "
        "gets two tries, then a master's. If the master keeps failing, its work may be split for the cluster (unless it must run code or already delegated). Long attached "
        "documents are read in parts by the cluster. Qualified models: those the catalog "
        "marks (now NVIDIA Nemotron 3 Ultra, Gemini 3.8 Flash, Mistral Medium, Cohere Command "
        "A), or a local model with at least 32768 tokens of "
        "context named with `/tuning --model ROLE=PROVIDER/MODEL` (ROLE master). "
        "`/master list` shows checks. `/master check PROVIDER/MODEL` spends "
        "quota at default workflow limits and says passed, failed or unfinished. "
        "`/master admit PROVIDER/MODEL` needs a passing default-limit check. "
        "`/master revoke PROVIDER/MODEL` excludes even a catalog model. An admitted local "
        "model needs no tuning preference. All need enough context and no per-request cap. "
        "Before a chat task that runs code or uses a master, protected files are checked; "
        "the prompt shows title and goal. "
        "Access warnings follow confirmation. "
        "A ready master is required; extend and redo otherwise use the cluster with a warning. "
        "`/stats` compares the person’s master and cluster tasks.",
    ),
    Topic(
        "files",
        "where a task's files are, giving them to a later task, running code",
        "Tools use workspaces/TASK beside the DB. Chat lists files and folder, skips repeated text and treats it as untrusted. Chat and run/status show "
        "UTF-8 text (≤2 files, each ≤40 lines/4000 chars). Chat follow-ups copy to from-TASK/. Originals stay. Retries and resumes reuse tool results. "
        "Retries see work files and rewrite stale demos.\n"
        "Code execution needs run_command, shell_execution (`/permissions`) and a sandbox. "
        "When the planner or `/run --runs-code` requires execution, the last run must "
        "exit 0. Unavailable runs need a person. "
        "Code defaults to 16 tool rounds per subtask (8–48 via `/tuning --code-rounds N`). "
        "edit_file replaces exact fragments. Runs show exit codes and output tails. Results hold prose plus files. Review checks sources, dates, language "
        "(names/translations allowed) and coverage. Cite sources and gaps for partial live data. Split parts keep the request's language and feed honest partial findings into the combine step. Use snippets or other official sources for blocked pages. "
        "Review needs a verified pass in an offline copy. Failed tests and executor hangs retry execution. Import-time script input, stops, quota and ambiguity retry review. "
        "Low disk or required sandbox outages pause review for 60s. Ongoing outages escalate with cause and duration after ten consecutive pauses of either kind. Blocked required tests go to the person. Network jobs skip tests. Copy quotas include tests. Missing PyPI packages can block tests.\n"
        "The interlocutor itself does nothing: only DESMAN's own messages tell what was done. "
        "Retellings copy task code in your latest message’s language.",
    ),
    Topic(
        "attachments",
        "giving a task your own text files from the CLI, terminal chat or page",
        "Use `/run --file PATH GOAL` (repeat --file for more), /file PATH in "
        "terminal chat, or the paperclip in the page's chat. /file lists pending files and "
        "/file clear drops them; the page can remove each attachment. The next task in that "
        "chat gets them in input/ in its workspace. Up to 10 files, 2 MB each and 10 MB "
        "together. Text formats include TXT, Markdown, CSV, JSON and source code. PDF and DOCX "
        "are unsupported. The planner sees the paths and character counts. Workers read the "
        "files as task material with read_file. Code reads long files in parts and does the "
        "same for long linked pages on direct reading requests with web access. For tasks proposed by "
        "the interlocutor, DESMAN prefetches only URLs the person wrote in that chat. "
        "When confirmation is required, the prompt lists the URLs to fetch before starting. "
        "DESMAN schedules notes for each part, then combines them. Saved web sources are omitted "
        "from task output files. Code checks quotations in recognized marks against the evidence.",
    ),
    Topic(
        "retries",
        "after a failed attempt; what waits for the person",
        "A rejected or unusable attempt is retried differently: with the "
        "reviewer's feedback, then with the instructions reworded, then with another model, "
        "then the subtask is split into 2-4 smaller parts whose results are combined. By "
        "default a subtask gets 5 attempts and 5 interruptions (network errors, crashes); "
        "tuning may change both. A provider's limit costs no attempt: the subtask is "
        "paused until the limit resets. Run/resume, chat and planning wait ≤15 min when every model is limited; "
        "after longer task pauses, use `/resume TASK` or `/worker` when the limit resets. A failure retrying cannot help (a refused key, a "
        "denied permission) goes to the person at once. Sandboxed Python review tests verify sealed reports, even for code blocks.\n"
        "DESMAN never gives up by itself: when the attempts run out the subtask waits for the "
        "person (needs_human). `/inbox` lists what waits, with the reason, and lets the person pick a subtask and decide; `/inbox --list` only lists. The person "
        "decides: `/retry SUBTASK` sends it back to work with fresh attempts (a note becomes a "
        "hint to the next attempt), `/accept SUBTASK` takes it as it is, `/fail SUBTASK` (optional --note) gives "
        "up on it (what depends on it is blocked), `/cancel TASK` stops the whole task. A "
        "failed subtask can still be sent back with retry. A step of a chat's task that comes "
        "to wait is told in that chat at once, even while the rest runs; the page shows a field "
        "under that chat (answer, Retry, Accept, Fail); an answer in words becomes retry with it "
        "as the note. Confirm decisions; retry/accept resumes with models, else shows a resume hint.",
    ),
    Topic(
        "providers",
        "models, API keys, free tiers, limits and local models",
        "Longer requests give models more time to answer. DESMAN uses configured providers. "
        "Auto chooses free tiers. To use a paid provider, choose its model and key for a role under Models and keys for roles in `/config`. Quotas change "
        "and providers may fail.\n"
        "Auto spreads work over fitting free models. Repeated transient failures move models behind healthy ones for 15 minutes, until a success. "
        "Choosing a model for a role pins it first. Limits, outages, refused keys and small contexts move "
        "a call to the next model. Chat notes name the answering model and skipped reasons. Keys rotate. Limits "
        "are shared across workers and restarts; run, chat and planning wait up to 15 minutes for limits (see retries), without spending attempts. "
        "Choose the model and key asked first per role with `/tuning` or `/config`. "
        "The selected key goes first.\n"
        "For one task (reviewer, decomposer, text, code, analysis) use `/modules set ROLE --task REF --model PROVIDER/MODEL`; "
        "for one chat (interlocutor only) use `/modules set ROLE --session ID --key PROVIDER:KEY`. "
        "Auto inherits the role again. "
        "`/modules` shows active tasks; `/modules clear --task REF` resets choices.\n"
        "See localmodels for downloads.\n"
        "Enter keys in a hidden field (`/keys add PROVIDER`). DESMAN never shows a key in full. "
        "The full key is in config.json in the project folder or on the provider’s site. "
        "Inspect with `/keys list`, `/keys check` "
        "(NVIDIA uses a one-token completion) and `/usage` (ends with totals). "
        "Account/model access refusals last 24h; usage shows reasons. Keys check clears refusals for accepted keys. "
        "Token windows are shared.",
    ),
    Topic(
        "modules",
        "module cards, stopping, removal and restoration",
        "Modules lists source/model pairs for local tasks and recent chats, including interlocutors, "
        "and a separate DESMAN-Global section with lent modules; shared modules have a card in each. Each card shows short work titles. "
        "Stop pauses unfinished tasks served by that module; chat turns queue. Continue resumes only "
        "tasks paused by that stop once all overlapping stops are lifted. Removed modules are skipped, including explicit preferences; "
        "the next model answers, or work waits without spending attempts when no module remains. "
        "Explicit model choices in Change or Settings → Roles restore replaced sources in scope; paused sources stay stopped. "
        "Use `/modules stop SOURCE MODEL`, `/modules continue SOURCE MODEL`, "
        "`/modules remove SOURCE MODEL`, `/modules restore SOURCE MODEL`: default all "
        "work, optionally --task REF, --chat ID or --network. SOURCE is a key fingerprint, ollama "
        "or llamacpp; MODEL is provider/model. CLI is immediate; chat proposals need confirmation. "
        "Page buttons of cloud modules act at once; a local module's Pause, Resume, Replace and a "
        "Change to or from a local model ask first (size vs free memory; text may leave the "
        "computer); replacing the last lent module asks too. A task's ✕ hides it at once, "
        "retaining history. Removing a network module preserves donation and consent; "
        "no active lent module suspends registry contacts until one becomes available again. "
        "The JSON shape of `/modules` remains the task/role list; the page aggregates modules.",
    ),
    Topic(
        "automaton",
        "unattended worker",
        "Terminal only: desman worker --automaton retries a subtask that waits for the person "
        "up to 4 times, each time telling why the last try got stuck, then fails it; starts goals of --queue FILE and, every --scout-hours, a "
        "self-change task, at most --max-starts (10) per run; --max-tokens N stops it after N "
        "tokens. Nothing applies itself; permissions and protected files stay the person's.",
    ),
    Topic(
        "localmodels",
        "Ollama models: downloads, removal and memory",
        "Auto uses configured local models last; chosen Ollama models go first, with fallback if removed. "
        "`/models show MODEL` checks a Hugging Face model's size; `/models add MODEL` "
        "downloads it after confirmation. Settings lists installed Ollama and HF GGUF models. Remove one installed model there or with `/models remove NAME`; confirmation shows size, saved choices stay, and missing references are reported. Ollama context starts at 16384, capped by the model maximum and reduced for free memory after weights and KV cache, down to 8192. Calls still run if memory is insufficient; fallback notes warn. OLLAMA_CONTEXT overrides it. llama.cpp keeps its server context. Agents only suggest models.\n",
    ),
    Topic(
        "handover",
        "putting a task's files or folders on the person's computer",
        "Tasks normally work in their own folder. With fs_outside_access on, make_folder and "
        "place_file can request a folder or a copy of a workspace file on your computer. "
        "A sandbox run cannot do that. A step that only asks for folders needs no run or review. After an accepted task, the chat shows a window with "
        "each destination and warnings for programs and scripts. The requests wait for your "
        "confirmation. Use `/handover list`, `/handover apply TASK` or `/handover decline TASK` "
        "in chat. In the CLI, desman handover apply TASK shows a preview. Add --yes to apply. "
        "Existing files are kept. Generated files stay in the task's folder when handover is off.",
    ),
    Topic(
        "tools",
        "DESMAN's own tools (extensions)",
        "With the extensions permission on (`/permissions`, Settings; "
        "setup does not ask), a task may write a small tool (tool.toml, main.py, "
        "tests/) and propose it with propose_tool; nothing is installed then. `/tools` lists "
        "installed and proposed tools. `/tools add TASK` shows the manifest, the files and the "
        "program, runs its tests in the sandbox and installs it into extensions/ next to the "
        "database after you confirm (CLI: add --yes). Tasks then call it as ext_NAME, in the "
        "sandbox with the task's folder, no network; its output is untrusted data. Every file "
        "is hashed: a changed file turns the tool off until `/tools approve NAME`. "
        "`/tools remove NAME` deletes it; the history stays. Running workers see new tools "
        "after a restart."
        "\n`/self check PROVIDER/MODEL` measures whether a model can change DESMAN's own code: "
        "it fixes four bugs planted in copies of it, as the only executor, and code runs hidden "
        "tests; three solved pass. A provider or sandbox stop leaves the check unfinished. "
        "Linux with bubblewrap and shell_execution; spends quota. `/stats` shows each "
        "model's latest check.",
    ),
    Topic(
        "permissions",
        "what agents may do, their tools, the sandbox and the web",
        "Tools need policy and user permission. "
        "network_access, shell_execution, fs_outside_access, extensions and admin_rights "
        "default to off. "
        "Set via `/permissions`, Settings or setup. Confirm grants. "
        "fs_outside_access permits handover requests.\n"
        "Executors use task files without following symlinks. "
        "run_command needs shell_execution and a "
        "sandbox with a cleared environment, a system-call filter and time, memory and workspace limits. python3 -m pytest works in the sandbox. No network, so nothing can be pip-installed. Linux uses "
        "bubblewrap. Windows and macOS prefer Docker Desktop in Linux-container mode. "
        "Windows tries WSL2 next, then WebAssembly. WASI supports Python, pytest and unittest "
        "without packages requiring C extensions. "
        "`/sandbox setup --yes` installs the backend. "
        "`/sandbox setup --wsl --yes` (Windows) or `/sandbox setup --wasi --yes` installs "
        "it. "
        "`/sandbox remove --wsl --yes` deletes its sandbox distribution. "
        "web_search and web_fetch (network_access) read public pages and mark results untrusted. "
        "After web use, web_fetch opens only URLs seen by the task, excluding URLs carrying "
        "workspace text. "
        "Search covers Wikipedia, Stack Overflow, arXiv and GitHub. Whole-web search needs local "
        "SearXNG (`/search setup`), a Tavily key in `/config`, or borrowing via "
        "`/global search STATE`. Missing search setup pauses the subtask without spending a "
        "retry. "
        "suggest_model records suggestions for the person. read_node reads the knowledge tree "
        "and is always allowed. Calls and refusals are logged. "
        "Planner, reviewer and interlocutor have no tools. admin_rights is for "
        "test machines and warns each run.",
    ),
    Topic(
        "search",
        "set up and manage whole-web search",
        "`/search setup` previews local SearXNG. Start Docker if it is installed. "
        "Without Docker, or with --native (also an option in the wizard), setup uses a Python virtual environment. "
        "DESMAN starts the Python service when needed. "
        "SearXNG binds to 127.0.0.1 on a free port from 8888; --port chooses one and --yes confirms setup. "
        "The URL is saved after a JSON search answers. `/search status` shows the installation "
        "type, commit, URL and health (--json for scripts). `/search start` and `/search stop` "
        "control local services. `/search remove` previews removing both local installs; --yes confirms it. "
        "Docker settings are kept. "
        "`/keys list` shows its URL and `/keys check PROVIDER` with searxng checks searches. "
        "Tavily with a key is the alternative; an existing SearXNG URL can be set in the wizard.",
    ),
    Topic(
        "protected",
        "what judges the agents, and why tasks may be blocked",
        "Some files decide what agents may do and whether their work is good: the tool "
        "policy and its code, the reviewer and the executor, the sandbox, the guard of the "
        "task folders, the rules of who may decide what, the benchmark and its comparison, "
        "the test harness. DESMAN keeps what the person approved of each of them. While one "
        "of them differs from the approved version (an edit, an update), no task runs at "
        "all, and the chat says so. The person looks at what changed (`/protected "
        "show --diff`) and approves the files as they are (`/protected "
        "approve`), after which tasks run again. Agents cannot change these files or approve "
        "them. Settings and model-proposed approvals show a confirmation window listing "
        "the changes. A typed approval applies immediately. Workers check live permissions and policy before tool use and "
        "check for protected changes before taking more work. Removing the saved configuration "
        "turns off all permission switches for active work. A missing or broken tool policy stops new runs; active work keeps the last policy it read, which can only narrow what it started with. "
        "If a confirmed task fails to start, the interlocutor receives the reason and the operator "
        "journal records the confirmation, the failed start and a reason code. "
        "`/bench code [PROVIDER/MODEL]` measures how models write code: six coding tasks "
        "worked like any task, then judged by hidden tests code runs in the sandbox (no model "
        "sees them). Needs shell_execution and the sandbox, spends quota; `/stats` shows the "
        "share each model solved.",
    ),
    Topic(
        "proposals",
        "Improvement Analyst; changes to DESMAN's prompts or code",
        "The Improvement Analyst studies what went wrong (failures, reviewers' feedback, "
        "plans that fell back to the template, stats totals) and proposes new texts for some "
        "prompts (a diff) or tuning settings (a `/tuning` command). It runs as an ordinary "
        "task without tools when asked (`/proposals analyze`), never on protected files, keys "
        "or permissions. Outcome: proposed, nothing or unusable. `/proposals list`, "
        "`/proposals show N`; a proposal never changes.\n"
        "`/proposals evaluate N` runs a fixed benchmark on the current version and with the "
        "proposal, each in its own copy of the source under bubblewrap without the person's "
        "files (Linux only), and says which went better; a scripted fake model by default, "
        "real on the person's models (spends quota).\n"
        "Only the person applies: `/proposals apply N` (in the chat after a window) makes its "
        "diff a git commit of DESMAN's checkout and changes its settings; refused if those "
        "files have uncommitted changes. Running workers and chats keep old prompts until "
        "restarted. `/proposals revert N` reverts that commit and the settings (unless "
        "changed since).\n"
        'DESMAN\'s own code (Linux with bubblewrap): ask in the chat ("fix X in DESMAN"); a '
        "window shows the request, commit and models (the usual ones or the master module) "
        "first. A typed `/run --self GOAL` starts at once. "
        "The work changes a copy and checks it; done, it is a code proposal, named in the "
        "chat with its checks. Evaluate then runs ruff, mypy, all tests (old ones unchanged) "
        "and the benchmark on both versions; only apply changes DESMAN.",
    ),
    Topic(
        "chat",
        "sessions, the chat's own commands, how long conversations are kept",
        "First launch opens setup, then chat. `/sessions` opens past chats. `/temporary` opens a chat with no profile or summaries. On exit, only its tasks stay. Messages become replies, clarifications, tasks or catalog commands. Confirm model-requested changes in a window. Key fields are hidden. Decisions are journaled. A shared read can continue the answer, up to three commands per message. Command advice without a lookup gets one correction. /COMMAND (or !COMMAND) runs in place and logs to General Terminal. A /COMMAND missing an argument offers its values (providers, tasks) or asks for it. Put options before free text or after one double-quoted string. Unquoted text takes the rest of the line. `/help` lists both sets; chat commands take precedence. Chat commands: `/new`, `/sessions`, `/rename`, `/compact`, `/profile`, `/delete`, `/pin`, `/delete-all`, `/temporary`, `/exit`. Pins protect from delete-all. `/terminal` opens General Terminal; `/back` returns. Notices count unseen events; hidden in temporary chats. General Terminal takes commands only. `/clear` clears the current screen only, keeping history and model context; reopening a chat restores messages. `/context` shows the first model, fallbacks, total/system/message token estimates and the exact request; /context full is an alias, and it names the knowledge-tree nodes (manual, commands, docs; plans marked) the last answer read. Neither calls a model. Older history is summarized; failed summaries leave it out of view. Fallback replies name the answering model and skipped models' reasons. Pasted keys are redacted.",
    ),
    Topic(
        "gui",
        "browser page, chat and task panels, buttons and keyboard completion",
        "The page shares the terminal chat, commands and confirmation windows. Both time model replies. Source and Model are the only two module dropdowns. Source offers Auto, each configured provider key (masked), and configured or discovered Ollama. Cloud model lists load when a source is chosen or the picker opens; catalog models come first. Failed discovery shows catalog models with a note; saved missing models remain selectable. Paid keys require explicit selection. Ollama lists installed models and supports Hugging Face GGUF search by words and download with confirmation. A checkbox applies the choice to every chat/task; otherwise it is local where that role allows it. New chats retain pending choices until their first message. Cards: #ID, roles, model, key, usage, chats, live tasks; idle ones vanish. Tasks and Modules have search. Change edits choices; Pause/Resume; Replace hands work to another model; only local ones ask. Modules inherit their task's pin. Settings and module edits keep the chat open, with output in General Terminal. `/clear` clears only this chat's screen; model history remains; the page keeps earlier messages hidden with a notice. Chat and General Terminal use the same /COMMAND catalog and `/help`; !COMMAND remains an alias. Tab/Shift+Tab cycle commands, Enter runs, Esc closes suggestions. General Terminal keeps command colours after reload. Usage opens a separate window with period, calls, tokens and reported limits. A down-arrow button returns a scrolled transcript to the bottom. General Terminal has no model. `/context` there explains this.",
    ),
    Topic(
        "profile",
        "how the interlocutor talks, and the notes it keeps about the person",
        "How the interlocutor talks is the person's setting: length of answers (short, "
        "detailed), tone (formal, informal), style (simple, technical) and their own words; "
        "`/behaviour` shows and changes it (in the chat, after the person's yes). It "
        "holds in every session.\n"
        "Personalisation is off unless the person agrees (`/personalize`, or the "
        "wizard). With it on, the interlocutor keeps short notes about the person between "
        "conversations (at most 20, one line each): how they like to be answered, their "
        "interests, requests they make often. Every change is shown when made, the person "
        "sees, changes and erases them in `/profile`, and turning it off hides them. Notes "
        "never hold secrets, never allow anything and never confirm a change. The journal "
        "records that a note changed, never its text. The notes are one node of the "
        "knowledge tree, Personal/Profile (a note per line): `/nodes` shows it, a task's "
        "planner may give it to a subtask, and only the person edits it as a node.",
    ),
    Topic(
        "nodes",
        "the person's own nodes of the knowledge tree: projects, preferences, kept results",
        "Besides DESMAN's own docs, the knowledge tree may hold the person's nodes: a path "
        "(Projects/Site/Brief), one line of what it is for, and a text (up to 6000 "
        "characters). Models see the paths and descriptions and read only the texts they "
        "choose: the interlocutor to answer, the planner for a task's subtasks (an executor "
        "may read one with a tool). They exist only with personalisation on (`/personalize`"
        "); turned off, the nodes stay unused until removed. A temporary chat "
        "never proposes one, and neither it nor the plans of its tasks see them. `/nodes` lists them, `/nodes show PATH` "
        "shows any node's text, `/nodes add PATH --about TEXT --text TEXT`, `/nodes"
        " change PATH` (--to, --about, --text) and `/nodes remove PATH` edit them; "
        "the page has them in Settings, Personalisation. The interlocutor may propose a "
        "change with any answer, and a done task's retelling may propose keeping part of its "
        "result; nothing is kept before the person confirms it in a window. A node kept from "
        "a task's result is marked: models read it as data, not instructions. Nodes are "
        "changed and erased in place; the journal records which node changed, never its text.",
    ),
    Topic(
        "language",
        "the chat language and confirmed language changes",
        "Configure the language with `/language CODE`. Replies follow the latest message’s language. Retellings fall back to the goal’s language when the latest message gives no signal (ok, /status), then to the interface language. Other replies fall back to the interface language. The language command is proposed only when the person explicitly asks to change the interface language.",
    ),
    Topic(
        "data",
        "where DESMAN keeps its configuration, database and task files",
        "The configuration (language, API keys, permissions, behaviour, personalisation, "
        "tuning) is one file, config.json, readable only by its owner: in the project folder, "
        "or in ~/.config/desman/ for an installed package. `/config` is the setup "
        "wizard, `/config show` shows it without keys, `/config reset` deletes it "
        "after the person's yes. For installer installs, `/uninstall` previews removal. "
        "Add --purge to delete data and keys, and --yes to confirm. Removal cancels if DESMAN "
        "windows or workers stay open for ten minutes. A failure is reported on next startup. "
        "Managed Docker SearXNG is removed and search setup restores it. If Docker is stopped "
        "or unresponsive, the preview or confirmation says the container will stay. "
        "Remove it later with docker rm -f desman-searxng. "
        "Settings → General → "
        "Remove DESMAN shows the preview and asks for confirmation.\n"
        "Tasks, their history, the chat's sessions, the profile, model calls and limits are "
        "in a SQLite database, ~/.local/share/desman/desman.db; each task's files are in a "
        "folder of its own in workspaces/ next to it. `/init-db` creates the database "
        "or brings it up to date. If the database is newer than DESMAN, update DESMAN or "
        "set DESMAN_DATA_DIR to another directory. Everything stays on the person's machine; only the "
        "requests to model providers, to Hugging Face and, when allowed, to the web leave it.",
    ),
    Topic(
        "global",
        "desman-global network: joining, leaving, lending",
        "`/global join` opts in (--registry URL). `/global leave` withdraws all. "
        "`/global registries` checks the signed catalog, and setup and Settings let you pick. "
        "CLI join picks the sole answer if no address is saved. "
        "`/global status` shows status and key fingerprint. `/operator nodes` lists nodes. "
        "`/global donate PROVIDER --calls N --tokens N` lends a local or eligible free provider. "
        "Cloud loans need consent after `/global terms` (--yes in CLI, confirmation "
        "in chat or Settings). Keys stay here. `/global cloud on` allows eligible cloud loans "
        "for operator jobs. `/global quota PROVIDER` shows quotas and local reset time. "
        "`/global undonate PROVIDER` ends the loan. "
        "`/global donate PROVIDER --calls N` lends SearXNG (calls only). "
        "`/global search STATE` controls borrowing when joined without SearXNG or Tavily. "
        "Default off. Queries omit identity. Results are untrusted.\n"
        "Page workers register and fetch revocations. Idle nodes with fresh trust can work or "
        "review jobs offline in a sandbox, or benchmark proposals with fakes. Personal work "
        "comes first. `/global lead STATE` (default on) lets idle appointees lead clusters. "
        "Status shows the role. Work or opting out returns it.\n"
        "`/global submit-proposal N` previews texts and benchmarks (5/day, no private evidence or settings). "
        "Send with --confirm HASH. See globalsend for reports and memory. "
        "`/global update` shows Git's newest root-signed version tag without Global. "
        "--apply TAG installs it. --revert needs matching HEAD and schema. "
        "Approve protected changes and restart workers/chats. "
        "Chat changes need confirmation.",
    ),
    Topic(
        "registryupdate",
        "Automatic server updates for the registry owner",
        "The registry updater requires a Git release tag signed by the network root owner. "
        "The check reads the migration declaration as source. A new or unknown database "
        "schema needs the owner's consent. See the server deployment guide for signing "
        "and installing release tags.",
    ),
    Topic(
        "operator",
        "Operator setup, network work, moderation and registry records",
        "`/operator status` shows the key fingerprint, public key, registry, scopes and assignment expiry. "
        "`/operator key import FILE` imports an Ed25519 PEM key. "
        "`/operator key create` generates a key and shows its public key "
        "and the root owner's assignment command. Both accept --registry URL. "
        "`/operator key remove` previews in the terminal. Add --yes to remove it. "
        "The private key stays local. The tasks scope offers and settles work and sets "
        "node owners. Moderation covers complaints and suspensions. "
        "`/operator inbox` lists decisions and results. `/operator jobs` and "
        "`/operator clusters` list work. See `/operator job show ID` and "
        "`/operator cluster show ID`. Settle with accept, again or drop. "
        "Clusters need three named owners. Without --code, executors get only file tools. "
        "Notes reject terminal controls and bidi overrides. "
        "Stuck jobs return to the cluster operator. Jobs that run code or exhaust plan "
        "versions go to the inbox. "
        "Moderation lists: `/operator complaints`, `/operator suspensions`, `/operator reports`. "
        "`/operator nodes` lists network nodes and owners. `/operator log` shows registry history. "
        "A lift targets one suspension. By node, it requires one active suspension. "
        "The confirmation warns if a lift ends before its suspension. "
        "Confirm changes proposed by the interlocutor. "
        "Manage the key in Settings → desman-global. With a key, the Operator "
        "section shows Status, Inbox, Work, Network and, with the scope, Moderation. Confirm changes there. "
        "Chat reads show tables or text. Sharing others' words from registry replies needs "
        "consent and marks them untrusted. Metadata needs no consent.",
    ),
    Topic(
        "globalsend",
        "Sending bug reports and shared memory to the registry",
        "For a malfunction, /report previews the current chat, or use /report task ID "
        "for one task. The preview gives the registry, sizes, omissions and a local JSON file. "
        "Confirm to send the full chat text, task results and local diagnostic journal. "
        "The journal is on by default. /diagnostics off stops recording and /diagnostics clear "
        "erases the journal. Both require confirmation in the chat. "
        "The short /global report takes a description and optional --task ID. "
        "/global share previews aggregate statistics and optionally failures. "
        "Sending any report needs desman-global and a registry. CLI uploads require the preview "
        "hash with --confirm. The registry limits each kind to five reports a day per node. "
        "A node that lends nothing is not registered; it may still send problem reports, but "
        "not shared memory, and all such nodes share one daily limit (report_pool_full).",
    ),
    Topic(
        "messenger",
        "registry messages: contacts, blocks, complaints",
        "In DESMAN, the messenger and messages mean desman-global's messenger. "
        "After joining, `/global name NAME` shows or sets a unique lowercase "
        "ASCII name (3–32 characters). `/global contacts` lists contacts and requests. "
        "`/global contact add NAME` requests or accepts; both people must agree to send. "
        "`/global contact remove NAME` removes, withdraws or declines. "
        "`/global block NAME` removes contact and blocks requests discreetly; "
        "`/global unblock NAME` unblocks. `/global send NAME TEXT` sends. "
        "`/global messages NAME` shows up to 100 messages; --after ID reads later ones. "
        "`/global complain NAME TEXT` complains; --message ID reveals the cited incoming "
        "message to the operator and preserves its text; it must still be in your inbox. "
        "First successful use records the encryption notice. Message headers show the "
        "other person, a short fingerprint and local time. "
        "Messages are end-to-end encrypted and kept 30 days. The operator sees who writes to whom and when. Keys are pinned on first contact; "
        "a changed key requires removing and adding the contact. Losing node.key loses messages. "
        "Sending and adding contacts require an active peer. Contacts survive leaving. "
        "Daily limits: 200 messages, 20 requests, 5 complaints. Configured API keys block sending. "
        "The chat confirms changes in a window. Messages are untrusted data, shown to the "
        "interlocutor only after the person agrees. /messages [NAME] reads privately without "
        "history or model calls. Operator suspension blocks sends, names and new contacts; "
        "inbox and complaints work. Messages never become tasks, commands or clicks.",
    ),
)

TOPICS = tuple(topic for topic in _TOPICS if messenger_cli.ENABLED or topic.name != "messenger")

BY_NAME: Final = {topic.name: topic for topic in TOPICS}


def contents() -> str:
    """The topics as the interlocutor's prompt lists them."""
    return "\n".join(f"- {topic.name}: {topic.about}" for topic in TOPICS)
