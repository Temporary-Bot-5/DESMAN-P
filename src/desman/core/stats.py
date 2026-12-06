"""How well DESMAN works (ROADMAP 5.2): what `desman stats` shows, read from what is already
kept: subtasks, the audit log and the call log. Nothing new is recorded for it.

A window (`since`) counts what *happened* in it: tasks created, attempts started, verdicts,
failures and model calls made since then. The subtask counts are of the tasks created in the
window, as they are now. Everything is read in one snapshot.

The Improvement Analyst (5.4) and model choice (4.5) are meant to read the same numbers, so
they are plain data: `as_json()` is what `--json` prints.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from desman.core import db
from desman.core.retry import Strategy
from desman.core.states import SubtaskStatus, TaskStatus, derive_task_status

S = SubtaskStatus


@dataclass(frozen=True)
class SubtaskCounts:
    total: int = 0
    done: int = 0
    first_try: int = 0
    """Done after a single attempt, accepted by the reviewer (not by the operator)."""
    retried: int = 0
    """Took more than one attempt, however they ended."""
    escalated: int = 0
    """Reached needs_human at least once: the operator had to decide."""
    split: int = 0
    """Subtasks split after retries (their parts are counted too)."""
    delegated: int = 0
    """Subtasks that delegated parts to the cluster."""


@dataclass(frozen=True)
class StrategyUse:
    """Attempts made a given way (`retry.Strategy`) and how many of them the reviewer accepted."""

    strategy: str
    started: int
    accepted: int


@dataclass(frozen=True)
class RoleUse:
    role: str
    """`calls.Role`, or "other" for calls made for no role (e.g. `desman keys check`)."""
    calls: int
    failed: int
    prompt_tokens: int
    completion_tokens: int


@dataclass(frozen=True)
class ModelUse:
    provider: str
    model: str
    calls: int
    failed: int
    limited: int
    """Calls that hit a rate limit or quota."""
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    """Average over its calls."""


@dataclass(frozen=True)
class ModeUse:
    tasks: int = 0
    done: int = 0
    escalated: int = 0
    calls: int = 0
    failed_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    subtasks: int = 0


@dataclass(frozen=True)
class Stats:
    since: str | None
    """The window's start, None for all time."""
    tasks: dict[str, int] = field(default_factory=dict)
    """Tasks created in the window, by `TaskStatus` now."""
    subtasks: SubtaskCounts = field(default_factory=SubtaskCounts)
    strategies: list[StrategyUse] = field(default_factory=list)
    reviews: dict[str, int] = field(default_factory=dict)
    """Verdicts (accept, retry, escalate) and reviews that failed to give one ("failed"):
    those that cost an attempt and those to be tried again (`review_interrupted`)."""
    failures: dict[str, int] = field(default_factory=dict)
    """Failed attempts and reviews, by `FailureKind`."""
    roles: list[RoleUse] = field(default_factory=list)
    models: list[ModelUse] = field(default_factory=list)
    modes: dict[str, ModeUse] = field(
        default_factory=lambda: {"master": ModeUse(), "cluster": ModeUse()}
    )
    """Task cohorts by creation time, with calls attributed to those tasks."""

    def as_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def empty(self) -> bool:
        """Nothing happened in the window: no task created, no attempt, review, failure or
        model call (an older task may still have been worked on in it)."""
        return not (
            self.tasks
            or self.subtasks.total
            or self.strategies
            or self.reviews
            or self.failures
            or self.roles
        )


def collect(
    conn: sqlite3.Connection, since: datetime | None = None, *, skip: str | None = None
) -> Stats:
    """`skip`: leave out the tasks created for this purpose (`task_created` details), e.g. the
    Improvement Analyst's own, so its totals describe the work it studies."""
    start = None if since is None else db.to_iso(since)
    w = _Window(start, skip)
    with db.read_snapshot(conn):
        tasks, modes = _tasks(conn, w)
        return Stats(
            since=start,
            tasks=tasks,
            modes=modes,
            subtasks=_subtasks(conn, w),
            strategies=_strategies(conn, w),
            reviews=_reviews(conn, w),
            failures=_failures(conn, w),
            roles=_roles(conn, w),
            models=_models(conn, w),
        )


@dataclass(frozen=True)
class _Window:
    start: str | None
    skip: str | None

    def where(self, column: str, task: str) -> tuple[str, list[str]]:
        """SQL for: `column` (a time) in the window, `task` (a task id) not skipped."""
        parts, args = [], []
        if self.start is not None:
            parts.append(f"{column} >= ?")
            args.append(self.start)
        if self.skip is not None:
            parts.append(
                f"({task} IS NULL OR {task} NOT IN (SELECT task_id FROM audit_log "
                "WHERE action = 'task_created' AND json_extract(details_json, '$.purpose') = ?))"
            )
            args.append(self.skip)
        return (" AND ".join(parts) or "1"), args


