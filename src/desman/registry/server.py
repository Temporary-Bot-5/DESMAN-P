"""The registry's HTTP side (ADR 0004; ROADMAP G.4): `ThreadingHTTPServer`, plain HTTP.

G.7b lends proposals and accepts independent signed benchmark checks.

TLS is the reverse proxy's (docs/registry-deploy.md); the server listens on 127.0.0.1 unless
told otherwise. `Registry.handle()` is the whole of it and knows nothing of sockets: tests call
it through `httpx.MockTransport`, the HTTP handler below only reads a request and writes the
reply.

Every request is checked before anything else (`net.request.verify_request`): signature,
time, nonce; then whether its key is revoked; then its body against `net.protocol`. A refusal
is answered with a `protocol.Problem` and written to the journal with the key it claimed.
Node routes require an active node except where they establish its registration. Operator
routes authorize the current root assignment independently of node registration.

Work (G.6) is `registry/work.py`'s: `CLAIM` lends a job, `EXTEND` keeps the lease, `HAND_IN`
takes a signed result or verdict. A token that names no lease the caller holds now is refused
as `lease_lost` (409), like any refusal journaled; a node that leaves gives its leases back.

Clusters (ADR 0006, T.4b) are `registry/clusters.py`'s: a claim says whether the node takes
jobs and may lead; heartbeats and claims let the registry appoint by itself (`clusters.tick`,
with `appointer.key` from the registry's directory, read when it exists); `CLUSTERS_MINE`
answers a node's cluster (the operator's heartbeat) and `CLUSTER_RECORDS` takes its operator's
records.

What is answered before the signature is read (an unknown path, another method, a body over
`protocol.MAX_BODY`) is not journaled: nobody could be named, and anyone could fill the journal.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ValidationError

from desman.core import db
from desman.net import protocol, request, sign
from desman.net.sign import Reason, Refused
from desman.registry import (
    admin,
    checks,
    clusters,
    messenger,
    operator,
    releases,
    search,
    store,
    work,
)

DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8470
SOCKET_TIMEOUT: Final = 15.0
"""Seconds a connection may stay silent (a slow client cannot hold a thread for long)."""

NOT_REGISTERED: Final = "not_registered"
NOT_FOUND: Final = "not_found"
NOT_ALLOWED_METHOD: Final = "method_not_allowed"
TOO_LARGE: Final = "too_large"
PROPOSAL_LIMIT: Final = protocol.PROPOSAL_LIMIT
INTERNAL: Final = "internal"

M = TypeVar("M", bound=BaseModel)
_M_contra = TypeVar("_M_contra", bound=BaseModel, contravariant=True)


class MessengerHandler(Protocol[_M_contra]):
    def __call__(
        self,
        conn: sqlite3.Connection,
        who: str,
        asked: _M_contra,
        now: datetime,
        *,
        root: Ed25519PublicKey | None = None,
    ) -> BaseModel: ...


_STATUS: Final = {
    Reason.MALFORMED: HTTPStatus.BAD_REQUEST,
    Reason.REVOKED: HTTPStatus.FORBIDDEN,
    Reason.CONFLICT: HTTPStatus.CONFLICT,
}
"""Refusals that are not 401 (who sent it could not be told, or must not be served)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict[str, Any]

    def content(self) -> bytes:
        return json.dumps(self.body, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _problem(status: int, error: str, detail: str = "") -> Reply:
    return Reply(status, protocol.Problem(error=error, detail=detail).model_dump())


class _NotRegistered(Exception):
    """A signed request from a key that does not take part (never registered, or left)."""


def _ok(model: BaseModel) -> Reply:
    exclude = set()
    if isinstance(model, protocol.ClusterState):
        if not model.replan:
            exclude.add("replan")
        if not model.dropped_nodes:
            exclude.add("dropped_nodes")
    return Reply(HTTPStatus.OK, model.model_dump(mode="json", exclude=exclude))


Handler = Callable[[sqlite3.Connection, request.Caller, bytes, datetime], Reply]


class Registry:
    """The registry's answers, one database connection per request."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], datetime] = _utc_now,
        heartbeat_seconds: int = protocol.HEARTBEAT_SECONDS,
        root: Path | None = None,
        appointer: Path | None = None,
    ) -> None:
        self.path = path
        self._appointer_path = path.parent / store.APPOINTER_KEY if appointer is None else appointer
        self._appointer: sign.NodeKey | None = None
        self._clock = clock
        self._heartbeat = heartbeat_seconds
        self._root_path = root
        self._root: Ed25519PublicKey | None = None
        self._routes: dict[str, tuple[str, Handler]] = {
            protocol.REGISTER: ("POST", self._register),
            protocol.HEARTBEAT: ("POST", self._alive),
            protocol.LEAVE: ("POST", self._leave),
            protocol.TRUST: ("GET", self._trust),
            protocol.RELEASES: ("GET", self._releases),
            protocol.CLAIM: ("POST", self._claim),
            protocol.EXTEND: ("POST", self._extend),
            protocol.HAND_IN: ("POST", self._hand_in),
            protocol.CHECK_HAND_IN: ("POST", self._hand_in_check),
            protocol.CLUSTERS_MINE: ("GET", self._clusters_mine),
            protocol.CLUSTER_RECORDS: ("POST", self._cluster_records),
            protocol.SEARCH_ASK: ("POST", self._search_ask),
            protocol.SEARCH_NEXT: ("POST", self._search_next),
            protocol.SEARCH_ANSWER: ("POST", self._search_answer),
            protocol.PROPOSALS: ("POST", self._submit_proposal),
            protocol.REPORTS: ("POST", self._submit_report),
            protocol.MESSENGER_KEY: (
                "POST",
                self._messenger_route(protocol.PublishKey, messenger.publish_key),
            ),
            protocol.MESSENGER_PEER: (
                "POST",
                self._messenger_route(protocol.PeerQuery, messenger.peer),
            ),
            protocol.MESSENGER_NAME: (
                "POST",
                self._messenger_route(protocol.SetName, messenger.set_name),
            ),
            protocol.MESSENGER_CONTACT: (
                "POST",
                self._messenger_route(protocol.ContactAction, messenger.contact),
            ),
            protocol.MESSENGER_SEND: (
                "POST",
                self._messenger_route(protocol.SendMessage, messenger.send),
            ),
            protocol.MESSENGER_INBOX: (
                "POST",
                self._messenger_route(protocol.InboxQuery, messenger.inbox),
            ),
            protocol.MESSENGER_COMPLAIN: (
                "POST",
                self._messenger_route(protocol.Complain, messenger.complain),
            ),
        }

    @property
    def root(self) -> Ed25519PublicKey:
        """The root nodes check jobs against (`net/root.pub` unless told otherwise)."""
        if self._root is None:
            self._root = sign.load_root(
                sign.ROOT_PUB if self._root_path is None else self._root_path
            )
        return self._root

    @property
    def appointer(self) -> sign.NodeKey | None:
        """The key that signs appointments, once the person made it (`appointer create`)."""
        if self._appointer is None and self._appointer_path.exists():
            try:
                self._appointer = sign.load_node_key(self._appointer_path)
            except (sign.KeyFileError, OSError):
                return None  # appoints nobody; `desman-registry clusters` says why
        return self._appointer

    @property
    def online(self) -> timedelta:
        """How recent a heartbeat a free node has: two of its intervals."""
        return timedelta(seconds=2 * self._heartbeat)

    def _tick(self, conn: sqlite3.Connection, now: datetime) -> None:
        search.expire(conn, now)
        clusters.tick(conn, self.appointer, self.root, now, self.online)

    def expire_search(self) -> None:
        if self.path.with_name(store.UPDATE_MARKER).exists():
            return
        with store.connection(self.path) as conn:
            search.expire(conn, self._clock())

    def handle(
        self, method: str, target: str, headers: Iterable[tuple[str, str]], body: bytes
    ) -> Reply:
        if target.split("?", 1)[0] == "/healthz":
            if method != "GET":
                return _problem(HTTPStatus.METHOD_NOT_ALLOWED, NOT_ALLOWED_METHOD, "GET")
            if body:
                return _problem(HTTPStatus.BAD_REQUEST, "body_not_empty")
            try:
                with closing(
                    sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
                ) as conn:
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version != len(store.MIGRATIONS):
                        return Reply(503, {"status": "unavailable"})
                return Reply(200, {"status": "ok"})
            except (sqlite3.Error, OSError):
                return Reply(503, {"status": "unavailable"})
        if self.path.with_name(store.UPDATE_MARKER).exists():
            return _problem(HTTPStatus.SERVICE_UNAVAILABLE, "update_in_progress")
        path = target.split("?", 1)[0]
        route = self._routes.get(path)
        operator_route = operator.ROUTES.get(path)
        if path.startswith(protocol.SEARCH_STATE):
            search_id = path.removeprefix(protocol.SEARCH_STATE)
            if re.fullmatch(r"[a-f0-9]{32}", search_id):

                def state(
                    conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
                ) -> Reply:
                    _no_body(body, caller)
                    search.expire(conn, now)
                    return _ok(search.get(conn, self._active(conn, caller), search_id))

                route = ("GET", state)
        if operator_route is not None:
            wanted = "POST"
        elif route is not None:
            wanted = route[0]
        else:
            return _problem(HTTPStatus.NOT_FOUND, NOT_FOUND)
        if method != wanted:
            return _problem(HTTPStatus.METHOD_NOT_ALLOWED, NOT_ALLOWED_METHOD, wanted)
        if len(body) > protocol.MAX_BODY:
            return _problem(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, TOO_LARGE)
        now = self._clock()
        with store.connection(self.path) as conn:
            try:
                caller = request.verify_request(
                    method, target, body, headers, now=now, seen=store.NonceStore(conn)
                )
                if operator_route is not None:
                    if target != path:
                        raise operator.Refusal("malformed", HTTPStatus.BAD_REQUEST)
                    return self._handle_operator(conn, caller, body, now, path, operator_route)
                if store.is_revoked(conn, caller.fingerprint):
                    raise Refused(Reason.REVOKED, "this key is revoked", signer=caller.fingerprint)
                assert route is not None
                return route[1](conn, caller, body, now)
            except Refused as e:
                self._refused(
                    conn, e.signer, e.reason.value, method, path if operator_route else target
                )
                return _problem(_STATUS.get(e.reason, HTTPStatus.UNAUTHORIZED), e.reason.value)
            except operator.Refusal as e:
                self._refused(conn, caller.fingerprint, e.reason, method, path)
                return _problem(e.status, e.reason)
            except _NotRegistered:
                self._refused(conn, caller.fingerprint, NOT_REGISTERED, method, target)
                return _problem(HTTPStatus.FORBIDDEN, NOT_REGISTERED)
            except search.Refusal as e:
                self._refused(conn, caller.fingerprint, str(e), method, path)
                status = (
                    HTTPStatus.TOO_MANY_REQUESTS if str(e) == "too_many" else HTTPStatus.NOT_FOUND
                )
                return _problem(status, str(e))
            except messenger.Refusal as e:
                self._refused(conn, caller.fingerprint, str(e), method, target)
                return _problem(HTTPStatus.FORBIDDEN, str(e))
            except work.LeaseLost:
                self._refused(conn, caller.fingerprint, work.LEASE_LOST, method, target)
                return _problem(HTTPStatus.CONFLICT, work.LEASE_LOST)

    def _operator(
        self,
        conn: sqlite3.Connection,
        caller: request.Caller,
        scope: sign.Scope | None,
        now: datetime,
    ) -> protocol.OperatorIdentity:
        assigned = operator.assignment(conn, caller.fingerprint, self.root, now)
        if scope is not None and scope not in assigned.scopes:
            raise operator.Refusal("scope", HTTPStatus.FORBIDDEN)
        return protocol.OperatorIdentity(
            fingerprint=caller.fingerprint,
            scopes=sorted(assigned.scopes),
            until=assigned.expires_at,
        )

    def _handle_operator(
        self,
        conn: sqlite3.Connection,
        caller: request.Caller,
        body: bytes,
        now: datetime,
        path: str,
        route: operator.Route,
    ) -> Reply:
        try:
            with db.transaction(conn):
                identity = self._operator(conn, caller, route.scope, now)
                context = operator.Actions(
                    conn, self.root, now, lambda: self.appointer, self.online, identity
                )
                result, id = route.perform(context, body)
                if route.writes:
                    details = {"path": path}
                    if id is not None:
                        details["id"] = id
                    store.log(conn, "operator", caller.fingerprint, details)
                elif path == protocol.OPERATOR_COMPLAINT:
                    store.log(conn, "operator_read_complaint", caller.fingerprint, {"id": id})
                return _ok(result)
        except Refused as e:
            if e.reason is Reason.REPLAY:
                raise operator.Refusal(e.reason.value, HTTPStatus.CONFLICT) from e
            raise Refused(e.reason, str(e), id=e.id, signer=caller.fingerprint) from e
        except store.RecordTermError as e:
            raise operator.Refusal("term", HTTPStatus.BAD_REQUEST) from e
        except admin.Missing as e:
            raise operator.Refusal("not_found", HTTPStatus.NOT_FOUND) from e
        except admin.Ambiguous as e:
            raise operator.Refusal("ambiguous", HTTPStatus.CONFLICT) from e
        except admin.AlreadySettled as e:
            raise operator.Refusal("already_settled", HTTPStatus.CONFLICT) from e
        except admin.AdminError as e:
            raise operator.Refusal("invalid_decision", HTTPStatus.CONFLICT) from e

    def _search_ask(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        asked = _body(protocol.SearchAsk, body, caller)
        search.expire(conn, now)
        return _ok(search.ask(conn, self._active(conn, caller), asked, now))

    def _search_next(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        poll = _body(protocol.SearchPoll, body, caller)
        search.expire(conn, now)
        return _ok(search.next_jobs(conn, self._active(conn, caller), poll.limit, now))

    def _search_answer(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        result = _body(protocol.SearchAnswer, body, caller)
        search.expire(conn, now)
        return _ok(search.answer(conn, self._active(conn, caller), result, now))

    def _messenger_route(self, model: type[M], perform: MessengerHandler[M]) -> Handler:
        def route(
            conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
        ) -> Reply:
            asked = _body(model, body, caller)
            with db.transaction(conn):
                self._active(conn, caller)
                return _ok(perform(conn, caller.fingerprint, asked, now, root=self.root))

        return route

    def _refused(
        self, conn: sqlite3.Connection, signer: str | None, reason: str, method: str, target: str
    ) -> None:
        with db.transaction(conn):
            store.log(
                conn, "refused", signer, {"reason": reason, "method": method, "path": target[:200]}
            )

    # ── Routes ───────────────────────────────────────────────────────────────

    def _state(self, fingerprint: str) -> Reply:
        return _ok(protocol.NodeState(node=fingerprint, heartbeat_seconds=self._heartbeat))

    def _register(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        asked = _body(protocol.Register, body, caller)
        moment = db.to_iso(now)
        with db.transaction(conn):
            known = store.node(conn, caller.fingerprint)
            conn.execute(
                "INSERT INTO nodes (fingerprint, public_key, status, capabilities_json,"
                " registered_at, last_seen) VALUES (?, ?, 'active', ?, ?, ?)"
                " ON CONFLICT (fingerprint) DO UPDATE SET status = 'active',"
                " capabilities_json = excluded.capabilities_json, last_seen = excluded.last_seen,"
                " takes_jobs = 0",
                (
                    caller.fingerprint,
                    caller.public,
                    store.capabilities_json(asked.capabilities),
                    moment,
                    moment,
                ),
            )
            store.log(
                conn,
                "registered",
                caller.fingerprint,
                {
                    "again": known is not None,
                    "capabilities": [c.model_dump(mode="json") for c in asked.capabilities],
                },
            )
        return self._state(caller.fingerprint)

    def _active(self, conn: sqlite3.Connection, caller: request.Caller) -> store.Node:
        found = store.node(conn, caller.fingerprint)
        if found is None or found.status != "active":
            raise _NotRegistered
        return found

    def _alive(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        asked = _body(protocol.Heartbeat, body, caller)
        with db.transaction(conn):
            found = self._active(conn, caller)
            conn.execute(
                "UPDATE nodes SET last_seen = ? WHERE fingerprint = ?",
                (db.to_iso(now), caller.fingerprint),
            )
            if asked.capabilities is not None and asked.capabilities != found.capabilities:
                conn.execute(
                    "UPDATE nodes SET capabilities_json = ? WHERE fingerprint = ?",
                    (store.capabilities_json(asked.capabilities), caller.fingerprint),
                )
                store.log(
                    conn,
                    "capabilities",
                    caller.fingerprint,
                    {"capabilities": [c.model_dump(mode="json") for c in asked.capabilities]},
                )
        self._tick(conn, now)
        return self._state(caller.fingerprint)

    def _leave(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        _no_body(body, caller)
        with db.transaction(conn):
            found = store.node(conn, caller.fingerprint)
            if found is None:
                raise _NotRegistered
            if found.status == "left":
                return _ok(protocol.Left(node=caller.fingerprint, changed=False))
            conn.execute(
                "UPDATE nodes SET status = 'left', capabilities_json = '[]', last_seen = ?"
                " WHERE fingerprint = ?",
                (db.to_iso(now), caller.fingerprint),
            )
            store.log(conn, "left", caller.fingerprint)
            work.withdraw(conn, caller.fingerprint, now)
        return _ok(protocol.Left(node=caller.fingerprint, changed=True))

    def _trust(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        _no_body(body, caller)
        with db.read_snapshot(conn):
            self._active(conn, caller)
            records = store.handed_out(conn, now)
        return _ok(protocol.TrustState(records=records))

    def _releases(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        _no_body(body, caller)
        with db.read_snapshot(conn):
            self._active(conn, caller)
            records = releases.handed_out(conn)
        return _ok(protocol.Releases(records=records))

    def _claim(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        asked = _body(protocol.Claim, body, caller)
        with db.transaction(conn):
            found = self._active(conn, caller)
            if (found.takes_jobs, found.lead) != (asked.jobs, asked.lead):
                conn.execute(
                    "UPDATE nodes SET takes_jobs = ?, lead = ? WHERE fingerprint = ?",
                    (int(asked.jobs), int(asked.lead), caller.fingerprint),
                )
                store.log(
                    conn, "claims", caller.fingerprint, {"jobs": asked.jobs, "lead": asked.lead}
                )
        self._tick(conn, now)
        found = self._active(conn, caller)
        offered = work.claim(
            conn, found, self.root, now, jobs=asked.jobs, proposals=asked.proposals
        )
        return _ok(
            protocol.Offer(check=offered)
            if isinstance(offered, protocol.ProposalWork)
            else protocol.Offer(work=offered)
        )

    def _extend(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        asked = _body(protocol.Extend, body, caller)
        found = self._active(conn, caller)
        return _ok(work.extend(conn, found, asked.lease, now))

    def _hand_in(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        given = _body(protocol.HandIn, body, caller)
        found = self._active(conn, caller)
        return _ok(work.hand_in(conn, found, given, now))

    def _clusters_mine(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        _no_body(body, caller)
        found = self._active(conn, caller)
        return _ok(clusters.poll(conn, found, self.appointer, self.root, now, self.online))

    def _cluster_records(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        given = _body(protocol.ClusterHandIn, body, caller)
        found = self._active(conn, caller)
        self._tick(conn, now)
        return _ok(clusters.hand_in(conn, found, given, self.root, now))

    def _hand_in_check(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        """Keep an independent proposal benchmark check (G.7b)."""
        given = _body(protocol.HandInCheck, body, caller)
        return _ok(checks.hand_in(conn, self._active(conn, caller), given, now))

    def _submit_proposal(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        """Store the proposal body authenticated by this request's node signature."""
        asked = _body(protocol.SubmitProposal, body, caller)
        self._active(conn, caller)
        if len(body) > protocol.MAX_PROPOSAL_BYTES:
            raise Refused(Reason.MALFORMED, "proposal is too large", signer=caller.fingerprint)
        if asked.signed.signer != caller.fingerprint:
            raise Refused(
                Reason.UNKNOWN_SIGNER,
                "proposal signer is not the request node",
                signer=caller.fingerprint,
            )
        try:
            caller.key.verify(
                base64.b64decode(asked.signed.signature, validate=True),
                sign.canonical(asked.signed.submission.model_dump(mode="json")),
            )
        except (InvalidSignature, binascii.Error) as e:
            raise Refused(Reason.FORGED, "bad proposal signature", signer=caller.fingerprint) from e
        try:
            found, _ = store.submit_proposal(conn, caller.fingerprint, asked.signed, now)
        except store.ProposalLimit:
            self._refused(conn, caller.fingerprint, PROPOSAL_LIMIT, "POST", protocol.PROPOSALS)
            return _problem(HTTPStatus.FORBIDDEN, PROPOSAL_LIMIT)
        except ValueError as e:
            raise Refused(Reason.CONFLICT, str(e), signer=caller.fingerprint) from e
        return _ok(
            protocol.ProposalReceived(
                id=found.id,
                proposal=found.submission.proposal,
                evaluation=found.submission.evaluation,
                status="submitted",
            )
        )

    def _submit_report(
        self, conn: sqlite3.Connection, caller: request.Caller, body: bytes, now: datetime
    ) -> Reply:
        """Store the report body authenticated by this request's node signature.

        The signer need not be a registered node (ADR 0022): a person whose node lends nothing
        never registers, yet may report a problem. Revoked keys were refused before this; keys
        that are not active nodes share one daily limit (`MAX_UNREGISTERED_REPORTS_PER_DAY`)."""
        asked = _body(protocol.SubmitReport, body, caller)
        if len(body) > protocol.report_limit(asked.signed.report):
            raise Refused(Reason.MALFORMED, "report is too large", signer=caller.fingerprint)
        if asked.signed.signer != caller.fingerprint:
            raise Refused(
                Reason.UNKNOWN_SIGNER,
                "report signer is not the request node",
                signer=caller.fingerprint,
            )
        try:
            caller.key.verify(
                base64.b64decode(asked.signed.signature, validate=True),
                protocol.report_content(asked.signed.report),
            )
        except (InvalidSignature, binascii.Error) as e:
            raise Refused(Reason.FORGED, "bad report signature", signer=caller.fingerprint) from e
        try:
            if asked.signed.report.kind == "diagnostic":
                own = store.report_limit_reached(conn, caller.fingerprint, "diagnostic", now)
                pool = not store.is_active(
                    conn, caller.fingerprint
                ) and store.unregistered_limit_reached(conn, now)
                if own or pool:
                    # An already validated submission can still be retried at the limit.
                    receipt = store.report_receipt(caller.fingerprint, asked.signed)
                    if conn.execute("SELECT 1 FROM reports WHERE id = ?", (receipt.id,)).fetchone():
                        return _ok(receipt)
                    if own:
                        raise store.ReportLimit(caller.fingerprint)
                    raise store.ReportPoolFull(caller.fingerprint)
                try:
                    protocol.unpack(asked.signed.report)
                except ValueError as exc:
                    raise Refused(
                        Reason.MALFORMED, "invalid diagnostic report", signer=caller.fingerprint
                    ) from exc
            found, _ = store.submit_report(conn, caller.fingerprint, asked.signed, now)
        except store.ReportLimit:
            self._refused(conn, caller.fingerprint, protocol.REPORT_LIMIT, "POST", protocol.REPORTS)
            return _problem(HTTPStatus.FORBIDDEN, protocol.REPORT_LIMIT)
        except store.ReportPoolFull:
            self._refused(
                conn, caller.fingerprint, protocol.REPORT_POOL_FULL, "POST", protocol.REPORTS
            )
            return _problem(HTTPStatus.FORBIDDEN, protocol.REPORT_POOL_FULL)
        except store.ReportNeedsNode:
            raise _NotRegistered from None
        except Refused:
            raise
        except ValueError as e:
            raise Refused(Reason.CONFLICT, str(e), signer=caller.fingerprint) from e
        return _ok(found)


def _body(model: type[M], body: bytes, caller: request.Caller) -> M:
    try:
        return model.model_validate_json(body or b"{}")
    except ValidationError as e:
        raise Refused(
            Reason.MALFORMED, f"{e.error_count()} problem(s) in the body", signer=caller.fingerprint
        ) from e


def _no_body(body: bytes, caller: request.Caller) -> None:
    if body:
        raise Refused(Reason.MALFORMED, "this request has no body", signer=caller.fingerprint)


# ── HTTP ─────────────────────────────────────────────────────────────────────


def handler_for(registry: Registry) -> type[BaseHTTPRequestHandler]:
    class RegistryHandler(BaseHTTPRequestHandler):
        server_version = "desman-registry"

        def version_string(self) -> str:
            return self.server_version  # no Python version on the wire

        timeout = SOCKET_TIMEOUT
        # HTTP/1.0: one request per connection, so a refused body never lingers on it.

        def _serve(self) -> None:
            if self.headers.get("Transfer-Encoding"):
                self._reply(_problem(HTTPStatus.LENGTH_REQUIRED, "length_required"))
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._reply(_problem(HTTPStatus.BAD_REQUEST, Reason.MALFORMED.value))
                return
            if length > protocol.MAX_BODY:
                self._reply(_problem(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, TOO_LARGE))
                return
            body = self.rfile.read(length) if length else b""
            try:
                reply = registry.handle(self.command, self.path, self.headers.items(), body)
            except Exception as e:
                self.log_error("%s", f"{type(e).__name__}: {e}")
                reply = _problem(HTTPStatus.INTERNAL_SERVER_ERROR, INTERNAL)
            self._reply(reply)

        def _reply(self, reply: Reply) -> None:
            content = reply.content()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        do_GET = _serve
        do_POST = _serve
        do_PUT = _serve
        do_DELETE = _serve
        do_PATCH = _serve

    return RegistryHandler


class _RegistryServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, host: str, port: int, registry: Registry) -> None:
        self.registry = registry
        self._next_expiry = time.monotonic()
        super().__init__((host, port), handler_for(registry))

    def service_actions(self) -> None:
        now = time.monotonic()
        if now >= self._next_expiry:
            self._next_expiry = now + 5
            try:
                self.registry.expire_search()
            except sqlite3.Error as e:
                logging.getLogger(__name__).warning("Search expiry failed: %s", type(e).__name__)


def make_server(
    registry: Registry, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT
) -> ThreadingHTTPServer:
    return _RegistryServer(host, port, registry)
