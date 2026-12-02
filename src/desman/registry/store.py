"""The registry's database (ADR 0004; ROADMAP G.4): its own SQLite with its own migrations.

G.7b adds independent proposal checks and leases (migration 6). G.7c adds final operator
decisions and append-only root-signed releases (migration 7); rejection reasons use `reason`.

The same rules as the node's database (`core/db.py`, whose helpers it uses): append-only
migrations, WAL, `BEGIN IMMEDIATE` for writes, a schema check on open.

`desman-registry update` reads `MIGRATIONS` from this file without running it
(`update._candidate_schema`): keep its imports to `update._STORE_IMPORTS`, use no dunder
attribute or reflection, or every release waits for `--allow-schema` as an unknown schema.

- `nodes`: every node that registered — its public key, whether it takes part (`active`) or
  `left`, what it lends, when it was seen last. A node is never deleted: its history is the
  log's.
- `records`: the state the registry hands out (`protocol.TRUST`) — assignments and revocations
  signed by the root. Append-only. Whether a key is revoked is read from them, as a node reads
  them (`sign.Trust`): the latest record about the key counts.
- `trust_lists` (G.6c): the trust lists the person signed with the root (`desman-registry trust
  sign`); the newest still in its term is handed out after the records it names. Append-only.
- `nonces`: what `net.request` saw, until its time window closes.
- `nodes.owner`: whose node it is, as the operator says (`desman-registry owner`); unset, a
  node is its own owner. A result is rechecked by a node of another owner.
- `jobs`, `leases`, `results` (G.6): work an operator signed, lent to one node at a time (see
  `registry/work.py`), and what nodes handed in (append-only).
- `cluster_tasks`, `appointments`, `cluster_records` (ADR 0006, T.4b): goals the global
  operator signed for a cluster, the appointments the registry signed with its appointer key,
  and the plans, jobs and results cluster operators handed in (`registry/clusters.py`).
  A claim sets `nodes.takes_jobs` and `nodes.lead`. Registration clears `takes_jobs`.
- `registry_log`: the registry's journal (ADR 0004, decision 12) — registrations, changes of
  what is lent, departures, assignments, revocations, refused requests. Keys by fingerprint;
  nothing in it is secret. Append-only.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from desman.core import db, filelock
from desman.net import protocol, sign
from desman.net.protocol import Capability

DIR_ENV: Final = "DESMAN_REGISTRY_DIR"
DB_NAME: Final = "registry.db"
UPDATE_MARKER: Final = "update-in-progress"
UPDATE_LOCK: Final = "update.lock"
ROOT_KEY: Final = "root.key"
OPERATOR_KEY: Final = "operator.key"
APPOINTER_KEY: Final = "appointer.key"
"""The key that signs appointments by itself (ADR 0006, decision 2)."""
FRESH: Final = "`desman-registry serve`"

_NOW_SQL: Final = "(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"

MIGRATIONS: Final[tuple[str, ...]] = (
    # 1 — nodes, the records handed out, nonces seen, the journal
    f"""
    CREATE TABLE nodes (
        fingerprint        TEXT PRIMARY KEY CHECK (length(fingerprint) = 64),
        public_key         TEXT NOT NULL,
        status             TEXT NOT NULL CHECK (status IN ('active', 'left')),
        capabilities_json  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(capabilities_json)),
        registered_at      TEXT NOT NULL,
        last_seen          TEXT NOT NULL
    ) STRICT;
    CREATE TRIGGER nodes_key_fixed BEFORE UPDATE OF fingerprint, public_key ON nodes
        WHEN NEW.fingerprint IS NOT OLD.fingerprint OR NEW.public_key IS NOT OLD.public_key
        BEGIN SELECT RAISE(ABORT, 'a node keeps its key'); END;
    CREATE TRIGGER nodes_no_delete BEFORE DELETE ON nodes
        BEGIN SELECT RAISE(ABORT, 'nodes are never deleted'); END;

    CREATE TABLE records (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        id           TEXT NOT NULL UNIQUE,
        kind         TEXT NOT NULL CHECK (kind IN ('assignment', 'revocation')),
        subject      TEXT NOT NULL CHECK (length(subject) = 64),
        signer       TEXT NOT NULL,
        issued_at    TEXT NOT NULL,
        expires_at   TEXT NOT NULL,
        signed_json  TEXT NOT NULL CHECK (json_valid(signed_json)),
        created_at   TEXT NOT NULL DEFAULT {_NOW_SQL}
    ) STRICT;
    CREATE INDEX records_subject ON records (subject, issued_at);
    CREATE TRIGGER records_no_update BEFORE UPDATE ON records
        BEGIN SELECT RAISE(ABORT, 'records are append-only'); END;
    CREATE TRIGGER records_no_delete BEFORE DELETE ON records
        BEGIN SELECT RAISE(ABORT, 'records are append-only'); END;

    CREATE TABLE nonces (
        id          TEXT PRIMARY KEY,
        expires_at  TEXT NOT NULL
    ) STRICT;
    CREATE INDEX nonces_expiry ON nonces (expires_at);

    CREATE TABLE registry_log (
        seq           INTEGER PRIMARY KEY AUTOINCREMENT,
        ts            TEXT NOT NULL DEFAULT {_NOW_SQL},
        action        TEXT NOT NULL,
        node          TEXT,
        details_json  TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(details_json))
    ) STRICT;
    CREATE TRIGGER registry_log_no_update BEFORE UPDATE ON registry_log
        BEGIN SELECT RAISE(ABORT, 'registry_log is append-only'); END;
    CREATE TRIGGER registry_log_no_delete BEFORE DELETE ON registry_log
        BEGIN SELECT RAISE(ABORT, 'registry_log is append-only'); END;
    """,
    # 2 — work (G.6): owners of nodes, jobs, their leases, what nodes handed in
    f"""
    ALTER TABLE nodes ADD COLUMN owner TEXT
        CHECK (owner IS NULL OR length(owner) BETWEEN 1 AND 64);

    CREATE TABLE jobs (
        id           TEXT PRIMARY KEY CHECK (length(id) = 32),
        signer       TEXT NOT NULL CHECK (length(signer) = 64),
        signed_json  TEXT NOT NULL CHECK (json_valid(signed_json)),
        expires_at   TEXT NOT NULL,
        status       TEXT NOT NULL CHECK (status IN
                         ('execute', 'recheck', 'accepted', 'operator', 'dropped', 'expired')),
        result       TEXT,
        reason       TEXT,
        round        INTEGER NOT NULL DEFAULT 1 CHECK (round >= 1),
        created_at   TEXT NOT NULL DEFAULT {_NOW_SQL}
    ) STRICT;
    CREATE INDEX jobs_status ON jobs (status, created_at);
    CREATE TRIGGER jobs_record_fixed BEFORE UPDATE OF id, signer, signed_json, expires_at ON jobs
        BEGIN SELECT RAISE(ABORT, 'a job keeps its record'); END;
    CREATE TRIGGER jobs_no_delete BEFORE DELETE ON jobs
        BEGIN SELECT RAISE(ABORT, 'jobs are never deleted'); END;

    CREATE TABLE leases (
        token       TEXT PRIMARY KEY CHECK (length(token) = 32),
        job         TEXT NOT NULL REFERENCES jobs (id),
        node        TEXT NOT NULL REFERENCES nodes (fingerprint),
        stage       TEXT NOT NULL CHECK (stage IN ('execute', 'recheck')),
        round       INTEGER NOT NULL,
        granted_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        ended       TEXT CHECK (ended IN ('handed_in', 'expired', 'withdrawn')),
        ended_at    TEXT
    ) STRICT;
    CREATE UNIQUE INDEX leases_one_held ON leases (job) WHERE ended IS NULL;
    CREATE INDEX leases_held ON leases (expires_at) WHERE ended IS NULL;
    CREATE TRIGGER leases_fixed BEFORE UPDATE OF token, job, node, stage, round, granted_at
        ON leases
        BEGIN SELECT RAISE(ABORT, 'a lease keeps who holds what'); END;
    CREATE TRIGGER leases_end_once BEFORE UPDATE OF ended ON leases WHEN OLD.ended IS NOT NULL
        BEGIN SELECT RAISE(ABORT, 'a lease ends once'); END;
    CREATE TRIGGER leases_no_delete BEFORE DELETE ON leases
        BEGIN SELECT RAISE(ABORT, 'leases are never deleted'); END;

    CREATE TABLE results (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        id           TEXT NOT NULL UNIQUE CHECK (length(id) = 32),
        job          TEXT NOT NULL REFERENCES jobs (id),
        node         TEXT NOT NULL REFERENCES nodes (fingerprint),
        lease        TEXT NOT NULL UNIQUE REFERENCES leases (token),
        kind         TEXT NOT NULL CHECK (kind IN ('result', 'verdict')),
        round        INTEGER NOT NULL,
        outcome      TEXT NOT NULL CHECK (outcome IN ('done', 'failed', 'accept', 'reject')),
        signed_json  TEXT NOT NULL CHECK (json_valid(signed_json)),
        received_at  TEXT NOT NULL DEFAULT {_NOW_SQL}
    ) STRICT;
    CREATE INDEX results_job ON results (job, seq);
    CREATE TRIGGER results_no_update BEFORE UPDATE ON results
        BEGIN SELECT RAISE(ABORT, 'results are append-only'); END;
    CREATE TRIGGER results_no_delete BEFORE DELETE ON results
        BEGIN SELECT RAISE(ABORT, 'results are append-only'); END;
    """,
    # 3 — whose node did the work, as it was when the result came: a later `owner` cannot make
    # a node of the same owner its reviewer
    """
    ALTER TABLE results ADD COLUMN owner TEXT;
    """,
    # 4 — trust lists signed by the root (G.6c)
    """
    CREATE TABLE trust_lists (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        id           TEXT NOT NULL UNIQUE,
        issued_at    TEXT NOT NULL,
        expires_at   TEXT NOT NULL,
        signed_json  TEXT NOT NULL CHECK (json_valid(signed_json))
    ) STRICT;
    CREATE TRIGGER trust_lists_no_update BEFORE UPDATE ON trust_lists
        BEGIN SELECT RAISE(ABORT, 'trust lists are append-only'); END;
    CREATE TRIGGER trust_lists_no_delete BEFORE DELETE ON trust_lists
        BEGIN SELECT RAISE(ABORT, 'trust lists are append-only'); END;
    """,
    # 5 — improvement proposals submitted by a node after its person's confirmation (G.7a)
    f"""
    CREATE TABLE proposals (
        id              TEXT PRIMARY KEY CHECK (length(id) = 32),
        node            TEXT NOT NULL REFERENCES nodes (fingerprint),
        proposal        INTEGER NOT NULL CHECK (proposal >= 1),
        evaluation      INTEGER NOT NULL CHECK (evaluation >= 1),
        submission_json TEXT NOT NULL CHECK (json_valid(submission_json)),
        status          TEXT NOT NULL DEFAULT 'submitted'
                        CHECK (status IN ('submitted', 'reviewing', 'reviewed', 'accepted', 'rejected')),
        created_at      TEXT NOT NULL DEFAULT {_NOW_SQL},
        UNIQUE (node, proposal, evaluation)
    ) STRICT;
    CREATE INDEX proposals_status ON proposals (status, created_at);
    CREATE TRIGGER proposals_fixed BEFORE UPDATE OF id, node, proposal, evaluation,
        submission_json, created_at ON proposals
        BEGIN SELECT RAISE(ABORT, 'a proposal submission keeps its contents'); END;
    CREATE TRIGGER proposals_no_delete BEFORE DELETE ON proposals
        BEGIN SELECT RAISE(ABORT, 'proposals are never deleted'); END;
    """,
    # 6 — independent proposal checks and their leases (G.7b).
    """
    ALTER TABLE proposals ADD COLUMN reason TEXT;
    CREATE TABLE proposal_leases (
        token TEXT PRIMARY KEY CHECK (length(token) = 32 AND token NOT GLOB '*[^0-9a-f]*'),
        proposal TEXT NOT NULL REFERENCES proposals(id),
        node TEXT NOT NULL REFERENCES nodes(fingerprint),
        granted_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        ended TEXT CHECK (ended IN ('handed_in', 'expired', 'withdrawn')),
        ended_at TEXT
    ) STRICT;
    CREATE INDEX proposal_leases_active ON proposal_leases(node, ended);
    CREATE TABLE proposal_checks (
        id TEXT PRIMARY KEY,
        proposal TEXT NOT NULL REFERENCES proposals(id),
        node TEXT NOT NULL REFERENCES nodes(fingerprint),
        owner TEXT NOT NULL,
        lease TEXT NOT NULL UNIQUE REFERENCES proposal_leases(token),
        outcome TEXT NOT NULL CHECK (outcome IN ('refused', 'failed', 'unable', 'checked')),
        signed_json TEXT NOT NULL CHECK (json_valid(signed_json)),
        received_at TEXT NOT NULL
    ) STRICT;
    CREATE TRIGGER proposal_checks_no_update BEFORE UPDATE ON proposal_checks
        BEGIN SELECT RAISE(ABORT, 'proposal checks are append-only'); END;
    CREATE TRIGGER proposal_checks_no_delete BEFORE DELETE ON proposal_checks
        BEGIN SELECT RAISE(ABORT, 'proposal checks are append-only'); END;
    """,
    # 7 — operator decisions and root-signed releases (G.7c).
    """
    CREATE TABLE releases (
        number INTEGER PRIMARY KEY CHECK (number >= 1),
        id TEXT NOT NULL UNIQUE,
        proposal TEXT NOT NULL UNIQUE REFERENCES proposals(id),
        commit_sha TEXT NOT NULL,
        parent TEXT NOT NULL,
        branch TEXT NOT NULL,
        signed_json TEXT NOT NULL CHECK (json_valid(signed_json)),
        created_at TEXT NOT NULL
    ) STRICT;
    CREATE TRIGGER releases_no_update BEFORE UPDATE ON releases
        BEGIN SELECT RAISE(ABORT, 'releases are append-only'); END;
    CREATE TRIGGER releases_no_delete BEFORE DELETE ON releases
        BEGIN SELECT RAISE(ABORT, 'releases are append-only'); END;
    CREATE TRIGGER proposals_decision_final BEFORE UPDATE OF status ON proposals
        WHEN OLD.status IN ('accepted', 'rejected') AND NEW.status IS NOT OLD.status
        BEGIN SELECT RAISE(ABORT, 'proposal decisions are final'); END;
    """,
    # 8 — reports and one-shot shared memory (G.9).
    """
    CREATE TABLE reports (
        id TEXT PRIMARY KEY,
        node TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('bug', 'memory')),
        report_json TEXT NOT NULL CHECK (json_valid(report_json)),
        created_at TEXT NOT NULL
    ) STRICT;
    CREATE INDEX reports_kind_created ON reports(kind, created_at);
    CREATE INDEX reports_node_created ON reports(node, created_at);
    CREATE TRIGGER reports_no_update BEFORE UPDATE ON reports
        BEGIN SELECT RAISE(ABORT, 'reports are append-only'); END;
    CREATE TRIGGER reports_no_delete BEFORE DELETE ON reports
        BEGIN SELECT RAISE(ABORT, 'reports are append-only'); END;
    """,
    # 9 — human correspondence (G.10a). Events survive withdrawn requests.
    """
    CREATE TABLE messenger_names (
        node TEXT PRIMARY KEY REFERENCES nodes(fingerprint),
        name TEXT NOT NULL UNIQUE, set_at TEXT NOT NULL
    ) STRICT;
    CREATE TABLE contact_requests (
        from_node TEXT NOT NULL REFERENCES nodes(fingerprint),
        to_node TEXT NOT NULL REFERENCES nodes(fingerprint), created_at TEXT NOT NULL,
        PRIMARY KEY(from_node, to_node)
    ) STRICT;
    CREATE TABLE contact_events (
        from_node TEXT NOT NULL REFERENCES nodes(fingerprint),
        to_node TEXT NOT NULL REFERENCES nodes(fingerprint), created_at TEXT NOT NULL
    ) STRICT;
    CREATE INDEX contact_events_day ON contact_events(from_node, created_at);
    CREATE TABLE contacts (
        a TEXT NOT NULL REFERENCES nodes(fingerprint),
        b TEXT NOT NULL REFERENCES nodes(fingerprint), since TEXT NOT NULL,
        PRIMARY KEY(a,b), CHECK(a < b)
    ) STRICT;
    CREATE TABLE contact_history (
        a TEXT NOT NULL REFERENCES nodes(fingerprint),
        b TEXT NOT NULL REFERENCES nodes(fingerprint), PRIMARY KEY(a,b), CHECK(a < b)
    ) STRICT;
    CREATE TABLE blocks (
        node TEXT NOT NULL REFERENCES nodes(fingerprint),
        blocked TEXT NOT NULL REFERENCES nodes(fingerprint), created_at TEXT NOT NULL,
        PRIMARY KEY(node,blocked)
    ) STRICT;
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender TEXT NOT NULL REFERENCES nodes(fingerprint),
        recipient TEXT NOT NULL REFERENCES nodes(fingerprint),
        text TEXT NOT NULL, sent_at TEXT NOT NULL
    ) STRICT;
    CREATE INDEX messages_inbox ON messages(recipient,id);
    CREATE INDEX messages_sender ON messages(sender,id);
    CREATE INDEX messages_day ON messages(sender,sent_at);
    CREATE TABLE complaints (
        id TEXT PRIMARY KEY, from_node TEXT NOT NULL REFERENCES nodes(fingerprint),
        about_node TEXT NOT NULL REFERENCES nodes(fingerprint), message_id INTEGER,
        message_text TEXT, text TEXT NOT NULL, created_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','settled'))
    ) STRICT;
    CREATE INDEX complaints_day ON complaints(from_node,created_at);
    """,
    # 10: moderation stays local to the messenger, never in the trust feed.
    """
    CREATE TABLE moderations (
        id TEXT PRIMARY KEY, node TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('suspend','lift')), lifts TEXT,
        signer TEXT NOT NULL, issued_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        signed_json TEXT NOT NULL
    ) STRICT;
    CREATE INDEX moderations_node_action ON moderations(node, action);
    CREATE TRIGGER moderations_no_update BEFORE UPDATE ON moderations
    BEGIN SELECT RAISE(ABORT, 'moderations are append-only'); END;
    CREATE TRIGGER moderations_no_delete BEFORE DELETE ON moderations
    BEGIN SELECT RAISE(ABORT, 'moderations are append-only'); END;
    CREATE TABLE complaint_decisions (
        complaint TEXT NOT NULL UNIQUE REFERENCES complaints(id),
        decision TEXT NOT NULL CHECK(decision IN ('suspended','dismissed')),
        record TEXT REFERENCES moderations(id), note TEXT, decided_at TEXT NOT NULL,
        CHECK ((decision = 'suspended' AND record IS NOT NULL)
            OR (decision = 'dismissed' AND record IS NULL))
    ) STRICT;
    CREATE TRIGGER complaint_decisions_no_update BEFORE UPDATE ON complaint_decisions
    BEGIN SELECT RAISE(ABORT, 'complaint decisions are append-only'); END;
    CREATE TRIGGER complaint_decisions_no_delete BEFORE DELETE ON complaint_decisions
    BEGIN SELECT RAISE(ABORT, 'complaint decisions are append-only'); END;
    CREATE TRIGGER complaints_status_forward BEFORE UPDATE OF status ON complaints
    WHEN OLD.status != 'open' OR NEW.status != 'settled'
    BEGIN SELECT RAISE(ABORT, 'complaints can only be settled once'); END;
    """,
    # 11: look up the lifts of a suspension without scanning moderation history.
    """
    CREATE INDEX moderations_lifts ON moderations(lifts);
    """,
    # 12: authenticated public messenger keys and opaque encrypted envelopes.
    """
    CREATE TABLE messenger_keys (
        node TEXT PRIMARY KEY REFERENCES nodes(fingerprint), x25519 TEXT NOT NULL,
        signed_json TEXT NOT NULL CHECK(json_valid(signed_json)), published_at TEXT NOT NULL
    ) STRICT;
    CREATE TRIGGER messenger_key_fixed BEFORE UPDATE OF x25519 ON messenger_keys
    WHEN NEW.x25519 IS NOT OLD.x25519
    BEGIN SELECT RAISE(ABORT, 'messenger key is fixed'); END;
    ALTER TABLE messages ADD COLUMN sealed TEXT CHECK(sealed IS NULL OR json_valid(sealed));
    """,
    # 13 — clusters (ADR 0006, T.4b): what a node said in its last claim, cluster tasks, the
    # appointments the registry signed, the records cluster operators handed in; a cluster job
    # is a job (lent the same way) that names its cluster task.
    f"""
    ALTER TABLE nodes ADD COLUMN takes_jobs INTEGER NOT NULL DEFAULT 0
        CHECK (takes_jobs IN (0, 1));
    ALTER TABLE nodes ADD COLUMN lead INTEGER NOT NULL DEFAULT 0 CHECK (lead IN (0, 1));

    CREATE TABLE cluster_tasks (
        id             TEXT PRIMARY KEY CHECK (length(id) = 32),
        cluster        TEXT NOT NULL UNIQUE CHECK (length(cluster) = 32),
        signer         TEXT NOT NULL CHECK (length(signer) = 64),
        signed_json    TEXT NOT NULL CHECK (json_valid(signed_json)),
        expires_at     TEXT NOT NULL,
        status         TEXT NOT NULL CHECK (status IN
                           ('waiting', 'running', 'operator', 'accepted', 'dropped', 'expired')),
        reason         TEXT,
        note           TEXT CHECK (note IS NULL OR length(note) <= 2000),
        replan         INTEGER NOT NULL DEFAULT 0 CHECK (replan IN (0, 1)),
        operator_seen  TEXT,
        lost           INTEGER NOT NULL DEFAULT 0 CHECK (lost >= 0),
        created_at     TEXT NOT NULL DEFAULT {_NOW_SQL}
    ) STRICT;
    CREATE INDEX cluster_tasks_status ON cluster_tasks (status, created_at);
    CREATE TRIGGER cluster_tasks_record_fixed
        BEFORE UPDATE OF id, cluster, signer, signed_json, expires_at ON cluster_tasks
        BEGIN SELECT RAISE(ABORT, 'a cluster task keeps its record'); END;
    CREATE TRIGGER cluster_tasks_no_delete BEFORE DELETE ON cluster_tasks
        BEGIN SELECT RAISE(ABORT, 'cluster tasks are never deleted'); END;

    CREATE TABLE appointments (
        seq           INTEGER PRIMARY KEY AUTOINCREMENT,
        id            TEXT NOT NULL UNIQUE CHECK (length(id) = 32),
        cluster       TEXT NOT NULL REFERENCES cluster_tasks (cluster),
        operator      TEXT NOT NULL CHECK (length(operator) = 64),
        members_json  TEXT NOT NULL CHECK (json_valid(members_json)),
        issued_at     TEXT NOT NULL,
        expires_at    TEXT NOT NULL,
        signed_json   TEXT NOT NULL CHECK (json_valid(signed_json))
    ) STRICT;
    CREATE INDEX appointments_cluster ON appointments (cluster, issued_at);
    CREATE TRIGGER appointments_no_update BEFORE UPDATE ON appointments
        BEGIN SELECT RAISE(ABORT, 'appointments are append-only'); END;
    CREATE TRIGGER appointments_no_delete BEFORE DELETE ON appointments
        BEGIN SELECT RAISE(ABORT, 'appointments are append-only'); END;

    CREATE TABLE cluster_records (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        id           TEXT NOT NULL UNIQUE CHECK (length(id) = 32),
        cluster      TEXT NOT NULL REFERENCES cluster_tasks (cluster),
        kind         TEXT NOT NULL CHECK (kind IN
                         ('cluster_plan', 'cluster_job', 'cluster_result')),
        signer       TEXT NOT NULL CHECK (length(signer) = 64),
        version      INTEGER NOT NULL CHECK (version >= 1),
        signed_json  TEXT NOT NULL CHECK (json_valid(signed_json)),
        received_at  TEXT NOT NULL DEFAULT {_NOW_SQL}
    ) STRICT;
    CREATE INDEX cluster_records_cluster ON cluster_records (cluster, kind, seq);
    CREATE TRIGGER cluster_records_no_update BEFORE UPDATE ON cluster_records
        BEGIN SELECT RAISE(ABORT, 'cluster records are append-only'); END;
    CREATE TRIGGER cluster_records_no_delete BEFORE DELETE ON cluster_records
        BEGIN SELECT RAISE(ABORT, 'cluster records are append-only'); END;

    ALTER TABLE jobs ADD COLUMN cluster TEXT REFERENCES cluster_tasks (id);
    CREATE INDEX jobs_cluster ON jobs (cluster) WHERE cluster IS NOT NULL;
    """,
    """
    CREATE TABLE search_polls (
        lender TEXT PRIMARY KEY REFERENCES nodes (fingerprint),
        polled_at REAL NOT NULL
    ) STRICT;
    CREATE TABLE search_ask_attempts (
        asker TEXT NOT NULL REFERENCES nodes (fingerprint),
        asked_at REAL NOT NULL
    ) STRICT;
    CREATE INDEX search_attempts_by_asker ON search_ask_attempts (asker, asked_at);
    CREATE INDEX search_attempts_by_time ON search_ask_attempts (asked_at);
    CREATE TABLE search_requests (
        id TEXT PRIMARY KEY,
        asker TEXT NOT NULL REFERENCES nodes (fingerprint),
        lender TEXT NOT NULL REFERENCES nodes (fingerprint),
        asked_at REAL NOT NULL,
        assigned_at REAL NOT NULL,
        taken INTEGER NOT NULL DEFAULT 0,
        reassigned INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'answered', 'expired')),
        query TEXT,
        count INTEGER NOT NULL,
        answered_at REAL,
        payload TEXT
    ) STRICT;
    CREATE INDEX search_by_lender ON search_requests (lender, state, answered_at);
    CREATE INDEX search_reassign ON search_requests (assigned_at)
        WHERE state = 'waiting' AND taken = 0 AND reassigned = 0;
    CREATE INDEX search_expiry ON search_requests (asked_at)
        WHERE state = 'waiting' OR payload IS NOT NULL;
    """,
    # Diagnostic reports (T.8).
    """
    ALTER TABLE reports RENAME TO reports_old;
    CREATE TABLE reports (
        id TEXT PRIMARY KEY,
        node TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('bug', 'memory', 'diagnostic')),
        report_json TEXT NOT NULL CHECK (json_valid(report_json)),
        created_at TEXT NOT NULL
    ) STRICT;
    INSERT INTO reports SELECT * FROM reports_old;
    DROP TABLE reports_old;
    CREATE INDEX reports_kind_created ON reports(kind, created_at);
    CREATE INDEX reports_node_created ON reports(node, created_at);
    CREATE TRIGGER reports_no_update BEFORE UPDATE ON reports
        BEGIN SELECT RAISE(ABORT, 'reports are append-only'); END;
    CREATE TRIGGER reports_no_delete BEFORE DELETE ON reports
        BEGIN SELECT RAISE(ABORT, 'reports are append-only'); END;
    """,
    # Reports from keys that never registered (T.8b): whether the sender was an active node
    # when it sent the report; earlier reports all came from active nodes.
    """
    ALTER TABLE reports ADD COLUMN registered INTEGER NOT NULL DEFAULT 1
        CHECK (registered IN (0, 1));
    CREATE INDEX reports_registered_created ON reports(registered, created_at);
    """,
)


def default_dir() -> Path:
    """$DESMAN_REGISTRY_DIR or ~/.local/share/desman-registry: the database and the keys."""
    configured = os.environ.get(DIR_ENV)
    return Path(configured) if configured else Path.home() / ".local" / "share" / "desman-registry"


def update_running(directory: Path) -> bool:
    """Whether the update lock is held now (read only: never creates the file).

    Without the marker an admin command may hold it too (admin.outside_update); while the
    marker exists only the updater takes it, and only health probes it."""
    try:
        with (directory / UPDATE_LOCK).open("r+b") as f:
            try:
                filelock.lock(f.fileno(), blocking=False)
            except BlockingIOError:
                return True
            filelock.unlock(f.fileno())
            return False
    except FileNotFoundError:
        return False


def open_registry(path: Path) -> sqlite3.Connection:
    """Connect, bring the schema up to date and check it."""
    conn = db.connect(path)
    try:
        try:
            update_consent = path.with_name(UPDATE_MARKER).read_text(encoding="ascii").strip()
        except FileNotFoundError:
            update_consent = "allow-schema"
        if update_consent != "allow-schema":
            current = db.schema_version(conn)
            if current != len(MIGRATIONS):
                raise db.SchemaVersionError(
                    f"registry schema v{current} differs from v{len(MIGRATIONS)} during update"
                )
        else:
            db.migrate(conn, MIGRATIONS)
        db.verify_schema(conn, MIGRATIONS, fresh=FRESH)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    """One connection for one request or command (the server is threaded: never shared)."""
    conn = db.connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Join an operator request's write transaction or start a standalone mutation."""
    if conn.in_transaction:
        yield conn
    else:
        with db.transaction(conn):
            yield conn