def _tasks(conn: sqlite3.Connection, w: _Window) -> tuple[dict[str, int], dict[str, ModeUse]]:
    where, args = w.where("t.created_at", "t.id")
    statuses: dict[str, list[SubtaskStatus]] = {}
    masters: set[str] = set()
    operator_tasks: set[str] = set()
    for task_id, value, master, own_work in conn.execute(
        f"""SELECT t.id, s.status, s.master AND s.parent_id IS NULL,
                   t.origin = 'local' AND NOT EXISTS (
                       SELECT 1 FROM audit_log a
                       WHERE a.task_id = t.id AND a.action = 'task_created'
                         AND (json_type(a.details_json, '$.purpose') IS NOT NULL
                              OR json_type(a.details_json, '$.summarises') IS NOT NULL
                              OR json_type(a.details_json, '$.benchmark') IS NOT NULL)
                   )
            FROM tasks t LEFT JOIN subtasks s ON s.task_id = t.id WHERE {where}""",
        args,
    ):
        statuses.setdefault(task_id, [])
        if value is not None:
            statuses[task_id].append(SubtaskStatus(value))
        if master:
            masters.add(task_id)
        if own_work:
            operator_tasks.add(task_id)
    usage = {
        row["id"]: row
        for row in conn.execute(
            f"""SELECT t.id,
                       EXISTS (SELECT 1 FROM audit_log a
                               WHERE a.task_id = t.id AND a.to_status = 'needs_human') AS escalated,
                       COUNT(c.seq) AS calls, SUM(c.error_kind IS NOT NULL) AS failed_calls,
                       COALESCE(SUM(c.prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(c.completion_tokens), 0) AS completion_tokens
                FROM tasks t LEFT JOIN model_calls c ON c.task_id = t.id
                WHERE {where} GROUP BY t.id""",
            args,
        )
    }
    counts: Counter[str] = Counter()
    totals: dict[str, Counter[str]] = {"master": Counter(), "cluster": Counter()}
    for task_id, subtasks in statuses.items():
        status = derive_task_status(subtasks)
        counts[status.value] += 1
        if task_id not in operator_tasks:
            continue
        group = totals["master" if task_id in masters else "cluster"]
        group["tasks"] += 1
        group["done"] += status is TaskStatus.DONE
        group["subtasks"] += len(subtasks)
        for name in ("escalated", "calls", "failed_calls", "prompt_tokens", "completion_tokens"):
            group[name] += usage[task_id][name]
    return (
        {status.value: counts[status.value] for status in TaskStatus if counts[status.value]},
        {name: ModeUse(**group) for name, group in totals.items()},
    )


def _subtasks(conn: sqlite3.Connection, w: _Window) -> SubtaskCounts:
    where, args = w.where("t.created_at", "t.id")
    row = conn.execute(
        f"""
        WITH subs AS (
            SELECT s.id, s.status,
                   (SELECT COUNT(*) FROM audit_log a
                    WHERE a.subtask_id = s.id AND a.action = 'attempt_started')
                   - (SELECT COUNT(*) FROM audit_log a
                      WHERE a.subtask_id = s.id AND a.action = 'delegated') AS attempts,
                   EXISTS (SELECT 1 FROM audit_log a
                           WHERE a.subtask_id = s.id AND a.to_status = 'needs_human')
                       AS escalated,
                   EXISTS (SELECT 1 FROM audit_log a
                           WHERE a.subtask_id = s.id AND a.action = 'decomposed') AS split,
                   EXISTS (SELECT 1 FROM audit_log a
                           WHERE a.subtask_id = s.id AND a.action = 'delegated') AS delegated,
                   (SELECT a.actor FROM audit_log a
                    WHERE a.subtask_id = s.id AND a.to_status = 'done'
                    ORDER BY a.seq DESC LIMIT 1) AS done_by
            FROM subtasks s JOIN tasks t ON t.id = s.task_id
            WHERE {where}
        )
        SELECT COUNT(*) AS total,
               SUM(status = 'done') AS done,
               SUM(status = 'done' AND attempts = 1 AND done_by = 'reviewer') AS first_try,
               SUM(attempts > 1) AS retried,
               SUM(escalated) AS escalated,
               SUM(split) AS split,
               SUM(delegated) AS delegated
        FROM subs
        """,
        args,
    ).fetchone()
    return SubtaskCounts(
        **{key: row[key] or 0 for key in row.keys()}  # noqa: SIM118 (a Row, not a dict)
    )


