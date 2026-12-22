"""Task store: every read and write of task state.

Status changes are compare-and-swap updates (`... WHERE id = ? AND status = <expected>`), checked
by the state machine first and recorded in the audit log in the same transaction. If the row
moved on in the meantime (another worker, an expired lease) the change is refused with
StaleStateError instead of overwriting newer state.

Readiness is computed in SQL: a PENDING subtask becomes READY once all its dependencies are DONE,
and only READY subtasks can be claimed. A high-priority subtask waiting for its dependencies
therefore never hides work that is ready to run. Which ready work goes first, across every
task, is the scheduler's order (core/scheduler.py: priority aged by the wait).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn

from desman.core import db
from desman.core.audit import TASK_HISTORY_SQL
from desman.core.context import DependencyResult, Feedback
from desman.core.models import (
    CHECK_KEY,
    MAX_DELEGATED_PARTS,
    Origin,
    Priority,
    Subtask,
    SubtaskSpec,
    TaskSpec,
    Tools,
)
from desman.core.retry import Attempts, FailureKind, RetryPolicy, decide
from desman.core.scheduler import DEFAULT_AGING, NETWORK_SQL, Aging
from desman.core.states import TERMINAL, Actor, SubtaskStatus, TaskStatus, derive_task_status
from desman.core.states import transition as check_transition

S = SubtaskStatus

_EXECUTION_ENDED = """actor = 'executor' AND from_status = 'running'
    AND (action IN ('submit', 'decomposed', 'delegated') OR (action = 'tool_unavailable'
         AND json_extract(details_json, '$.missing') = 'search_engine') OR json_extract(details_json, '$.failure') = 'quality')"""
"""SQL condition on audit_log: the entry ended an execution with something to judge."""
Clock = Callable[[], datetime]

DEFAULT_LEASE_SECONDS = 300
DEFAULT_PAUSE_SECONDS = 60
"""Pause used when a provider hits its limits without saying when they reset."""
DEFAULT_REVIEW_SECONDS = 120
"""How long a reservation of a review lasts (`reserve_review`): a review is one model call."""


@dataclass(frozen=True)
class WebTexts:
    """A task's texts as core/webguard.py weighs a URL against them (ROADMAP S.1)."""

    person: list[str]
    """Written by the person or the plan: the goal, the subtasks with their inputs, the
    person's notes on a retry. URLs in them may always be opened."""
    private: list[str]
    """The task's data besides its workspace: the goal, the subtasks with their inputs, the
    person's notes, every attempt's result and checkpoint, the person's nodes of the knowledge
    tree (the profile among them). Before the task has used the web, no URL may carry a piece
    of them."""
    web: list[tuple[str, str]]
    """(tool, result JSON) of the task's successful web calls."""


class StaleStateError(RuntimeError):
    """The subtask is no longer in the expected state (or no longer held by this executor)."""


class PreemptedError(StaleStateError):
    """The executor gave its subtask back to READY for critical work (`Store.preempt`): stop and
    drop the work, like after a lost lease. Progress up to the last checkpoint is kept."""

    def __init__(self, subtask_id: str, by: str) -> None:
        self.by = by
        super().__init__(f"subtask {subtask_id} preempted by critical work {by}")


class PauseNotOverError(StaleStateError):
    """A paused subtask cannot resume before its `paused_until`."""


class NotFoundError(LookupError):
    pass


class AmbiguousIdError(LookupError):
    pass


MIN_ID_PREFIX = 4


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_id() -> str:
    return uuid.uuid4().hex