# ── Journal ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LogEntry:
    seq: int
    ts: str
    action: str
    node: str | None
    details: dict[str, Any]


def log(
    conn: sqlite3.Connection,
    action: str,
    node: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Inside the caller's transaction, if it has one: the entry and its change commit together."""
    conn.execute(
        "INSERT INTO registry_log (action, node, details_json) VALUES (?, ?, ?)",
        (action, node, json.dumps(details or {}, ensure_ascii=False, sort_keys=True)),
    )


def entries(conn: sqlite3.Connection, limit: int | None = None) -> list[LogEntry]:
    """Oldest first; with `limit`, the latest ones."""
    if limit is None:
        rows = conn.execute("SELECT * FROM registry_log ORDER BY seq").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM registry_log ORDER BY seq DESC LIMIT ?) ORDER BY seq",
            (limit,),
        ).fetchall()
    return [
        LogEntry(r["seq"], r["ts"], r["action"], r["node"], json.loads(r["details_json"]))
        for r in rows
    ]


# ── Nonces ───────────────────────────────────────────────────────────────────


class NonceStore:
    """`sign.Seen` in the database: shared by the server's threads, outlives a restart."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def add(self, id: str, expires_at: datetime, now: datetime) -> bool:
        with db.transaction(self._conn):
            self._conn.execute("DELETE FROM nonces WHERE expires_at <= ?", (db.to_iso(now),))
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO nonces (id, expires_at) VALUES (?, ?)",
                (id, db.to_iso(expires_at)),
            )
            return cursor.rowcount == 1


# ── Records ──────────────────────────────────────────────────────────────────


def _subject(signed: sign.Signed) -> str:
    record = signed.record
    if record.kind is sign.RecordKind.ASSIGNMENT:
        return sign.Assignment.model_validate(record.body).fingerprint
    if record.kind is sign.RecordKind.REVOCATION:
        return sign.Revocation.model_validate(record.body).key
    raise ValueError(f"the registry keeps assignments and revocations, not {record.kind}")


def all_records(conn: sqlite3.Connection) -> list[sign.Signed]:
    rows = conn.execute("SELECT signed_json FROM records ORDER BY issued_at, seq").fetchall()
    return [sign.Signed.model_validate_json(r["signed_json"]) for r in rows]


def in_effect(conn: sqlite3.Connection, now: datetime) -> list[sign.Signed]:
    """Assignments still in their term and every revocation (one is honoured past its term)."""
    rows = conn.execute(
        "SELECT signed_json FROM records WHERE kind = 'revocation' OR expires_at > ?"
        " ORDER BY issued_at, seq",
        (db.to_iso(now),),
    ).fetchall()
    return [sign.Signed.model_validate_json(r["signed_json"]) for r in rows]


def handed_out(conn: sqlite3.Connection, now: datetime) -> list[sign.Signed]:
    """The records in effect, then the newest trust list still in its term (if any), then the
    appointments of every cluster still at work (a node checks a cluster job by them)."""
    found = latest_trust_list(conn, now)
    return in_effect(conn, now) + ([] if found is None else [found]) + open_appointments(conn)


OPEN_CLUSTERS: Final = ("waiting", "running", "operator")
"""A cluster task not settled: its cluster's records may still be lent and checked."""