def _strategies(conn: sqlite3.Connection, w: _Window) -> list[StrategyUse]:
    """Each attempt_started opens an attempt; the next verdict on that subtask closes it. An
    attempt with no verdict (failed, interrupted, still running) was not accepted.
    A strategy_fallback reclassifies the open attempt. Delegation closes it without
    spending an attempt."""
    where, args = w.where("ts", "task_id")
    started: Counter[str] = Counter()
    accepted: Counter[str] = Counter()
    open_: dict[str, str] = {}  # subtask id -> strategy of its attempt waiting for a verdict
    for subtask_id, action, details_json in conn.execute(
        f"""SELECT subtask_id, action, details_json FROM audit_log
            WHERE action IN ('attempt_started', 'strategy_fallback', 'delegated', 'verdict')
              AND {where} ORDER BY seq""",
        args,
    ):
        details = json.loads(details_json)
        if action == "attempt_started":
            strategy = str(details.get("strategy", Strategy.FIRST.value))
            started[strategy] += 1
            open_[subtask_id] = strategy
        elif action == "strategy_fallback":
            previous = open_.get(subtask_id)
            target = details.get("to")
            if previous is not None and previous == details.get("from") and isinstance(target, str):
                started[previous] -= 1
                started[target] += 1
                open_[subtask_id] = target
        elif subtask_id in open_:
            strategy = open_.pop(subtask_id)
            if action == "delegated":
                started[strategy] -= 1
            elif details.get("verdict") == "accept":
                accepted[strategy] += 1
    order = [s.value for s in Strategy]
    names = sorted(
        (s for s in started if started[s]),
        key=lambda s: (order.index(s) if s in order else len(order), s),
    )
    return [StrategyUse(s, started[s], accepted[s]) for s in names]


def _reviews(conn: sqlite3.Connection, w: _Window) -> dict[str, int]:
    where, args = w.where("ts", "task_id")
    counts: Counter[str] = Counter()
    for action, details_json in conn.execute(
        f"""SELECT action, details_json FROM audit_log
            WHERE action IN ('verdict', 'review_failed', 'review_interrupted') AND {where}""",
        args,
    ):
        if action != "verdict":
            counts["failed"] += 1
        else:
            counts[str(json.loads(details_json).get("verdict", "?"))] += 1
    return dict(sorted(counts.items(), key=lambda kv: _REVIEW_ORDER.get(kv[0], 9)))


_REVIEW_ORDER = {"accept": 0, "retry": 1, "escalate": 2, "failed": 3}


def _failures(conn: sqlite3.Connection, w: _Window) -> dict[str, int]:
    where, args = w.where("ts", "task_id")
    rows = conn.execute(
        f"""SELECT json_extract(details_json, '$.failure') AS kind, COUNT(*) AS n
            FROM audit_log WHERE kind IS NOT NULL AND {where}
            GROUP BY kind ORDER BY n DESC, kind""",
        args,
    ).fetchall()
    return {r["kind"]: r["n"] for r in rows}


def _roles(conn: sqlite3.Connection, w: _Window) -> list[RoleUse]:
    where, args = w.where("at", "task_id")
    rows = conn.execute(
        f"""
        SELECT COALESCE(role, 'other') AS role, COUNT(*) AS calls,
               SUM(error_kind IS NOT NULL) AS failed,
               SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens
        FROM model_calls WHERE {where}
        GROUP BY COALESCE(role, 'other') ORDER BY MIN(seq)
        """,
        args,
    ).fetchall()
    return [
        RoleUse(
            r["role"],
            r["calls"],
            r["failed"] or 0,
            r["prompt_tokens"] or 0,
            r["completion_tokens"] or 0,
        )
        for r in rows
    ]


def _models(conn: sqlite3.Connection, w: _Window) -> list[ModelUse]:
    where, args = w.where("at", "task_id")
    rows = conn.execute(
        f"""
        SELECT provider, model, COUNT(*) AS calls,
               SUM(error_kind IS NOT NULL) AS failed, SUM(error_kind = 'limit') AS limited,
               SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
               CAST(ROUND(AVG(latency_ms)) AS INTEGER) AS latency_ms
        FROM model_calls WHERE {where}
        GROUP BY provider, model ORDER BY calls DESC, MIN(seq)
        """,
        args,
    ).fetchall()
    return [
        ModelUse(
            r["provider"],
            r["model"],
            r["calls"],
            r["failed"] or 0,
            r["limited"] or 0,
            r["prompt_tokens"] or 0,
            r["completion_tokens"] or 0,
            r["latency_ms"] or 0,
        )
        for r in rows
    ]


# ── Code tasks with hidden tests (ROADMAP L.7) ───────────────────────────────


@dataclass(frozen=True)
class CodeShare:
    """How a model did on the code tasks of `desman bench code` (`desman.bench_code`)."""

    provider: str
    model: str
    cases: int
    """Cases it worked to an end (not left paused by a provider's limit), over all runs."""
    solved: int
    """Done, and every hidden test passed."""
    runs: int
    last: str
    """When it was last checked."""


def code_shares(conn: sqlite3.Connection) -> list[CodeShare]:
    """The share of code tasks each model solved, over the real runs of the newest case set
    (runs of an older set are other tasks, so they are not counted together); best first.
    Not part of `Stats`: these are checks the person ran, not the work in a window."""
    rows = conn.execute(
        """SELECT provider, model, COUNT(*), SUM(solved), COUNT(DISTINCT run), MAX(checked_at)
           FROM code_checks
           WHERE mode = 'real' AND provider IS NOT NULL AND model IS NOT NULL
             AND status != 'active'
             AND version = (SELECT MAX(version) FROM code_checks WHERE mode = 'real')
           GROUP BY provider, model"""
    ).fetchall()
    shares = [CodeShare(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]
    return sorted(shares, key=lambda s: (-s.solved / s.cases, -s.cases, s.provider, s.model))
