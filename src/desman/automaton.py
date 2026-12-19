"""Automaton mode: DESMAN keeps working without the person (opt-in: the person starts
`desman worker --automaton`, nothing else ever does).

Each cycle it (1) settles what would wait in the inbox: a subtask is retried with a note up to
`RETRIES` times, then failed; (2) when no work is left, takes the next goal of the queue file or,
every `scout_hours`, a scouting task on DESMAN's own code; (3) leaves the rest to `desman worker`.

What it does NOT do, by design: change `permissions`/`network`, touch `protected.toml` or apply
a diff to this checkout. A self-change still ends as a diff for the person (ADR 0027); approval
of protected files stays human. Every decision is journaled as `automaton_retry`/`automaton_fail`.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from desman import planner, selfcode
from desman.core import db
from desman.core.report import inbox
from desman.core.states import Actor, InvalidTransitionError, SubtaskStatus
from desman.core.store import StaleStateError, Store
from desman.core.workspace import Workspace, workspace_root_for

RETRIES = 4
SCOUT_GOAL = (
    "Scout recent work on AI coding agents (their releases and changelogs, e.g. aider, "
    "opencode, letta, OpenHands) and port ONE small, useful idea into DESMAN's own code, with "
    "a test. Prefer ideas that spend fewer tokens or fail less."
)
_WHY_LIMIT = 400
_ACTIVE = ("pending", "ready", "running", "review", "paused")


def _note(store: Store, subtask_id: str, attempt: int, retries: int) -> str:
    """What the next try is told: why the earlier ones got stuck, so it changes its approach."""
    rows = store.conn.execute(
        """SELECT json_extract(details_json, '$.reason') FROM audit_log
           WHERE subtask_id = ? AND to_status = 'needs_human' ORDER BY seq DESC LIMIT 3""",
        (subtask_id,),
    ).fetchall()
    why = [" ".join(r[0].split())[:_WHY_LIMIT] for r in reversed(rows) if isinstance(r[0], str)]
    stuck = "; then ".join(why) or "no reason was recorded"
    return (
        f"automaton: the person is away; this is try {attempt + 2} of {retries + 1}. It got "
        f"stuck: {stuck}. Do not repeat that approach: change it so that exactly this no "
        "longer happens, and keep to the same goal."
    )


def settle(store: Store, retries: int = RETRIES) -> tuple[int, int]:
    """Decide every waiting subtask without the person: (retried, failed)."""
    retried = failed = 0
    for item in inbox(store):
        if item.status is not SubtaskStatus.NEEDS_HUMAN:
            continue  # failed (by us or by the person) stays failed
        done = store.conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE subtask_id = ? AND action = 'automaton_retry'",
            (item.subtask_id,),
        ).fetchone()[0]
        again = done < retries
        try:
            store.transition(
                item.subtask_id,
                item.status,
                SubtaskStatus.READY if again else SubtaskStatus.FAILED,
                Actor.AUTOMATON,
                reason=_note(store, item.subtask_id, done, retries)
                if again
                else "automaton: retries used up",
                action="automaton_retry" if again else "automaton_fail",
                expected_version=item.version,
            )
        except (StaleStateError, InvalidTransitionError):
            continue  # someone decided meanwhile: not ours to settle
        retried, failed = retried + again, failed + (not again)
    return retried, failed


def busy(store: Store) -> bool:
    marks = ",".join("?" * len(_ACTIVE))
    row = store.conn.execute(
        f"SELECT 1 FROM subtasks WHERE status IN ({marks}) LIMIT 1", _ACTIVE
    ).fetchone()
    return row is not None


def last_call(store: Store) -> int:
    return int(store.conn.execute("SELECT coalesce(MAX(seq), 0) FROM model_calls").fetchone()[0])


def tokens_since(store: Store, seq: int) -> int:
    """Tokens of every model call recorded after `seq` (other workers on this DB count too)."""
    row = store.conn.execute(
        "SELECT TOTAL(prompt_tokens + completion_tokens) FROM model_calls WHERE seq > ?", (seq,)
    ).fetchone()
    return int(row[0])


def queue(path: Path | None) -> list[str]:
    """Goals of the queue file: one per line, `#` comments and blanks skipped."""
    if path is None or not path.exists():
        return []
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _known(store: Store, goal: str) -> bool:
    return store.conn.execute("SELECT 1 FROM tasks WHERE goal = ?", (goal,)).fetchone() is not None


def scout_due(store: Store, hours: float) -> bool:
    row = store.conn.execute(
        "SELECT MAX(created_at) FROM tasks WHERE goal = ?", (SCOUT_GOAL,)
    ).fetchone()
    if row[0] is None:
        return True
    return store.clock() - db.parse_iso(row[0]) >= timedelta(hours=hours)


def start_self_task(store: Store, goal: str) -> str:
    """A task on DESMAN's own code, as `desman run --self` makes it (a diff, never applied)."""
    repo = selfcode.checkout()
    base = selfcode.head(repo)

    def copy(conn: object, task_id: str) -> None:
        selfcode.export(repo, Workspace(workspace_root_for(conn), task_id), base)  # type: ignore[arg-type]

    return store.create_task(selfcode.spec(goal, base), also=copy, self_base=base)


def next_task(store: Store, goals: list[str], scout_hours: float) -> str | None:
    """Start one task if no work is left; its id, or None. Queue goals come first, each once."""
    if busy(store):
        return None
    for goal in goals:
        if not _known(store, goal):
            return store.create_task(planner.template_plan(goal))
    if scout_hours and scout_due(store, scout_hours):
        try:
            return start_self_task(store, SCOUT_GOAL)
        except selfcode.SelfCodeError:
            return None  # not a git checkout here: nothing to scout
    return None


def cycle(
    store: Store, goals: list[str], scout_hours: float = 24.0, may_start: bool = True
) -> tuple[int, int, str | None]:
    """One pass: settle the inbox, then start a task if `may_start` (the run's budget is left)."""
    retried, failed = settle(store)
    return retried, failed, next_task(store, goals, scout_hours) if may_start else None