def open_appointments(conn: sqlite3.Connection) -> list[sign.Signed]:
    """The appointments a node needs for the clusters whose task is not settled, oldest first:
    the newest of each, and each one some record of the cluster was issued under (a cluster
    renews every quarter hour; most appointments vouch for no record)."""
    tasks = conn.execute(
        f"SELECT cluster FROM cluster_tasks WHERE status IN ({', '.join('?' * len(OPEN_CLUSTERS))})",
        OPEN_CLUSTERS,
    ).fetchall()
    needed: list[tuple[datetime, int, sign.Signed]] = []
    for task in tasks:
        rows = conn.execute(
            "SELECT seq, issued_at, signed_json FROM appointments WHERE cluster = ?"
            " ORDER BY issued_at, seq",
            (task["cluster"],),
        ).fetchall()
        if not rows:
            continue
        times = [db.parse_iso(r["issued_at"]) for r in rows]
        chosen = {len(rows) - 1}
        for kept in conn.execute(
            "SELECT signed_json FROM cluster_records WHERE cluster = ?", (task["cluster"],)
        ).fetchall():
            issued = sign.Signed.model_validate_json(kept["signed_json"]).record.issued_at
            under = bisect.bisect_right(times, issued) - 1
            if under >= 0:
                chosen.add(under)
        for index in chosen:
            row = rows[index]
            needed.append(
                (times[index], row["seq"], sign.Signed.model_validate_json(row["signed_json"]))
            )
    return [signed for _, _, signed in sorted(needed, key=lambda n: (n[0], n[1]))]