class Store:
    def __init__(
        self, conn: sqlite3.Connection, clock: Clock = _utcnow, aging: Aging = DEFAULT_AGING
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.aging = aging
        """How waiting work gains urgency (core/scheduler.py); every process sharing a database
        should use the same, or they disagree on what is most urgent."""

    def _now(self) -> str:
        return db.to_iso(self.clock())

    # ── Tasks ────────────────────────────────────────────────────────────────

    def create_task(
        self,
        spec: TaskSpec,
        actor: Actor = Actor.HUMAN,
        details: dict[str, Any] | None = None,
        session_id: str | None = None,
        also: Callable[[sqlite3.Connection, str], None] | None = None,
        origin: Origin = Origin.LOCAL,
        self_base: str | None = None,
    ) -> str:
        """Store a task and its subtask graph; returns the task id. `details` go into the
        `task_created` audit entry (e.g. how the plan was made); `session_id` is the chat
        session that asked for it. `also(conn, task_id)` runs in the same transaction (a
        record that belongs with the task); what it raises leaves nothing created. `origin`:
        a job from desman-global is `Origin.NETWORK` (`net.jobs`), fixed for good. `self_base`:
        a task on DESMAN's own code (`desman.selfcode`) works on a copy of this commit."""
        if origin is not Origin.LOCAL and self_base is not None:
            raise ValueError("a job lent by desman-global never changes this DESMAN")
        if origin is not Origin.LOCAL and any(sub.knowledge for sub in spec.subtasks):
            # The tree is the person's own DESMAN's (ADR 0009, decision 6).
            raise ValueError("a job lent by desman-global is never given the knowledge tree")
        if origin is not Origin.LOCAL and any(sub.master for sub in spec.subtasks):
            # What a lent module may carry is set by its quota (ADR 0015, decision 6).
            raise ValueError("a job lent by desman-global is never a master subtask")
        task_id = _new_id()
        ids = [_new_id() for _ in spec.subtasks]
        with db.transaction(self.conn):
            now = self._now()  # after the lock: creation order matches commit order
            # self_base is named only when set: the column is newer than most tasks' code.
            self.conn.execute(
                f"""INSERT INTO tasks (id, goal, priority, created_at, session_id, max_attempts,
                                       max_transient, tools, origin{", self_base" if self_base else ""})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?{", ?" if self_base else ""})""",
                (
                    task_id,
                    spec.goal,
                    spec.priority,
                    now,
                    session_id,
                    spec.retry.max_attempts,
                    spec.retry.max_transient,
                    spec.tools.value,
                    origin.value,
                    *((self_base,) if self_base else ()),
                ),
            )
            for seq, (subtask_id, sub) in enumerate(zip(ids, spec.subtasks, strict=True)):
                self.conn.execute(
                    """INSERT INTO subtasks (id, task_id, seq, description, acceptance_criteria,
                                             inputs_json, priority, kind, runs_code,
                                             knowledge_json, master, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        subtask_id,
                        task_id,
                        seq,
                        sub.description,
                        sub.acceptance_criteria,
                        json.dumps(sub.inputs, ensure_ascii=False),
                        spec.priority if sub.priority is None else sub.priority,
                        sub.kind.value,
                        int(sub.runs_code),
                        json.dumps(sub.knowledge, ensure_ascii=False),
                        int(sub.master),
                        now,
                        now,
                    ),
                )
            for subtask_id, sub in zip(ids, spec.subtasks, strict=True):
                self.conn.executemany(
                    "INSERT INTO subtask_deps (subtask_id, depends_on) VALUES (?, ?)",
                    [(subtask_id, ids[dep]) for dep in sub.depends_on],
                )
            self._audit(
                actor,
                "task_created",
                task_id=task_id,
                details={  # extra details never replace the task's own fields
                    **(details or {}),
                    **({"session": session_id} if session_id is not None else {}),
                    "goal": spec.goal,
                    "priority": spec.priority,
                    "retry": spec.retry.model_dump(),
                    "tools": spec.tools.value,
                    **({"origin": origin.value} if origin is not Origin.LOCAL else {}),
                    **({"self_base": self_base} if self_base is not None else {}),
                    **(
                        {"master": [ids[i] for i, sub in enumerate(spec.subtasks) if sub.master]}
                        if any(sub.master for sub in spec.subtasks)
                        else {}
                    ),
                    "subtasks": ids,
                },
            )
            self._context_chosen(task_id, ids, spec.subtasks, actor)
            if also is not None:
                also(self.conn, task_id)
            self._promote_ready()
        return task_id

    def _context_chosen(
        self, task_id: str, ids: list[str], subtasks: list[SubtaskSpec], actor: Actor
    ) -> None:
        """Record which nodes of the knowledge tree each new subtask is given (ADR 0009,
        paths only): a miss stays visible to `status` and to a later analysis."""
        for subtask_id, sub in zip(ids, subtasks, strict=True):
            if sub.knowledge:
                self._write_audit(
                    actor,
                    "context_chosen",
                    task_id=task_id,
                    subtask_id=subtask_id,
                    details={"paths": sub.knowledge},
                )

    def find_task(self, prefix: str) -> sqlite3.Row:
        """The task whose id is `prefix` or starts with it (at least MIN_ID_PREFIX characters),
        as typed by an operator."""
        return self._find_by_prefix("tasks", "task", prefix)

    def find_subtask(self, ref: str) -> Subtask:
        """A subtask as an operator names it: "<task id or prefix>/<seq>" (as `desman status`
        numbers them) or its own id or unique prefix."""
        task_part, slash, seq = ref.rpartition("/")
        if slash:
            if not seq.isdigit():
                raise NotFoundError(f"subtask {ref!r}: expected <task>/<number>")
            task_id = self.find_task(task_part)["id"]
            row = self.conn.execute(
                "SELECT * FROM subtasks WHERE task_id = ? AND seq = ?", (task_id, int(seq))
            ).fetchone()
            if row is None:
                # "/1" for a task's only subtask (numbered 0): a count from one, nothing else.
                rows = self.conn.execute(
                    "SELECT * FROM subtasks WHERE task_id = ?", (task_id,)
                ).fetchall()
                if int(seq) != 1 or len(rows) != 1:
                    raise NotFoundError(f"task {task_id} has no subtask {seq}")
                row = rows[0]
            return Subtask.from_row(row)
        return Subtask.from_row(self._find_by_prefix("subtasks", "subtask", ref))

    def short_id(self, task_id: str, minimum: int = 8) -> str:
        """The shortest prefix (at least `minimum` characters) naming only this task."""
        for length in range(min(minimum, len(task_id)), len(task_id)):
            prefix = task_id[:length]
            count = self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE substr(id, 1, ?) = ?", (length, prefix)
            ).fetchone()[0]
            if count == 1:
                return prefix
        return task_id

    def _find_by_prefix(self, table: str, kind: str, prefix: str) -> sqlite3.Row:
        exact: sqlite3.Row | None = self.conn.execute(
            f"SELECT * FROM {table} WHERE id = ?", (prefix,)
        ).fetchone()
        if exact is not None:
            return exact
        if len(prefix) < MIN_ID_PREFIX:
            raise NotFoundError(
                f"{kind} {prefix!r} not found (give at least {MIN_ID_PREFIX} characters)"
            )
        rows = self.conn.execute(
            f"SELECT * FROM {table} WHERE substr(id, 1, ?) = ? ORDER BY created_at LIMIT 6",
            (len(prefix), prefix),
        ).fetchall()
        if not rows:
            raise NotFoundError(f"{kind} {prefix!r} not found")
        if len(rows) > 1:
            shown = ", ".join(r["id"] for r in rows[:5]) + (", …" if len(rows) > 5 else "")
            raise AmbiguousIdError(f"{kind} id {prefix!r} is ambiguous: {shown}")
        row: sqlite3.Row = rows[0]
        return row

    def policy(self, task_id: str) -> RetryPolicy:
        """The task's own retry budgets (`TaskSpec.retry`)."""
        row = self.conn.execute(
            "SELECT max_attempts, max_transient FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"task {task_id} not found")
        return RetryPolicy(max_attempts=row["max_attempts"], max_transient=row["max_transient"])

    def tools(self, task_id: str) -> Tools:
        """What the task's executor may use (`TaskSpec.tools`)."""
        row = self.conn.execute("SELECT tools FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"task {task_id} not found")
        return Tools(row["tools"])

    def cluster_code(self, task_id: str) -> bool | None:
        """Code permission recorded when a cluster job was taken."""
        row = self.conn.execute(
            "SELECT cluster_code FROM network_work WHERE task_id = ?", (task_id,)
        ).fetchone()
        return None if row is None or row["cluster_code"] is None else bool(row["cluster_code"])

    def task_session_is_temporary(self, task_id: str) -> bool:
        return (
            self.conn.execute(
                """SELECT 1 FROM tasks JOIN sessions ON sessions.id = tasks.session_id
               WHERE tasks.id = ? AND sessions.temporary = 1""",
                (task_id,),
            ).fetchone()
            is not None
        )

    def self_base(self, task_id: str) -> str | None:
        """The commit a task on DESMAN's own code works on a copy of (None: not such a task)."""
        row = self.conn.execute("SELECT self_base FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"task {task_id} not found")
        return row[0] if row[0] is None else str(row[0])

    def origin(self, task_id: str) -> Origin:
        row = self.conn.execute("SELECT origin FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"task {task_id} not found")
        return Origin(row[0])

    def task_status(self, task_id: str) -> TaskStatus:
        rows = self.conn.execute(
            "SELECT status FROM subtasks WHERE task_id = ?", (task_id,)
        ).fetchall()
        if not rows:
            raise NotFoundError(f"task {task_id} not found")
        return derive_task_status(SubtaskStatus(r[0]) for r in rows)

    def pin_task(self, task_id: str, pinned: bool = True) -> bool:
        """Pin a task; its modules inherit the pin."""
        return self._task_flag(
            task_id, "pinned", int(pinned), "task_pinned" if pinned else "task_unpinned"
        )

    def hide_task(self, task_id: str) -> bool:
        """Hide finished work without deleting its history."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            if self.task_status(task_id) not in {
                TaskStatus.DONE,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            }:
                raise ValueError("cannot hide an unfinished task")
            return self._task_flag(task_id, "hidden_at", self._now(), "task_hidden")

    def pause_task(self, task_id: str) -> bool:
        """Stop scheduling a task; a running executor yields at its next step."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            if self.task_status(task_id) in {
                TaskStatus.DONE,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            }:
                return False
            return self._task_flag(task_id, "paused_at", self._now(), "task_paused")

    def resume_task(self, task_id: str) -> bool:
        return self._task_flag(task_id, "paused_at", None, "task_resumed")

    def affected_tasks(self, operation: str) -> list[str]:
        """Unpinned tasks eligible for a bulk hide or pause, in stable order."""
        if operation not in {"hide", "pause"}:
            raise ValueError("unknown task operation")
        column = "hidden_at" if operation == "hide" else "paused_at"
        finished = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}
        return [
            r["id"]
            for r in self.conn.execute(
                f"SELECT id FROM tasks WHERE pinned = 0 AND {column} IS NULL ORDER BY created_at, id"
            ).fetchall()
            if (self.task_status(r["id"]) in finished) == (operation == "hide")
        ]

    def hide_finished(self, *, only: set[str] | None = None) -> int:
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            return sum(
                self.hide_task(ref)
                for ref in self.affected_tasks("hide")
                if only is None or ref in only
            )

    def pause_unfinished(self, *, only: set[str] | None = None) -> int:
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            return sum(
                self.pause_task(ref)
                for ref in self.affected_tasks("pause")
                if only is None or ref in only
            )

    def _task_flag(self, task_id: str, column: str, value: str | int | None, action: str) -> bool:
        if column not in {"pinned", "hidden_at", "paused_at"}:
            raise ValueError("unknown task flag")
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            row = self.find_task(task_id)
            task_id = row["id"]
            if row[column] == value or (
                column != "pinned" and row[column] is not None and value is not None
            ):
                return False
            self.conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, task_id))
            self.note(self.list_subtasks(task_id)[0].id, Actor.HUMAN, action)
            return True

    def yield_paused(self, subtask_id: str, lease: str) -> bool:
        """Release an executor through the existing preemption edge, keeping its checkpoint."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            subtask = self.get_subtask(subtask_id)
            if self.find_task(subtask.task_id)["paused_at"] is None:
                return False
            self._apply(
                subtask_id,
                S.RUNNING,
                S.READY,
                Actor.EXECUTOR,
                lease=lease,
                reason="task paused by operator",
                action="preempted",
            )
            return True

    def remove_task(self, task_id: str) -> None:
        """Cancel and hide work atomically, retaining artifacts and audit history."""
        with db.transaction(self.conn):
            self.cancel_task(task_id, "removed by operator")
            self.hide_task(task_id)

    def cancel_task(self, task_id: str, reason: str) -> list[Subtask]:
        """Operator stops a whole task: every subtask not finished yet becomes CANCELLED.

        A running executor finds out at its next heartbeat or submit (its lease is gone).
        """
        cancelled: list[Subtask] = []
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            ids = [
                r[0]
                for r in self.conn.execute(
                    "SELECT id FROM subtasks WHERE task_id = ? ORDER BY seq", (task_id,)
                )
            ]
            if not ids:
                raise NotFoundError(f"task {task_id} not found")
            for subtask_id in ids:
                # Re-read each time: cancelling one subtask blocks its dependents.
                current = self.get_subtask(subtask_id)
                if current.status in TERMINAL:
                    continue
                cancelled.append(
                    self._apply(
                        subtask_id,
                        current.status,
                        S.CANCELLED,
                        Actor.HUMAN,
                        lease=None,
                        attempts=None,
                        reason=reason,
                        paused_until=None,
                        details={"scope": "task"},
                        action="cancel",
                    )
                )
        return cancelled

    # ── Subtasks ─────────────────────────────────────────────────────────────

    def get_subtask(self, subtask_id: str) -> Subtask:
        row = self.conn.execute("SELECT * FROM subtasks WHERE id = ?", (subtask_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"subtask {subtask_id} not found")
        return Subtask.from_row(row)

    def list_subtasks(self, task_id: str) -> list[Subtask]:
        rows = self.conn.execute(
            "SELECT * FROM subtasks WHERE task_id = ? ORDER BY seq", (task_id,)
        ).fetchall()
        return [Subtask.from_row(r) for r in rows]

    def dependencies(self, subtask_id: str) -> list[str]:
        rows = self.conn.execute(
            """SELECT d.depends_on FROM subtask_deps d JOIN subtasks s ON s.id = d.depends_on
               WHERE d.subtask_id = ? ORDER BY s.seq""",
            (subtask_id,),
        ).fetchall()
        return [r[0] for r in rows]

    def claim(
        self,
        owner: str,
        *,
        task_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        network: bool = True,
    ) -> Subtask | None:
        """Atomically take the most urgent READY subtask of any task (or of `task_id`); None if
        nothing is ready. Without `network`, never one of a job from desman-global (a run that
        has no models lent to the network for it).

        Order: the person's own work first, then urgency (priority aged by the wait,
        core/scheduler.py), then the longest wait, then position in the task. The returned
        subtask carries a fresh `lease_token`; the executor must present it to leave RUNNING.
        """
        check_transition(S.READY, S.RUNNING, Actor.EXECUTOR)
        with db.transaction(self.conn):
            return self._claim(owner, task_id, lease_seconds, network=network)

    def _claim(
        self,
        owner: str,
        task_id: str | None,
        lease_seconds: int,
        *,
        min_priority: int | None = None,
        details: dict[str, Any] | None = None,
        network: bool = True,
    ) -> Subtask | None:
        """The body of `claim`, only among work of at least `min_priority` (and without
        `network`, only the person's own). Needs a transaction."""
        lease_token = _new_id()
        # Times are taken after the write lock is held: waiting for it must not eat the lease.
        lease_until = db.to_iso(self.clock() + timedelta(seconds=lease_seconds))
        self._promote_ready()
        now = self._now()
        scope = "AND task_id = ?" if task_id else ""
        params: list[Any] = [task_id] if task_id else []
        if min_priority is not None:
            scope += " AND priority >= ?"
            params.append(min_priority)
        if not network:
            scope += f" AND NOT {NETWORK_SQL}"
        chosen = self.conn.execute(
            f"""SELECT id, {self.aging.urgency_sql()} AS urgency FROM subtasks
                WHERE status = 'ready' AND task_id IN (SELECT id FROM tasks WHERE paused_at IS NULL) {scope}
                ORDER BY {NETWORK_SQL}, urgency DESC, queued_at, seq LIMIT 1""",
            (now, *params),
        ).fetchone()
        if chosen is None:
            return None
        row = self.conn.execute(
            """UPDATE subtasks
                SET status = 'running', lease_owner = ?, lease_token = ?, lease_until = ?,
                    updated_at = ?, queued_at = NULL
                WHERE id = ? AND status = 'ready'
                RETURNING *""",
            (owner, lease_token, lease_until, now, chosen["id"]),
        ).fetchone()
        subtask = Subtask.from_row(row)  # the write lock is held: nothing moved it
        self._audit(
            Actor.EXECUTOR,
            "claim",
            subtask=subtask,
            from_status=S.READY,
            to_status=S.RUNNING,
            details={
                "owner": owner,
                "lease": lease_token,
                "lease_until": lease_until,
                "urgency": chosen["urgency"],
                **(details or {}),
            },
        )
        return subtask

    def preempt(
        self,
        subtask_id: str,
        lease: str,
        owner: str,
        *,
        task_id: str | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        can_claim: Callable[[], bool] | None = None,
    ) -> Subtask | None:
        """Cooperative preemption (ROADMAP 4.4, D5): critical work is ready (of any task, or of
        `task_id`) while the executor holding `lease` runs work below CRITICAL; or, while it
        runs a job from desman-global, any of the person's own work is ready (G.6b). In one
        transaction `owner` claims the most urgent such subtask and gives its own back to
        READY (`preempted`: no attempt spent, the checkpoint kept). Returns the claimed subtask,
        or None when there is nothing to yield to; with one, the caller drops its work and runs
        the claimed subtask instead.

        One executor yields per subtask waiting: the claim is atomic, so the others find
        nothing left. Critical work itself is never preempted, and the network's never takes
        over. `can_claim` is checked when priority work is waiting, before taking the write lock.
        Raises StaleStateError if `lease` no longer holds the subtask during a claim.
        """
        held = self.get_subtask(subtask_id)
        network = self.origin(held.task_id) is Origin.NETWORK
        # A job from the network yields to whatever the person asked; their own work to
        # critical work only.
        least = None if network else int(Priority.CRITICAL)
        params: list[Any] = [task_id] if task_id else []
        scope = "AND task_id = ?" if task_id else ""
        if least is None:
            scope += f" AND NOT {NETWORK_SQL}"
        else:
            scope += " AND priority >= ?"
            params.append(least)
        waiting = self.conn.execute(  # without the write lock: almost always nothing waits
            f"SELECT 1 FROM subtasks WHERE status = 'ready' AND task_id IN (SELECT id FROM tasks WHERE paused_at IS NULL) {scope} LIMIT 1",
            params,
        ).fetchone()
        if waiting is None or (can_claim is not None and not can_claim()):
            return None
        with db.transaction(self.conn):
            self._hold(subtask_id, lease)
            if self.get_subtask(subtask_id).priority >= Priority.CRITICAL:
                return None
            claimed = self._claim(
                owner,
                task_id,
                lease_seconds,
                min_priority=least,
                details={"preempting": subtask_id},
                network=False,
            )
            if claimed is None:
                return None  # another executor took it meanwhile
            self._apply(
                subtask_id,
                S.RUNNING,
                S.READY,
                Actor.EXECUTOR,
                lease=lease,
                reason=(
                    f"the person's own work {claimed.id} is waiting"
                    if network
                    else f"critical work {claimed.id} is waiting"
                ),
                details={"by": claimed.id, "by_task": claimed.task_id},
                action="preempted",
            )
        return claimed

    def transition(
        self,
        subtask_id: str,
        src: SubtaskStatus,
        dst: SubtaskStatus,
        actor: Actor,
        *,
        lease: str | None = None,
        attempts: Attempts | None = None,
        reason: str | None = None,
        paused_until: str | None = None,
        details: dict[str, Any] | None = None,
        action: str = "transition",
        expected_version: int | None = None,
        review: str | None = None,
        review_tests: dict[str, Any] | None = None,
    ) -> Subtask:
        """Move a subtask from `src` to `dst` if it is still in `src`.

        - With `expected_version` (from `status_version()`), also only if its status has not
          changed at all since: a subtask that left `src` and came back is a different situation
          (e.g. a newer escalation), and a decision taken on the old one must not apply to it.
        - Leaving RUNNING as the executor requires `lease`, the token from `claim()`: an executor
          whose claim expired cannot touch a later claim, even one taken under the same name.
        - Leaving REVIEW as the reviewer requires `review`, the token from `reserve_review()`,
          to be the current reservation (None: only while nobody holds one), so a reviewer
          whose reservation was taken over cannot decide.
        - `review_tests` records the test result atomically with the reviewer’s decision.
        - `attempts` replaces the failure counters in the same update; a human sending the
          subtask back to READY resets them (a fresh budget is the point of a restart).
        - The scheduler can only take RUNNING away from an executor whose lease has expired.
        - A pause without `paused_until` lasts DEFAULT_PAUSE_SECONDS. Resuming from PAUSED goes
          back where the subtask stopped and not before `paused_until`.
        - Lease and pause fields follow the status. Claiming (-> RUNNING) goes through `claim()`.
        """
        with db.transaction(self.conn):
            if review_tests is not None:
                self.note(subtask_id, actor, "review_tests", review_tests)
            return self._apply(
                subtask_id,
                src,
                dst,
                actor,
                lease=lease,
                attempts=attempts,
                reason=reason,
                paused_until=paused_until,
                details=details,
                action=action,
                expected_version=expected_version,
                review=review,
            )

    def status_version(self, subtask_id: str) -> int:
        """Grows with every status change of the subtask (the audit seq of the latest one)."""
        row = self.conn.execute(
            """SELECT COALESCE(MAX(seq), 0) FROM audit_log
               WHERE subtask_id = ? AND to_status IS NOT NULL""",
            (subtask_id,),
        ).fetchone()
        version: int = row[0]
        return version

    def record_failure(
        self,
        subtask_id: str,
        src: SubtaskStatus,
        actor: Actor,
        kind: FailureKind,
        *,
        lease: str | None = None,
        reason: str | None = None,
        paused_until: str | None = None,
        action: str = "failure",
        details: dict[str, Any] | None = None,
        review: str | None = None,
        review_tests: dict[str, Any] | None = None,
    ) -> Subtask:
        """Apply the task's retry policy to a failed attempt: retry, pause or escalate to the
        operator.

        Counters are read and written in one transaction, so concurrent failures cannot lose a count.
        A transient failure during REVIEW is the reviewer's, not the work's: the subtask stays in
        REVIEW with its artifact, or pauses before resuming REVIEW when given a deadline.
        A reviewer's failure passes `review` and optionally `review_tests` as a verdict does (see `transition`).
        """
        with db.transaction(self.conn):
            if review_tests is not None:
                self.note(subtask_id, actor, "review_tests", review_tests)
            current = self.get_subtask(subtask_id)
            policy = self.policy(current.task_id)
            part = current.parent_id is not None and self.delegations(current.parent_id) > 0
            if part:
                # ADR 0028: modules get two attempts, then a master model gets one
                budget = min(policy.max_attempts, 2) + current.master
                policy = policy.model_copy(update={"max_attempts": budget})
            decision = decide(kind, current.attempts, policy)
            status = decision.status
            why = decision.reason
            if (
                part
                and not current.master
                and kind is FailureKind.QUALITY
                and status is S.NEEDS_HUMAN
            ):
                self.conn.execute("UPDATE subtasks SET master = 1 WHERE id = ?", (subtask_id,))
                status, why = S.READY, "the modules failed it; a master model takes it"
            if src is S.REVIEW and kind is FailureKind.TRANSIENT and status is S.READY:
                if paused_until is None:
                    return self._count_review_interruption(
                        current,
                        decision.attempts,
                        f"{reason}: {why}" if reason else why,
                        details,
                        review,
                    )
                status = S.PAUSED
            return self._apply(
                subtask_id,
                src,
                status,
                actor,
                lease=lease,
                attempts=decision.attempts,
                reason=f"{reason}: {why}" if reason else why,
                paused_until=paused_until,
                # `cause` is the raw reason (e.g. reviewer feedback), passed to the next attempt.
                details={
                    **(details or {}),
                    "failure": kind.value,
                    **({"cause": reason} if reason else {}),
                },
                action=action,
                review=review,
            )

    def _count_review_interruption(
        self,
        current: Subtask,
        attempts: Attempts,
        reason: str,
        details: dict[str, Any] | None = None,
        review: str | None = None,
    ) -> Subtask:
        """Bump the transient counter of a subtask that stays in REVIEW. Needs a transaction."""
        if current.status is not S.REVIEW:
            raise StaleStateError(
                f"subtask {current.id} is {current.status}, expected {S.REVIEW} (review interrupted)"
            )
        row = self.conn.execute(
            """UPDATE subtasks SET attempts_quality = ?, attempts_transient = ?, updated_at = ?,
                                  review_owner = NULL, review_until = NULL, review_token = NULL
               WHERE id = ? AND status = 'review' AND review_token IS ? RETURNING *""",
            (attempts.quality, attempts.transient, self._now(), current.id, review),
        ).fetchone()
        if row is None:
            self._raise_stale(current.id, S.REVIEW, S.REVIEW, None, self._now(), review=review)
        subtask = Subtask.from_row(row)
        self._audit(
            Actor.REVIEWER,
            "review_interrupted",
            subtask=subtask,
            details={
                **(details or {}),
                "reason": reason,
                "attempts": attempts.model_dump(),
                "failure": "transient",
            },
        )
        return subtask

    def submit(
        self,
        subtask_id: str,
        lease: str,
        content: dict[str, Any],
        *,
        kind: str = "result",
        effect_position: int | None = None,
    ) -> Subtask:
        """Executor hands in its result: stores the artifact and moves RUNNING -> REVIEW atomically.

        If the lease is no longer valid nothing is stored.
        """
        with db.transaction(self.conn):
            attempt = (
                1
                + self.conn.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE subtask_id = ?", (subtask_id,)
                ).fetchone()[0]
            )
            subtask = self._apply(
                subtask_id,
                S.RUNNING,
                S.REVIEW,
                Actor.EXECUTOR,
                lease=lease,
                attempts=None,
                reason=None,
                paused_until=None,
                details={"artifact_attempt": attempt},
                action="submit",
            )
            if effect_position is not None:
                self._discard_handover_tail(
                    subtask_id, self.executions(subtask_id) - 1, effect_position
                )
            self.conn.execute(
                """INSERT INTO artifacts (id, subtask_id, attempt, kind, content_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    _new_id(),
                    subtask_id,
                    attempt,
                    kind,
                    json.dumps(content, ensure_ascii=False),
                    self._now(),
                ),
            )
        return subtask

    def decompose(self, subtask_id: str, lease: str, parts: list[SubtaskSpec]) -> list[Subtask]:
        """Split a running subtask into `parts` (ROADMAP 2.9b), atomically: RUNNING -> PENDING.

        The parts get the subtask's inputs, priority and dependencies (plus their own
        `depends_on`, indices into `parts`); the subtask then depends on all of them, so it runs
        again, to combine their results, once they are done. One level only: a part cannot be
        split, nor a subtask twice. Returns the parts.
        """
        return self._add_parts(subtask_id, lease, parts)

    def delegate(
        self,
        subtask_id: str,
        lease: str,
        parts: list[SubtaskSpec],
        note: str,
        *,
        effect_position: int | None = None,
        rounds: int = 1,
    ) -> list[Subtask]:
        """Pause a master while its ordinary subtasks do the work it handed them."""
        if not note.strip() or len(note) > 2000:
            raise ValueError("a delegation note must have 1 to 2000 characters")
        if not 2 <= len(parts) <= MAX_DELEGATED_PARTS:
            raise ValueError(f"a delegation needs 2 to {MAX_DELEGATED_PARTS} parts")
        return self._add_parts(
            subtask_id, lease, parts, note=note, effect_position=effect_position, rounds=rounds
        )

    def _add_parts(
        self,
        subtask_id: str,
        lease: str,
        parts: list[SubtaskSpec],
        *,
        note: str | None = None,
        effect_position: int | None = None,
        rounds: int = 1,
    ) -> list[Subtask]:
        TaskSpec(goal="parts", subtasks=parts)  # the same graph checks as a task
        if len(parts) < 2:
            raise ValueError("a split needs at least two parts")
        with db.transaction(self.conn):
            parent = self.get_subtask(subtask_id)
            if note is None:
                if parent.parent_id is not None or self.parts(subtask_id):
                    raise ValueError(f"subtask {subtask_id} cannot be split again")
            else:
                self._hold(subtask_id, lease)
            if note is not None and (
                not parent.master
                or parent.parent_id is not None
                or self.origin(parent.task_id) is not Origin.LOCAL
                or self.was_decomposed(subtask_id)
            ):
                raise ValueError("only a local, unsplit master may delegate")
            inherited = self.dependencies(subtask_id)
            first_seq = (
                1
                + self.conn.execute(
                    "SELECT MAX(seq) FROM subtasks WHERE task_id = ?", (parent.task_id,)
                ).fetchone()[0]
            )
            ids = [_new_id() for _ in parts]
            parent = self._apply(
                subtask_id,
                S.RUNNING,
                S.PENDING,
                Actor.EXECUTOR,
                lease=lease,
                details={"parts": ids}
                if note is None
                else {
                    "parts": ids,
                    "note": note,
                    "rounds": rounds,
                    "attempt": parent.attempts.quality,
                },
                action="decomposed" if note is None else "delegated",
            )
            if effect_position is not None:
                self._discard_handover_tail(
                    subtask_id, self.executions(subtask_id) - 1, effect_position
                )
            now = self._now()
            for offset, (part_id, part) in enumerate(zip(ids, parts, strict=True)):
                self.conn.execute(
                    """INSERT INTO subtasks (id, task_id, seq, description, acceptance_criteria,
                                             inputs_json, priority, kind, runs_code,
                                             knowledge_json, parent_id, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        part_id,
                        parent.task_id,
                        first_seq + offset,
                        part.description,
                        part.acceptance_criteria,
                        json.dumps(
                            {k: v for k, v in parent.inputs.items() if k != CHECK_KEY}
                            | part.inputs,
                            ensure_ascii=False,
                        ),
                        parent.priority if part.priority is None else part.priority,
                        parent.kind.value
                        if note is not None and "kind" not in part.model_fields_set
                        else part.kind.value,
                        int(part.runs_code),
                        # The parts are given what the subtask was: they do its work.
                        json.dumps(parent.knowledge, ensure_ascii=False),
                        subtask_id,
                        now,
                        now,
                    ),
                )
                deps = [*inherited, *(ids[i] for i in part.depends_on)]
                self.conn.executemany(
                    "INSERT INTO subtask_deps (subtask_id, depends_on) VALUES (?, ?)",
                    [(part_id, dep) for dep in deps],
                )
            self.conn.executemany(
                "INSERT INTO subtask_deps (subtask_id, depends_on) VALUES (?, ?)",
                [(subtask_id, part_id) for part_id in ids],
            )
            inherited_knowledge = [
                part.model_copy(update={"knowledge": parent.knowledge}) for part in parts
            ]
            self._context_chosen(parent.task_id, ids, inherited_knowledge, Actor.EXECUTOR)
            self._promote_ready()
        return [self.get_subtask(part_id) for part_id in ids]

    def extend(
        self,
        task_id: str,
        parts: list[SubtaskSpec],
        basis: list[str],
        actor: Actor = Actor.HUMAN,
        details: dict[str, Any] | None = None,
    ) -> list[str]:
        """Continue a task (ADR 0010): append `parts` after its last subtask, atomically, with
        the same graph checks as a task. A part that depends on no other part depends on the
        `basis` (the task's subtasks whose results the new work starts from), so it gets their
        results as usual. The last part becomes the task's final result. Nothing that was done
        changes. Returns the new subtasks' ids, in order."""
        TaskSpec(goal="continue", subtasks=parts)  # the same graph checks as a task
        with db.transaction(self.conn):
            task = self.conn.execute(
                "SELECT priority, origin FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise NotFoundError(f"no task {task_id}")
            if task["origin"] != Origin.LOCAL.value:
                raise ValueError("a job lent by desman-global is not continued here")
            if self.task_status(task_id) is TaskStatus.CANCELLED:
                raise ValueError(f"task {task_id} was cancelled")
            for subtask_id in basis:
                based = self.get_subtask(subtask_id)
                if based.task_id != task_id:
                    raise ValueError(f"subtask {subtask_id} is not of task {task_id}")
                if based.status is not S.DONE:  # the new work could never start
                    raise ValueError(f"subtask {subtask_id} is not done")
            first_seq = (
                1
                + self.conn.execute(
                    "SELECT MAX(seq) FROM subtasks WHERE task_id = ?", (task_id,)
                ).fetchone()[0]
            )
            ids = [_new_id() for _ in parts]
            now = self._now()
            for offset, (part_id, part) in enumerate(zip(ids, parts, strict=True)):
                self.conn.execute(
                    """INSERT INTO subtasks (id, task_id, seq, description, acceptance_criteria,
                                             inputs_json, priority, kind, runs_code,
                                             knowledge_json, master, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        part_id,
                        task_id,
                        first_seq + offset,
                        part.description,
                        part.acceptance_criteria,
                        json.dumps(part.inputs, ensure_ascii=False),
                        task["priority"] if part.priority is None else part.priority,
                        part.kind.value,
                        int(part.runs_code),
                        json.dumps(part.knowledge, ensure_ascii=False),
                        int(part.master),
                        now,
                        now,
                    ),
                )
                deps = [ids[i] for i in part.depends_on] or list(basis)
                self.conn.executemany(
                    "INSERT INTO subtask_deps (subtask_id, depends_on) VALUES (?, ?)",
                    [(part_id, dep) for dep in dict.fromkeys(deps)],
                )
            masters = [part_id for part_id, part in zip(ids, parts, strict=True) if part.master]
            # The task has work again: a hidden one is shown (only finished work is hidden).
            self.conn.execute("UPDATE tasks SET hidden_at = NULL WHERE id = ?", (task_id,))
            self._audit(
                actor,
                "task_extended",
                task_id=task_id,
                details={
                    **(details or {}),
                    "subtasks": ids,
                    "basis": basis,
                    **({"master": masters} if masters else {}),
                },
            )
            self._context_chosen(task_id, ids, parts, actor)
            self._promote_ready()
        return ids

    def was_decomposed(self, subtask_id: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM audit_log WHERE subtask_id = ? AND action = 'decomposed' LIMIT 1",
                (subtask_id,),
            ).fetchone()
            is not None
        )

    def worker_seen(self, owner: str, seconds: float) -> None:
        """A worker is alive for `seconds` more."""
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO workers (owner, seen_until) VALUES (?, ?) "
                "ON CONFLICT (owner) DO UPDATE SET seen_until = excluded.seen_until",
                (owner, db.to_iso(self.clock() + timedelta(seconds=seconds))),
            )

    def worker_gone(self, owner: str) -> None:
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM workers WHERE owner = ?", (owner,))

    def free_workers(self) -> int:
        """Workers alive now that hold no subtask and no review."""
        now = self._now()
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM workers WHERE seen_until > ? AND owner NOT IN ("
                "SELECT lease_owner FROM subtasks WHERE lease_owner IS NOT NULL AND lease_until > ? "
                "UNION SELECT review_owner FROM subtasks "
                "WHERE review_owner IS NOT NULL AND review_until > ?)",
                (now, now, now),
            ).fetchone()[0]
        )

    def delegations(self, subtask_id: str) -> int:
        return len(self.delegation_notes(subtask_id))

    def delegation_notes(self, subtask_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT details_json FROM audit_log WHERE subtask_id = ? "
            "AND action = 'delegated' ORDER BY seq",
            (subtask_id,),
        )
        details = (json.loads(row[0]) for row in rows)
        return [{"note": entry["note"], "parts": entry["parts"]} for entry in details]

    def delegated_rounds(self, subtask_id: str, attempt: int) -> int:
        """Tool rounds the delegations of this attempt cost: they do not come back. A retry by
        the person or the automaton resets the attempts, and with them this count."""
        row = self.conn.execute(
            "SELECT TOTAL(json_extract(details_json, '$.rounds')) FROM audit_log "
            "WHERE subtask_id = ? AND action = 'delegated' "
            "AND json_extract(details_json, '$.attempt') = ? AND seq > ("
            "SELECT COALESCE(MAX(seq), 0) FROM audit_log "
            "WHERE subtask_id = ? AND actor IN (?, ?) AND to_status = 'ready')",
            (subtask_id, attempt, subtask_id, Actor.HUMAN.value, Actor.AUTOMATON.value),
        ).fetchone()
        return int(row[0])

    def parts(self, subtask_id: str) -> list[str]:
        """Ids of the parts created by splitting or delegation, in order."""
        rows = self.conn.execute(
            "SELECT id FROM subtasks WHERE parent_id = ? ORDER BY seq", (subtask_id,)
        )
        return [row[0] for row in rows]

    def artifacts(self, subtask_id: str) -> list[sqlite3.Row]:
        """All artifacts of a subtask, oldest attempt first."""
        return self.conn.execute(
            "SELECT * FROM artifacts WHERE subtask_id = ? ORDER BY attempt", (subtask_id,)
        ).fetchall()

    def latest_artifact(self, subtask_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT content_json FROM artifacts WHERE subtask_id = ? ORDER BY attempt DESC LIMIT 1",
            (subtask_id,),
        ).fetchone()
        content: dict[str, Any] | None = json.loads(row[0]) if row else None
        return content

    def subtask_goal(self, subtask: Subtask) -> tuple[str, bool]:
        """Current request with original context, and whether this is the final step."""
        goal: str = self.find_task(subtask.task_id)["goal"]
        extension = self.conn.execute(
            "SELECT details_json FROM audit_log WHERE task_id = ? "
            "AND action = 'task_extended' ORDER BY seq DESC LIMIT 1",
            (subtask.task_id,),
        ).fetchone()
        if extension:
            details = json.loads(extension[0])
            ask = details.get("why") if "redo" in details else details.get("add")
            if isinstance(ask, str) and ask:
                goal = f"Original goal (context): {goal}\nCurrent continuation request: {ask}"
        row = self.conn.execute(
            "SELECT id FROM subtasks WHERE task_id = ? AND parent_id IS NULL "
            "ORDER BY seq DESC LIMIT 1",
            (subtask.task_id,),
        ).fetchone()
        return goal, bool(row and row[0] == subtask.id)

    def final_goal(self, subtask: Subtask) -> str | None:
        """Current request only for the step whose result becomes the task result."""
        goal, is_final = self.subtask_goal(subtask)
        return goal if is_final else None

    def final_result(self, task_id: str) -> dict[str, Any] | None:
        """The accepted result of the task's last subtask (the planner makes it produce the
        result of the goal); None until it is done, or when it was accepted without one."""
        row = self.conn.execute(
            """SELECT a.content_json FROM subtasks s
               JOIN artifacts a ON a.subtask_id = s.id AND a.attempt = s.accepted_attempt
               WHERE s.id = (SELECT id FROM subtasks
                             WHERE task_id = ? AND parent_id IS NULL ORDER BY seq DESC LIMIT 1)
                 AND s.status = 'done'""",
            (task_id,),
        ).fetchone()
        content: dict[str, Any] | None = json.loads(row[0]) if row else None
        return content

    def dependency_results(self, subtask_id: str) -> list[DependencyResult]:
        """Accepted results of the subtask's direct dependencies, in task order.

        Only the artifact the DONE verdict accepted is passed on (`accepted_attempt`), never a
        rejected attempt.
        """
        rows = self.conn.execute(
            """SELECT dep.id, dep.description, dep.parent_id IS d.subtask_id AS part,
                      json_type(dep.inputs_json, '$.document') IS NOT NULL AS document_notes,
                      CASE WHEN json_type(dep.inputs_json, '$.digest') = 'true'
                             AND json_type(dep.inputs_json, '$.document') = 'text'
                           THEN json_extract(dep.inputs_json, '$.document') END AS digest,
                      (SELECT a.content_json FROM artifacts a
                       WHERE a.subtask_id = dep.id AND a.attempt = dep.accepted_attempt)
                      AS content_json
               FROM subtask_deps d JOIN subtasks dep ON dep.id = d.depends_on
               WHERE d.subtask_id = ? AND dep.status = 'done'
               ORDER BY dep.seq""",
            (subtask_id,),
        ).fetchall()
        return [
            DependencyResult(
                subtask_id=r["id"],
                description=r["description"],
                content=json.loads(r["content_json"]) if r["content_json"] else None,
                digest=r["digest"],
                document_notes=bool(r["document_notes"]),
                part=bool(r["part"]),
            )
            for r in rows
        ]

    def last_feedback(self, subtask_id: str) -> Feedback | None:
        """Why the subtask was last sent back to READY: by the reviewer, the operator, or a
        quality failure of the executor itself (e.g. an unusable reply, which no reviewer saw).
        Interruptions are not feedback: they say nothing about the work."""
        rows = self.conn.execute(
            """SELECT actor, details_json FROM audit_log
               WHERE subtask_id = ? AND to_status = 'ready'
                 AND (actor IN ('reviewer', 'human', 'automaton')
                      OR (actor = 'executor'
                          AND json_extract(details_json, '$.failure') = 'quality'))
               ORDER BY seq DESC LIMIT 1""",
            (subtask_id,),
        ).fetchall()
        if not rows:
            return None
        details = json.loads(rows[0]["details_json"])
        text = details.get("cause") or details.get("reason")
        # A setup retry must ask afresh, including when the person repeats their note.
        ended = self.conn.execute(
            f"SELECT details_json FROM audit_log WHERE subtask_id = ? AND {_EXECUTION_ENDED} "
            "ORDER BY seq DESC LIMIT 1",
            (subtask_id,),
        ).fetchone()
        previous = json.loads(ended[0]) if ended else {}
        if previous.get("missing") == "search_engine":
            return Feedback(
                source="executor",
                text=(
                    f"Execution {self.executions(subtask_id)} stopped because whole-web search "
                    "had no engine. It was retried: check search again with the current setup."
                    + (f" Feedback: {text}" if text else "")
                ),
            )
        return Feedback(source=rows[0]["actor"], text=text) if text else None

    # ── Leases and recovery ──────────────────────────────────────────────────

    def heartbeat(
        self,
        subtask_id: str,
        lease: str,
        *,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        checkpoint: dict[str, Any] | None = None,
        effects: int | None = None,
        only_extend: bool = False,
    ) -> Subtask:
        """Extend the lease and, optionally, save a checkpoint in the same update. `effects` is
        how many tool calls the execution's journal had at the checkpoint (`effect_cursor`).

        Works while the claim is still this executor's (token matches), even if the deadline has
        just passed and nobody has requeued the subtask yet. Once it was requeued or reclaimed,
        raises StaleStateError: the executor must stop and drop its work.
        """
        deadline = "max(lease_until, ?)" if only_extend else "?"
        sets = [f"lease_until = {deadline}", "updated_at = ?"]
        if checkpoint is not None:
            sets.append("checkpoint_json = ?")
        with db.transaction(self.conn):
            # Deadline from after the write lock is acquired, or a slow lock wait could commit
            # an already expired lease that recover_expired() would immediately take away.
            lease_until = db.to_iso(self.clock() + timedelta(seconds=lease_seconds))
            params: list[Any] = [lease_until, self._now()]
            if checkpoint is not None:
                params.append(json.dumps(checkpoint, ensure_ascii=False))
            row = self.conn.execute(
                f"""UPDATE subtasks SET {", ".join(sets)}
                    WHERE id = ? AND status = 'running' AND lease_token = ? RETURNING *""",
                (*params, subtask_id, lease),
            ).fetchone()
            if row is None:
                self._raise_stale(subtask_id, S.RUNNING, S.RUNNING, lease, self._now())
            subtask = Subtask.from_row(row)
            if checkpoint is not None:
                # Plain heartbeats are not audited (too frequent). Checkpoints are, with their
                # content: the column only keeps the latest one, the audit log keeps them all.
                self._audit(
                    Actor.EXECUTOR,
                    "checkpoint",
                    subtask=subtask,
                    details={
                        "owner": subtask.lease_owner,
                        "checkpoint": checkpoint,
                        **({} if effects is None else {"effects": effects}),
                    },
                )
        return subtask

    def recover_expired(
        self,
        *,
        task_id: str | None = None,
        abandoned: Callable[[str], bool] | None = None,
    ) -> list[Subtask]:
        """Requeue RUNNING subtasks whose executor is gone: the lease ran out, or `abandoned`
        says its owner no longer exists (e.g. a process on this machine that was killed).

        Each recovery counts as a transient failure, so a subtask that keeps killing its executor
        ends up with the operator instead of looping forever. The checkpoint is kept, so the next
        executor resumes from it. Each task's own policy is charged, so any worker may recover
        any task. `abandoned` must only answer True when it is certain: a live executor that
        loses its lease has its work discarded.
        """
        scope, params = ("AND task_id = ?", (task_id,)) if task_id else ("", ())
        recovered: list[Subtask] = []
        with db.transaction(self.conn):
            now = self._now()
            rows = self.conn.execute(
                f"""SELECT * FROM subtasks WHERE status = 'running' {scope}
                    ORDER BY lease_until""",
                params,
            ).fetchall()
            for row in rows:
                stuck = Subtask.from_row(row)
                expired = stuck.lease_until is not None and stuck.lease_until < now
                gone = (
                    not expired
                    and abandoned is not None
                    and stuck.lease_owner is not None
                    and abandoned(stuck.lease_owner)
                )
                if not (expired or gone):
                    continue
                decision = decide(FailureKind.TRANSIENT, stuck.attempts, self.policy(stuck.task_id))
                why = (
                    f"lease expired at {stuck.lease_until}"
                    if expired
                    else f"lease owner {stuck.lease_owner} is gone"
                )
                recovered.append(
                    self._apply(
                        stuck.id,
                        S.RUNNING,
                        decision.status,
                        Actor.SCHEDULER,
                        # Taking a live lease: only this exact one (compare-and-swap on the token).
                        lease=stuck.lease_token if gone else None,
                        attempts=decision.attempts,
                        reason=f"{why}: {decision.reason}",
                        paused_until=None,
                        details={
                            "failure": FailureKind.TRANSIENT.value,
                            "lease": stuck.lease_token,
                        },
                        action="lease_expired" if expired else "lease_abandoned",
                        abandoned_lease=gone,
                    )
                )
        return recovered

    def sandbox_pause_reason(self, task_id: str, until: str) -> str | None:
        """The reason for a sandbox outage at the given pending retry time, if any."""
        row = self.conn.execute(
            """SELECT json_extract(a.details_json, '$.cause')
               FROM subtasks AS s JOIN audit_log AS a ON a.seq = (
                   SELECT MAX(seq) FROM audit_log
                   WHERE subtask_id = s.id AND to_status = 'paused'
               )
               WHERE s.task_id = ? AND s.status = 'paused' AND s.paused_until = ?
                 AND json_extract(a.details_json, '$.failure') = 'outage'
               ORDER BY a.seq LIMIT 1""",
            (task_id, until),
        ).fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def resume_due(self, *, task_id: str | None = None) -> list[Subtask]:
        """Resume PAUSED subtasks whose pause is over, back to where each one stopped."""
        scope, params = ("AND task_id = ?", (task_id,)) if task_id else ("", ())
        resumed: list[Subtask] = []
        with db.transaction(self.conn):
            now = self._now()
            rows = self.conn.execute(
                f"""SELECT id, resume_status FROM subtasks
                    WHERE task_id IN (SELECT id FROM tasks WHERE paused_at IS NULL) AND status = 'paused' AND (paused_until IS NULL OR paused_until <= ?) {scope}
                    ORDER BY paused_until""",
                (now, *params),
            ).fetchall()
            for row in rows:
                resumed.append(
                    self._apply(
                        row["id"],
                        S.PAUSED,
                        SubtaskStatus(row["resume_status"]),
                        Actor.SCHEDULER,
                        lease=None,
                        attempts=None,
                        reason="pause over",
                        paused_until=None,
                        details=None,
                        action="pause_over",
                    )
                )
        return resumed

    def pending_reviews(
        self, limit: int = 10, *, task_id: str | None = None, network: bool = True
    ) -> list[Subtask]:
        """Subtasks waiting for a verdict, most urgent first.

        Review needs no lease: it only reads the submitted result, and the verdict is a
        compare-and-swap from REVIEW. If a reviewer dies, the subtask simply stays here and is
        reviewed again without re-running the work. A reviewer reserves one first
        (`reserve_review`), so another worker does not spend a model call on the same verdict.
        """
        return self._queue("review", limit, task_id, network)

    def next_ready(self, *, task_id: str | None = None, network: bool = True) -> Subtask | None:
        """The READY subtask `claim` would take now, without taking it (another worker may)."""
        ready = self._queue("ready", 1, task_id, network)
        return ready[0] if ready else None

    def urgency(self, subtask: Subtask) -> int:
        """How urgent waiting `subtask` is now (`core.scheduler`)."""
        network = self.origin(subtask.task_id) is Origin.NETWORK
        return self.aging.urgency(
            subtask.priority, subtask.queued_at, db.parse_iso(self._now()), network=network
        )

    def rank(self, subtask: Subtask) -> tuple[int, int]:
        """Where waiting `subtask` stands in the order `claim` and `pending_reviews` use: the
        person's own work above the network's, then by urgency. Higher goes first."""
        own = self.origin(subtask.task_id) is not Origin.NETWORK
        return int(own), self.urgency(subtask)

    def _queue(self, status: str, limit: int, task_id: str | None, network: bool) -> list[Subtask]:
        scope, params = ("AND task_id = ?", (task_id,)) if task_id else ("", ())
        if not network:
            scope += f" AND NOT {NETWORK_SQL}"
        rows = self.conn.execute(
            f"""SELECT * FROM subtasks WHERE status = ? AND task_id IN (SELECT id FROM tasks WHERE paused_at IS NULL) {scope}
                ORDER BY {NETWORK_SQL}, {self.aging.urgency_sql()} DESC, queued_at, seq LIMIT ?""",
            (status, *params, self._now(), limit),
        ).fetchall()
        return [Subtask.from_row(r) for r in rows]

    def reserve_review(
        self,
        subtask_id: str,
        owner: str,
        *,
        seconds: int = DEFAULT_REVIEW_SECONDS,
        abandoned: Callable[[str], bool] | None = None,
    ) -> str | None:
        """Reserve the review of a subtask in REVIEW for `owner`: returns the reservation's
        token, None if it left REVIEW or another reviewer holds it. A reservation that ran out,
        or whose owner `abandoned` says is certainly gone, is taken over.

        The verdict passes the token (`review=` of `transition`/`record_failure`), like a lease:
        a reviewer whose reservation was taken over meanwhile cannot decide any more. Every
        reservation gets a new token, even renewed by the same owner. Not a status change, so
        not audited (like a heartbeat): the verdict is. It ends with the verdict, or with
        `release_review`."""
        with db.transaction(self.conn):
            now = self._now()
            row = self.conn.execute(
                "SELECT status, review_owner, review_until FROM subtasks WHERE id = ?",
                (subtask_id,),
            ).fetchone()
            if (
                row is None
                or row["status"] != S.REVIEW.value
                or self.find_task(self.get_subtask(subtask_id).task_id)["paused_at"] is not None
            ):
                return None
            holder = row["review_owner"]
            if (
                holder is not None
                and holder != owner
                and row["review_until"] >= now
                and not (abandoned is not None and abandoned(holder))
            ):
                return None
            until = db.to_iso(self.clock() + timedelta(seconds=seconds))
            token = _new_id()
            self.conn.execute(
                """UPDATE subtasks SET review_owner = ?, review_until = ?, review_token = ?
                   WHERE id = ? AND status = 'review'""",
                (owner, until, token, subtask_id),
            )
        return token

    def extend_review(self, subtask_id: str, token: str, seconds: int) -> None:
        """Ensure this reservation covers a call, without shortening it or changing its token."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            until = db.to_iso(self.clock() + timedelta(seconds=seconds))
            updated = self.conn.execute(
                """UPDATE subtasks SET review_until = max(review_until, ?)
                   WHERE id = ? AND status = 'review' AND review_token = ?""",
                (until, subtask_id, token),
            )
            if updated.rowcount != 1:
                self._raise_stale(subtask_id, S.REVIEW, S.REVIEW, None, self._now(), review=token)

    def release_review(self, subtask_id: str, token: str) -> None:
        """End the reservation `token` of a review that was not finished (e.g. interrupted);
        a reservation taken over meanwhile is not touched."""
        with db.transaction(self.conn):
            self.conn.execute(
                """UPDATE subtasks SET review_owner = NULL, review_until = NULL,
                                      review_token = NULL
                   WHERE id = ? AND review_token = ?""",
                (subtask_id, token),
            )

    def sweep(
        self,
        *,
        task_id: str | None = None,
        abandoned: Callable[[str], bool] | None = None,
    ) -> tuple[list[Subtask], list[Subtask]]:
        """Scheduler housekeeping: (requeued or escalated expired leases, resumed pauses). Each
        task's own policy applies, so a sweep of every task (`task_id` None) is fair to all."""
        recovered = self.recover_expired(task_id=task_id, abandoned=abandoned)
        return recovered, self.resume_due(task_id=task_id)

    # ── Side effects (core/effects.py) ───────────────────────────────────────

    def unfit_providers(self, task_id: str) -> set[str]:
        """The models an execution of the task found unable to answer (`unfit_provider` in its
        `execution_failed` entry, or in `model_unfit` when a lineup moved past it within the
        attempt: `provider/model`, or a provider's name). Read from the
        audit, so a resumed run does not ask them again either; by label, so a model that is new
        to the task is still tried."""
        rows = self.conn.execute(
            """SELECT DISTINCT json_extract(details_json, '$.unfit_provider') FROM audit_log
               WHERE task_id = ? AND action IN ('execution_failed', 'model_unfit')
                 AND json_extract(details_json, '$.unfit_provider') IS NOT NULL""",
            (task_id,),
        ).fetchall()
        return {str(r[0]) for r in rows}

    def executions(self, subtask_id: str) -> int:
        """How many executions of the subtask have ended with something to judge: a result, a
        split, a delegation, a quality failure or a missing-engine escalation. An interrupted
        one (crash, lost lease, provider error, limits) has not ended: the next run continues
        it, so its effects are replayed."""
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM audit_log WHERE subtask_id = ? AND {_EXECUTION_ENDED}",
            (subtask_id,),
        ).fetchone()
        count: int = row[0]
        return count

    def accepted_execution(self, subtask: Subtask) -> int | None:
        """Map the accepted artifact's attempt back to its zero-based tool execution."""
        if subtask.status is not S.DONE or subtask.accepted_attempt is None:
            return None
        rows = self.conn.execute(
            f"SELECT action, details_json FROM audit_log "
            f"WHERE subtask_id = ? AND {_EXECUTION_ENDED} ORDER BY seq",
            (subtask.id,),
        )
        for execution, (action, details) in enumerate(rows):
            if (
                action == "submit"
                and json.loads(details).get("artifact_attempt") == subtask.accepted_attempt
            ):
                return execution
        return None

    def handover_executions(self, subtask_id: str, execution: int) -> range:
        """The executions whose hand-over requests count (ADR 0023): only the one that handed in
        the accepted result. A master resumed after a delegation does not see its earlier
        requests (continuations leave them out) and is told to make them again, so they are void
        too."""
        return range(0) if execution < 0 else range(execution, execution + 1)

    def execution_starts(self, subtask_id: str, execution: int) -> int:
        """Number of recorded starts for this execution, including interrupted invocations."""
        row = self.conn.execute(
            """SELECT COUNT(*) FROM audit_log WHERE subtask_id = ? AND action = 'attempt_started'
               AND json_extract(details_json, '$.execution') = ?""",
            (subtask_id, execution),
        ).fetchone()
        count: int = row[0]
        return count

    def effect_cursor(self, subtask_id: str) -> int:
        """Where the current execution's journal resumes: the number of calls it had at the
        latest checkpoint of this execution (0 without one). The executor resumes from that
        checkpoint and skips those calls, so the replay must skip them too."""
        row = self.conn.execute(
            f"""SELECT json_extract(details_json, '$.effects') FROM audit_log
                WHERE subtask_id = :id AND action = 'checkpoint'
                  AND seq > (SELECT COALESCE(MAX(seq), 0) FROM audit_log
                             WHERE subtask_id = :id AND {_EXECUTION_ENDED})
                ORDER BY seq DESC LIMIT 1""",
            {"id": subtask_id},
        ).fetchone()
        cursor: int = row[0] if row is not None and row[0] is not None else 0
        return cursor

    def effects(self, subtask_id: str, execution: int) -> list[sqlite3.Row]:
        """The journal of one execution, in call order."""
        return self.conn.execute(
            "SELECT * FROM effects WHERE subtask_id = ? AND execution = ? ORDER BY ordinal",
            (subtask_id, execution),
        ).fetchall()

    def completed_effects(self, task_id: str, tool: str) -> list[str]:
        """Completed results of a tool across the task's execution journals."""
        return [
            row[0]
            for row in self.conn.execute(
                """SELECT e.result_json FROM effects e JOIN subtasks s ON s.id = e.subtask_id
                   WHERE s.task_id = ? AND e.tool = ? AND e.state = 'done'""",
                (task_id, tool),
            )
        ]

    def web_seen_texts(self, task_id: str, web_tools: tuple[str, ...]) -> WebTexts:
        """What core/webguard.py weighs a URL against, as stored (JSON values undecoded)."""
        plan = [
            row[0]
            for row in self.conn.execute(
                """SELECT goal FROM tasks WHERE id = ?
                   UNION ALL SELECT description FROM subtasks WHERE task_id = ?
                   UNION ALL SELECT acceptance_criteria FROM subtasks WHERE task_id = ?
                   UNION ALL SELECT inputs_json FROM subtasks WHERE task_id = ?""",
                (task_id, task_id, task_id, task_id),
            )
        ]
        notes = [  # what the person typed when sending a subtask back (`last_feedback`)
            row[0]
            for row in self.conn.execute(
                """SELECT coalesce(json_extract(a.details_json, '$.cause'),
                                   json_extract(a.details_json, '$.reason'))
                   FROM audit_log a JOIN subtasks s ON s.id = a.subtask_id
                   WHERE s.task_id = ? AND a.actor = 'human' AND a.to_status = 'ready'""",
                (task_id,),
            )
            if isinstance(row[0], str)
        ]
        personal = [row[0] for row in self.conn.execute("SELECT text FROM personal_nodes")]
        results = [  # every attempt's result and checkpoint: an executor may see them all
            row[0]
            for row in self.conn.execute(
                """SELECT a.content_json FROM artifacts a JOIN subtasks s ON s.id = a.subtask_id
                   WHERE s.task_id = ?
                   UNION ALL SELECT checkpoint_json FROM subtasks
                   WHERE task_id = ? AND checkpoint_json IS NOT NULL""",
                (task_id, task_id),
            )
        ]
        marks = ", ".join("?" for _ in web_tools)
        web = [
            (row[0], row[1])
            for row in self.conn.execute(
                # Calls a rerun replaced were still seen by the model (it may continue from
                # them): they count as much as the journal's own.
                f"""SELECT e.tool, e.result_json FROM effects e
                    JOIN subtasks s ON s.id = e.subtask_id
                    WHERE s.task_id = ? AND e.tool IN ({marks}) AND e.state = 'done'
                      AND json_extract(e.result_json, '$.ok') = 1
                    UNION ALL
                    SELECT d.tool, d.result_json FROM discarded_effects d
                    JOIN subtasks s ON s.id = d.subtask_id
                    WHERE s.task_id = ? AND d.tool IN ({marks})
                      AND json_extract(d.result_json, '$.ok') = 1""",
                (task_id, *web_tools, task_id, *web_tools),
            )
        ]
        return WebTexts(person=plan + notes, private=plan + notes + results + personal, web=web)

    def _discard_handover_tail(self, subtask_id: str, execution: int, ordinal: int) -> None:
        """Hand-over requests (ADR 0023) the final run never reached: an interrupted run's tail
        past the position the execution ended at. Only make_folder/place_file rows: they count
        only when the accepted result made them. Inside the caller's transaction."""
        self.conn.execute(
            """INSERT INTO discarded_effects
               SELECT subtask_id, execution, ordinal, tool, result_json, finished_at,
                      continuation_json
               FROM effects WHERE subtask_id = ? AND execution = ? AND ordinal >= ?
               AND tool IN ('make_folder', 'place_file')
               AND state = 'done' AND json_extract(result_json, '$.ok') = 1""",
            (subtask_id, execution, ordinal),
        )
        self.conn.execute(
            """DELETE FROM effects WHERE subtask_id = ? AND execution = ? AND ordinal >= ?
               AND tool IN ('make_folder', 'place_file')""",
            (subtask_id, execution, ordinal),
        )

    def start_effect(
        self,
        subtask_id: str,
        lease: str,
        execution: int,
        ordinal: int,
        tool: str,
        key: str,
        *,
        continuation: dict[str, str] | None = None,
    ) -> None:
        """Record the intent to make call `ordinal` while the lease is still held. The calls the
        journal had from `ordinal` on belonged to a run that went differently: they are dropped
        (successful results remain available for continuation)."""
        with db.transaction(self.conn):
            self._hold(subtask_id, lease)
            self.conn.execute(
                """INSERT INTO discarded_effects
                   SELECT subtask_id, execution, ordinal, tool, result_json, finished_at,
                          continuation_json
                   FROM effects WHERE subtask_id = ? AND execution = ? AND ordinal >= ?
                   AND state = 'done' AND json_extract(result_json, '$.ok') = 1""",
                (subtask_id, execution, ordinal),
            )
            self.conn.execute(
                "DELETE FROM effects WHERE subtask_id = ? AND execution = ? AND ordinal >= ?",
                (subtask_id, execution, ordinal),
            )
            self.conn.execute(
                """INSERT INTO effects (subtask_id, execution, ordinal, tool, key, lease_token,
                                        state, started_at, continuation_json)
                   VALUES (?, ?, ?, ?, ?, ?, 'started', ?, ?)""",
                (
                    subtask_id,
                    execution,
                    ordinal,
                    tool,
                    key,
                    lease,
                    self._now(),
                    json.dumps(continuation) if continuation is not None else None,
                ),
            )

    def adopt_effect(self, subtask_id: str, lease: str, execution: int, ordinal: int) -> None:
        """Take over an interrupted call to run it again (the tool says that is safe)."""
        with db.transaction(self.conn):
            self._hold(subtask_id, lease)
            self.conn.execute(
                """UPDATE effects SET lease_token = ?, started_at = ?
                   WHERE subtask_id = ? AND execution = ? AND ordinal = ? AND state = 'started'""",
                (lease, self._now(), subtask_id, execution, ordinal),
            )

    def finish_effect(
        self,
        subtask_id: str,
        lease: str,
        execution: int,
        ordinal: int,
        result: dict[str, Any],
        *,
        interrupted: bool = False,
    ) -> bool:
        """Record what a started call returned. Not the lease's call any more (it was taken
        over after the lease was lost): nothing changes and False is returned.

        With `interrupted`, `lease` is the new holder's and the call is one an earlier run
        started and never finished: `result` is what replays of it will return from now on."""
        with db.transaction(self.conn):
            if interrupted:
                self._hold(subtask_id, lease)
            row = self.conn.execute(
                f"""UPDATE effects SET state = ?, result_json = ?, finished_at = ?
                    WHERE subtask_id = ? AND execution = ? AND ordinal = ? AND state = 'started'
                      {"" if interrupted else "AND lease_token = ?"}
                    RETURNING 1""",
                (
                    "interrupted" if interrupted else "done",
                    json.dumps(result, ensure_ascii=False),
                    self._now(),
                    subtask_id,
                    execution,
                    ordinal,
                    *(() if interrupted else (lease,)),
                ),
            ).fetchone()
        return row is not None

    def _hold(self, subtask_id: str, lease: str) -> None:
        """Raise StaleStateError unless `lease` still holds the subtask. Needs a transaction."""
        held = self.conn.execute(
            "SELECT 1 FROM subtasks WHERE id = ? AND status = 'running' AND lease_token = ?",
            (subtask_id, lease),
        ).fetchone()
        if held is None:
            self._raise_stale(subtask_id, S.RUNNING, S.RUNNING, lease, self._now())

    def _apply(
        self,
        subtask_id: str,
        src: SubtaskStatus,
        dst: SubtaskStatus,
        actor: Actor,
        *,
        lease: str | None = None,
        attempts: Attempts | None = None,
        reason: str | None = None,
        paused_until: str | None = None,
        details: dict[str, Any] | None = None,
        action: str = "transition",
        abandoned_lease: bool = False,
        expected_version: int | None = None,
        review: str | None = None,
    ) -> Subtask:
        """Compare-and-swap status change plus audit entry. Needs a transaction.

        `abandoned_lease` lets the scheduler take back the live lease `lease` because its owner
        is gone; only recover_expired sets it, after asking its `abandoned` predicate.

        Every status change except claiming goes through here, including the ones the store makes
        on its own (readiness, blocking, unblocking): one place checks the state machine, keeps
        lease/pause fields consistent and writes the audit entry.
        """
        if dst is S.RUNNING:
            raise ValueError("use claim() to start running a subtask")
        check_transition(src, dst, actor)
        if src is S.RUNNING and actor is Actor.EXECUTOR and lease is None:
            raise ValueError("executor must pass lease= (the token from claim()) to leave RUNNING")

        now = self._now()
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [dst.value, now]
        if src is S.RUNNING:
            sets += ["lease_owner = NULL", "lease_token = NULL", "lease_until = NULL"]
        if src is S.REVIEW:
            sets += ["review_owner = NULL", "review_until = NULL", "review_token = NULL"]
        if dst is S.PAUSED:
            if paused_until is None:
                paused_until = db.to_iso(self.clock() + timedelta(seconds=DEFAULT_PAUSE_SECONDS))
            else:
                paused_until = db.normalize_iso(paused_until)  # may come from a provider
            sets += ["resume_status = ?", "paused_until = ?"]
            params += [(S.READY if src is S.RUNNING else S.REVIEW).value, paused_until]
        if src is S.PAUSED:
            sets += ["resume_status = NULL", "paused_until = NULL"]
        # Waiting starts over in each queue it joins (core/scheduler.py ages it from here).
        sets.append("queued_at = ?")
        params.append(now if dst in (S.READY, S.REVIEW) else None)
        if actor in (Actor.HUMAN, Actor.AUTOMATON) and dst is S.READY:
            attempts = Attempts()
        if attempts is not None:
            sets += ["attempts_quality = ?", "attempts_transient = ?"]
            params += [attempts.quality, attempts.transient]
        if dst is S.DONE:
            sets.append("accepted_attempt = ?")
            params.append(self._accepted_attempt(subtask_id, src))

        where = ["id = ?", "status = ?"]
        params += [subtask_id, src.value]
        if src is S.RUNNING and lease is not None:
            where.append("lease_token = ?")
            params.append(lease)
        if src is S.REVIEW and actor is Actor.REVIEWER:
            where.append("review_token IS ?")  # the current reservation, or none at all
            params.append(review)
        if src is S.RUNNING and actor is Actor.SCHEDULER and not abandoned_lease:
            where.append("lease_until < ?")  # never take a live lease away
            params.append(now)
        if expected_version is not None:
            where.append(
                """NOT EXISTS (SELECT 1 FROM audit_log WHERE subtask_id = subtasks.id
                               AND to_status IS NOT NULL AND seq > ?)"""
            )
            params.append(expected_version)
        if src is S.PAUSED and actor is not Actor.HUMAN:
            # The scheduler resumes where it stopped, once the pause is over. The operator may
            # decide at any time (cancel a paused task, retry it now).
            where.append("resume_status = ?")
            where.append("(paused_until IS NULL OR paused_until <= ?)")
            params += [dst.value, now]

        before = self.conn.execute(
            "SELECT lease_owner FROM subtasks WHERE id = ?", (subtask_id,)
        ).fetchone()
        row = self.conn.execute(
            f"UPDATE subtasks SET {', '.join(sets)} WHERE {' AND '.join(where)} RETURNING *",
            params,
        ).fetchone()
        if row is None:
            self._raise_stale(
                subtask_id, src, dst, lease, now, expected_version, actor, review=review
            )
        subtask = Subtask.from_row(row)

        audit_details = dict(details or {})
        if reason:
            audit_details["reason"] = reason
        if src is S.RUNNING and before is not None:
            audit_details["owner"] = before["lease_owner"]
        if attempts is not None:
            audit_details["attempts"] = attempts.model_dump()
        self._audit(
            actor,
            action,
            subtask=subtask,
            from_status=src,
            to_status=dst,
            details=audit_details,
        )
        if dst in (S.FAILED, S.CANCELLED):
            self._block_dependents(subtask_id)
        if src is S.FAILED:
            self._unblock_dependents(actor)
        if dst is S.DONE or src is S.FAILED:
            self._promote_ready()
        return subtask

    def _accepted_attempt(self, subtask_id: str, src: SubtaskStatus) -> int | None:
        """The artifact a DONE verdict accepts.

        The reviewer accepts what it reviewed: the latest attempt. The operator resolving an
        escalation accepts the latest attempt only if it was under review when escalated; if the
        executor escalated (e.g. after earlier attempts were rejected), the latest artifact is a
        rejected one and nothing is accepted - the subtask was done by other means.
        """
        latest: int | None = self.conn.execute(
            "SELECT MAX(attempt) FROM artifacts WHERE subtask_id = ?", (subtask_id,)
        ).fetchone()[0]
        if src is S.REVIEW:
            return latest
        escalated_from = self.conn.execute(
            """SELECT from_status FROM audit_log
               WHERE subtask_id = ? AND to_status = 'needs_human' ORDER BY seq DESC LIMIT 1""",
            (subtask_id,),
        ).fetchone()
        return latest if escalated_from and escalated_from[0] == S.REVIEW.value else None

    def _raise_stale(
        self,
        subtask_id: str,
        src: SubtaskStatus,
        dst: SubtaskStatus,
        lease: str | None,
        now: str,
        expected_version: int | None = None,
        actor: Actor | None = None,
        *,
        review: str | None = None,
    ) -> NoReturn:
        current = self.get_subtask(subtask_id)
        if current.status is not src:
            raise StaleStateError(
                f"subtask {subtask_id} is {current.status}, expected {src} (wanted -> {dst})"
            )
        if expected_version is not None and self.status_version(subtask_id) > expected_version:
            raise StaleStateError(
                f"subtask {subtask_id} changed since version {expected_version} "
                f"(now {self.status_version(subtask_id)}), although it is {src} again"
            )
        if src is S.RUNNING and lease is not None and current.lease_token != lease:
            raise StaleStateError(
                f"subtask {subtask_id}: lease {lease} is no longer valid "
                f"(now held by {current.lease_owner})"
            )
        if src is S.REVIEW:
            what = "reservation is no longer current" if review else "is reserved"
            raise StaleStateError(
                f"subtask {subtask_id}: its review {what} (now held by {current.review_owner})"
            )
        if src is S.RUNNING:
            raise StaleStateError(
                f"subtask {subtask_id} is leased to {current.lease_owner} "
                f"until {current.lease_until} (now {now})"
            )
        if src is S.PAUSED and actor is Actor.HUMAN:  # nothing else could have stopped it
            raise StaleStateError(f"subtask {subtask_id} changed meanwhile (wanted -> {dst})")
        if current.resume_status is not dst:
            raise StaleStateError(
                f"subtask {subtask_id} paused to resume as {current.resume_status}, not {dst}"
            )
        raise PauseNotOverError(
            f"subtask {subtask_id} is paused until {current.paused_until} (now {now})"
        )

    def _block_dependents(self, subtask_id: str) -> None:
        """PENDING -> BLOCKED for everything downstream of a failed or cancelled subtask.

        The audit names the root cause, not the immediate parent: that is what needs fixing.
        """
        frontier = [subtask_id]
        while frontier:
            placeholders = ", ".join("?" for _ in frontier)
            ids = [
                r[0]
                for r in self.conn.execute(
                    f"""SELECT DISTINCT s.id FROM subtasks s JOIN subtask_deps d ON d.subtask_id = s.id
                        WHERE s.status = 'pending' AND d.depends_on IN ({placeholders})""",
                    frontier,
                )
            ]
            for dependent in ids:
                self._apply(
                    dependent,
                    S.PENDING,
                    S.BLOCKED,
                    Actor.SCHEDULER,
                    details={"cause": subtask_id},
                    action="dependency_failed",
                )
            frontier = ids

    def _unblock_dependents(self, actor: Actor) -> None:
        """BLOCKED -> PENDING where no dependency is failed, cancelled or blocked any more.

        Runs as part of the operator reviving a failed subtask, hence the operator's authority.
        Repeats so that a whole blocked chain comes back, not just its first link.
        """
        while ids := [
            r[0]
            for r in self.conn.execute(
                """SELECT id FROM subtasks s WHERE status = 'blocked' AND NOT EXISTS (
                       SELECT 1 FROM subtask_deps d JOIN subtasks dep ON dep.id = d.depends_on
                       WHERE d.subtask_id = s.id
                         AND dep.status IN ('failed', 'cancelled', 'blocked'))"""
            )
        ]:
            for subtask_id in ids:
                self._apply(subtask_id, S.BLOCKED, S.PENDING, actor, action="dependency_revived")

    def _promote_ready(self) -> None:
        """PENDING -> READY for every subtask whose dependencies are all DONE. Needs a transaction."""
        ids = [
            r[0]
            for r in self.conn.execute(
                """SELECT id FROM subtasks s WHERE status = 'pending' AND NOT EXISTS (
                       SELECT 1 FROM subtask_deps d JOIN subtasks dep ON dep.id = d.depends_on
                       WHERE d.subtask_id = s.id AND dep.status != 'done')"""
            )
        ]
        for subtask_id in ids:
            self._apply(subtask_id, S.PENDING, S.READY, Actor.SCHEDULER, action="dependencies_met")

    # ── Audit ────────────────────────────────────────────────────────────────

    def audit_log(self, task_id: str) -> list[sqlite3.Row]:
        """Full history of a task and its subtasks, in order."""
        return self.conn.execute(TASK_HISTORY_SQL, {"task": task_id}).fetchall()

    def note(
        self, subtask_id: str, actor: Actor, action: str, details: dict[str, Any] | None = None
    ) -> None:
        """Record something that happened to a subtask without changing it (e.g. work that was
        thrown away because its lease was lost), so the history explains every outcome."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            self._audit(actor, action, subtask=self.get_subtask(subtask_id), details=details)

    def note_task(
        self, task_id: str, actor: Actor, action: str, details: dict[str, Any] | None = None
    ) -> None:
        """Record something that happened to a whole task without changing it (e.g. DESMAN
        proposed to continue it, ADR 0010)."""
        with nullcontext(self.conn) if self.conn.in_transaction else db.transaction(self.conn):
            self._audit(actor, action, task_id=task_id, details=details)

    def continuation_proposed(self, task_id: str) -> bool:
        """DESMAN already proposed to continue this task: it is not proposed again."""
        return self.proposed(task_id, "continuation_proposed")

    def proposed(self, task_id: str, action: str) -> bool:
        """The task's audit has a note `action` (a proposal made once per task)."""
        row = self.conn.execute(
            "SELECT 1 FROM audit_log WHERE task_id = ? AND action = ?", (task_id, action)
        ).fetchone()
        return row is not None

    def _audit(
        self,
        actor: Actor,
        action: str,
        *,
        task_id: str | None = None,
        subtask: Subtask | None = None,
        from_status: SubtaskStatus | None = None,
        to_status: SubtaskStatus | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self._write_audit(
            actor,
            action,
            task_id=subtask.task_id if subtask else task_id,
            subtask_id=subtask.id if subtask else None,
            from_status=from_status,
            to_status=to_status,
            details=details,
        )

    def _write_audit(
        self,
        actor: Actor,
        action: str,
        *,
        task_id: str | None,
        subtask_id: str | None,
        from_status: SubtaskStatus | None = None,
        to_status: SubtaskStatus | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            """INSERT INTO audit_log (ts, task_id, subtask_id, actor, action, from_status,
                                      to_status, details_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                self._now(),
                task_id,
                subtask_id,
                actor.value,
                action,
                from_status.value if from_status else None,
                to_status.value if to_status else None,
                json.dumps(details or {}, ensure_ascii=False),
            ),
        )