def latest_trust_list(conn: sqlite3.Connection, now: datetime) -> sign.Signed | None:
    row = conn.execute(
        "SELECT signed_json FROM trust_lists WHERE expires_at > ?"
        " ORDER BY issued_at DESC, seq DESC LIMIT 1",
        (db.to_iso(now),),
    ).fetchone()
    return None if row is None else sign.Signed.model_validate_json(row["signed_json"])


def add_trust_list(conn: sqlite3.Connection, signed: sign.Signed) -> None:
    record = signed.record
    conn.execute(
        "INSERT INTO trust_lists (id, issued_at, expires_at, signed_json) VALUES (?, ?, ?, ?)",
        (
            record.id,
            db.to_iso(record.issued_at),
            db.to_iso(record.expires_at),
            json.dumps(signed.model_dump(mode="json"), sort_keys=True),
        ),
    )


@dataclass(frozen=True)
class ProposalSubmission:
    id: str
    node: str
    signed: protocol.SignedProposalSubmission
    status: str
    created_at: str
    reason: str | None = None

    @property
    def submission(self) -> protocol.ProposalSubmission:
        return self.signed.submission


class ProposalLimit(Exception):
    """The node already submitted `protocol.MAX_PROPOSALS_PER_DAY` in the last 24 hours."""


def submit_proposal(
    conn: sqlite3.Connection,
    node: str,
    signed: protocol.SignedProposalSubmission,
    now: datetime,
) -> tuple[ProposalSubmission, bool]:
    """Keep a person's confirmed upload once; an identical retry returns the same row (even
    past the limit). A node keeps at most `MAX_PROPOSALS_PER_DAY` new ones a day."""
    submission = signed.submission
    encoded = json.dumps(signed.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    with db.transaction(conn):
        row = conn.execute(
            "SELECT * FROM proposals WHERE node = ? AND proposal = ? AND evaluation = ?",
            (node, submission.proposal, submission.evaluation),
        ).fetchone()
        if row is not None:
            if row["submission_json"] != encoded:
                raise ValueError(
                    "this proposal evaluation was already submitted with other contents"
                )
            return _proposal_submission(row), False
        (recent,) = conn.execute(
            "SELECT count(*) FROM proposals WHERE node = ? AND created_at > ?",
            (node, db.to_iso(now - timedelta(days=1))),
        ).fetchone()
        if recent >= protocol.MAX_PROPOSALS_PER_DAY:
            raise ProposalLimit(node)
        id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO proposals (id, node, proposal, evaluation, submission_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (id, node, submission.proposal, submission.evaluation, encoded, db.to_iso(now)),
        )
        log(
            conn,
            "proposal_submitted",
            node,
            {"id": id, "proposal": submission.proposal, "evaluation": submission.evaluation},
        )
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (id,)).fetchone()
    assert row is not None
    return _proposal_submission(row), True


def proposals(conn: sqlite3.Connection, status: str | None = None) -> list[ProposalSubmission]:
    """Submissions, oldest first; optionally by their operator-facing status."""
    if status is None:
        rows = conn.execute("SELECT * FROM proposals ORDER BY created_at, id").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM proposals WHERE status = ? ORDER BY created_at, id", (status,)
        ).fetchall()
    return [_proposal_submission(row) for row in rows]


def proposal(conn: sqlite3.Connection, id: str) -> ProposalSubmission | None:
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (id,)).fetchone()
    return None if row is None else _proposal_submission(row)


def find_proposal(conn: sqlite3.Connection, prefix: str) -> list[str]:
    if not prefix or any(c not in "0123456789abcdef" for c in prefix):
        return []
    rows = conn.execute(
        "SELECT id FROM proposals WHERE substr(id, 1, ?) = ? ORDER BY id LIMIT 2",
        (len(prefix), prefix),
    ).fetchall()
    return [row["id"] for row in rows]


def _proposal_submission(row: sqlite3.Row) -> ProposalSubmission:
    return ProposalSubmission(
        id=row["id"],
        node=row["node"],
        signed=protocol.SignedProposalSubmission.model_validate_json(row["submission_json"]),
        reason=row["reason"],
        status=row["status"],
        created_at=row["created_at"],
    )


def trust(conn: sqlite3.Connection, root: Ed25519PublicKey, now: datetime) -> sign.Trust:
    """What a node would believe after receiving every record kept here, the newest trust
    list and the appointments of clusters at work (an assignment past its term is refused and
    counts for nothing, as on a node)."""
    believed = sign.Trust(root, clock=lambda: now)
    found = latest_trust_list(conn, now)
    for signed in all_records(conn) + ([] if found is None else [found]) + open_appointments(conn):
        try:
            believed.receive(signed.model_dump(mode="json"))
        except sign.Refused:
            continue
    return believed


class RecordTermError(ValueError):
    """A record exceeds the registry limit for its kind."""


def check_term(record: sign.Record, max_days: int) -> None:
    if record.expires_at - record.issued_at > timedelta(days=max_days):
        raise RecordTermError


def add_record(conn: sqlite3.Connection, signed: sign.Signed) -> str:
    """Keep a record (inside the caller's transaction); returns its subject's fingerprint."""
    record = signed.record
    subject = _subject(signed)
    conn.execute(
        "INSERT INTO records (id, kind, subject, signer, issued_at, expires_at, signed_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            record.id,
            record.kind.value,
            subject,
            record.signer,
            db.to_iso(record.issued_at),
            db.to_iso(record.expires_at),
            json.dumps(signed.model_dump(mode="json"), sort_keys=True),
        ),
    )
    return subject


def is_revoked(conn: sqlite3.Connection, fingerprint: str) -> bool:
    """The latest record about this key revokes it (an assignment after it lifts that, as on
    a node)."""
    row = conn.execute(
        "SELECT kind FROM records WHERE subject = ? ORDER BY issued_at DESC, seq DESC LIMIT 1",
        (fingerprint,),
    ).fetchone()
    return row is not None and row["kind"] == sign.RecordKind.REVOCATION.value


# ── Nodes ────────────────────────────────────────────────────────────────────

Status = Literal["active", "left"]


@dataclass(frozen=True)
class Node:
    fingerprint: str
    public_key: str
    status: Status
    capabilities: list[Capability]
    registered_at: str
    last_seen: str
    revoked: bool
    owner: str | None = None
    takes_jobs: bool = False
    """Whether the node opted into jobs on a claim since registering."""
    lead: bool = False
    """What its last claim said (`protocol.Claim.lead`): it may lead a cluster."""

    @property
    def owned_by(self) -> str:
        """Its owner, or itself when the operator named none."""
        return self.owner or self.fingerprint

    def as_json(self) -> dict[str, Any]:
        return {
            "node": self.fingerprint,
            "status": "revoked" if self.revoked else self.status,
            "capabilities": [c.model_dump(mode="json") for c in self.capabilities],
            "registered_at": self.registered_at,
            "last_seen": self.last_seen,
            "owner": self.owner,
            "takes_jobs": self.takes_jobs,
            "lead": self.lead,
        }


def _node(conn: sqlite3.Connection, row: sqlite3.Row) -> Node:
    return Node(
        fingerprint=row["fingerprint"],
        public_key=row["public_key"],
        status=row["status"],
        capabilities=[Capability.model_validate(c) for c in json.loads(row["capabilities_json"])],
        registered_at=row["registered_at"],
        last_seen=row["last_seen"],
        revoked=is_revoked(conn, row["fingerprint"]),
        owner=row["owner"],
        takes_jobs=bool(row["takes_jobs"]),
        lead=bool(row["lead"]),
    )


def node(conn: sqlite3.Connection, fingerprint: str) -> Node | None:
    row = conn.execute("SELECT * FROM nodes WHERE fingerprint = ?", (fingerprint,)).fetchone()
    return None if row is None else _node(conn, row)


def nodes(conn: sqlite3.Connection) -> list[Node]:
    rows = conn.execute("SELECT * FROM nodes ORDER BY registered_at, fingerprint").fetchall()
    return [_node(conn, r) for r in rows]


def capabilities_json(capabilities: list[Capability]) -> str:
    return json.dumps([c.model_dump(mode="json") for c in capabilities], sort_keys=True)


class ReportLimit(Exception):
    """Five new reports per node and kind in a rolling day."""


class ReportPoolFull(Exception):
    """Keys that are not active nodes have used their shared daily pool."""


class ReportNeedsNode(Exception):
    """Only problem reports (bug, diagnostic) are taken from keys that are not active nodes."""


UNREGISTERED_KINDS: Final = frozenset({"bug", "diagnostic"})


def is_active(conn: sqlite3.Connection, node: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM nodes WHERE fingerprint = ? AND status = 'active'", (node,)
        ).fetchone()
        is not None
    )


def unregistered_limit_reached(conn: sqlite3.Connection, now: datetime) -> bool:
    """Reports of keys that are not active nodes, all together, in a rolling day."""
    count = conn.execute(
        "SELECT count(*) FROM reports WHERE registered = 0 AND created_at > ?",
        (db.to_iso(now - timedelta(days=1)),),
    ).fetchone()[0]
    return bool(count >= protocol.MAX_UNREGISTERED_REPORTS_PER_DAY)


def report_receipt(node: str, signed: protocol.SignedReport) -> protocol.ReportReceived:
    digest = hashlib.sha256(sign.canonical(signed.report.model_dump(mode="json"))).hexdigest()
    id = hashlib.sha256(f"{node}:{digest}".encode()).hexdigest()
    return protocol.ReportReceived(id=id, kind=signed.report.kind)


def report_limit_reached(conn: sqlite3.Connection, node: str, kind: str, now: datetime) -> bool:
    count = conn.execute(
        "SELECT count(*) FROM reports WHERE node = ? AND kind = ? AND created_at > ?",
        (node, kind, db.to_iso(now - timedelta(days=1))),
    ).fetchone()[0]
    return bool(count >= protocol.MAX_REPORTS_PER_DAY)


def submit_report(
    conn: sqlite3.Connection, node: str, signed: protocol.SignedReport, now: datetime
) -> tuple[protocol.ReportReceived, bool]:
    received = report_receipt(node, signed)
    id, kind = received.id, received.kind
    with db.transaction(conn):
        if conn.execute("SELECT 1 FROM reports WHERE id = ?", (id,)).fetchone():
            return received, False
        if report_limit_reached(conn, node, kind, now):
            raise ReportLimit(node)
        registered = is_active(conn, node)
        if not registered and kind not in UNREGISTERED_KINDS:
            raise ReportNeedsNode(node)
        if not registered and unregistered_limit_reached(conn, now):
            raise ReportPoolFull(node)
        conn.execute(
            "INSERT INTO reports (id, node, kind, report_json, created_at, registered) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (id, node, kind, signed.model_dump_json(), db.to_iso(now), int(registered)),
        )
        log(conn, "report_received", node, {"id": id, "kind": kind, "registered": registered})
    return received, True
