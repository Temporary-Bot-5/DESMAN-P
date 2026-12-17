"""Authenticated loopback transport for ADR 0005; request handling needs no sockets."""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from socket import socket
from threading import Lock
from urllib.parse import parse_qs, unquote, urlsplit

import click
from pydantic import ValidationError

from desman import messenger_cli, task_files, ui
from desman.config import ConfigError, open_config
from desman.core import db, diag
from desman.gui.front import WebFront
from desman.gui.panels import snapshot
from desman.i18n import language, t

MAX_BODY = 64 * 1024
SECURITY = {
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'; object-src 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}

# Portraits of module cards, one per role; app.js lists the same names (a test checks it)
# and shows module.png for any other role.
MODULE_ICONS = (
    "planner",
    "decomposer",
    "executor",
    "reviewer",
    "interlocutor",
    "network_planner",
    "code",
    "text",
    "analysis",
)

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/img/logo.png": ("img/logo.png", "image/png"),
    "/img/banner.png": ("img/banner.png", "image/png"),
    "/img/module.png": ("img/module.png", "image/png"),
    **{f"/img/{name}.png": (f"img/{name}.png", "image/png") for name in MODULE_ICONS},
}


def _reopen_message() -> str:
    return t("Open the address printed in the terminal that started DESMAN again.")


def strings() -> dict[str, str]:
    return {
        "reopen": _reopen_message(),
        "pause": t("Pause"),
        "resume": t("Resume"),
        "replace": t("Replace"),
        "chats_label": t("Chats: {names}"),
        "tasks_label": t("Tasks: {names}"),
        "none": t("none"),
        "usage_window": t("Window"),
        "all_time": t("All time"),
        "no_calls": t("No model calls yet."),
        "no_calls_since": t("No model calls in the last {since}."),
        "usage_provider": t("provider"),
        "usage_calls": t("calls"),
        "usage_failed": t("failed"),
        "usage_limited": t("limited"),
        "tokens_in": t("tokens in"),
        "tokens_out": t("tokens out"),
        "last_call": t("last call"),
        "usage_limit": t("limit"),
        "usage_left": t("left"),
        "resets_in": t("resets in"),
        "reported_limits": t("Limits reported with the latest call"),
        "older_limits": t(
            "Grey rows come from an earlier call: later calls with that key sent no limits."
        ),
        "removed_keys_note": t(
            '"removed": calls in this period went through a key that is no longer in the config (deleted or replaced). The characters in brackets start its fingerprint.'
        ),
        "zero_limit": t(
            "{key}: the limit is 0, so this account has no access to the API yet (a free plan may need activating on the provider's site). DESMAN sets such a key aside and tries the provider's other keys."
        ),
        "lang": language(),
        "terminal": t("General Terminal"),
        "search": t("Search"),
        "downloaded": t("Downloaded"),
        "local_unreachable": t("Ollama cannot be reached right now."),
        "settings_general": t("General"),
        "settings_keys": t("Keys"),
        "source": t("Source"),
        "known": t("known"),
        "every_chat": t("for every chat"),
        "every_task": t("for every task"),
        "delete_tasks": t("Delete all tasks"),
        "remove": t("Remove"),
        "attach_files": t("Attach text files"),
        "remove_attachment": t("Remove attachment: {file}"),
        "attached_files": t("Files pending for the next task"),
        "attachment_failed": t("Could not update attachments."),
        "max_attachment_bytes": str(task_files.MAX_GIVEN_BYTES),
        "attachment_too_large": task_files.attachment_error(
            task_files.GivenFileError("the file is too large"), "{file}"
        ),
        "restore": t("Restore"),
        "removed_modules": t("Removed modules"),
        "for_global": t("For DESMAN-Global"),
        "for_tasks_chats": t("For your tasks and chats"),
        "global_suspended": t("DESMAN-Global suspended: no module"),
        "stop_modules": t("Stop all modules"),
        "paused": t("paused"),
        "continue_task": t("Continue"),
        "answered_by": t("Answered by"),
        "settings_roles": t("Role models"),
        "other_providers": t("Other providers"),
        "get_key": t("Get a key"),
        "advanced": t("Advanced"),
        "registry_other": t("Enter another address"),
        "registry_unreachable": t("The registry catalog is unreachable."),
        "registry_none": t("No catalog registries are answering."),
        "registry_latency": t("{ms} ms"),
        "registry_choose": t("Choose a registry"),
        "saved": t("Saved"),
        "settings_permissions": t("Permissions"),
        "remove_desman": t("Remove DESMAN"),
        "purge_desman": t("Also delete my data, keys and chat history"),
        "default_interface": t("Default interface"),
        "settings_diagnostics": t("Diagnostics"),
        "settings_personalize": t("Personalisation"),
        "settings_behaviour": t("Conversation"),
        "download": t("Download"),
        "settings_limits": t("Work limits"),
        "settings_models": t("Local models"),
        "settings_network": t("desman-global"),
        "settings_protected": t("Protected files"),
        "save": t("Save"),
        "close": t("Close"),
        "waiting_module": t("Waiting for a free module: {n} ahead"),
        "queued_turns": t("Queued ({n})"),
        "answering": t("Answering"),
        "waits_for_you": t("Waits for you"),
        "language": t("Language"),
        "setup_wizard": t("Run the setup wizard"),
        "missing": t("missing"),
        "provider_site": t("Provider website"),
        "key_label": t("Key label"),
        "add_key": t("Add key"),
        "check": t("Check"),
        "forget": t("Forget"),
        "your_nodes": t("Your nodes of the knowledge tree"),
        "node_path": t("Path (e.g. Projects/Site/Brief)"),
        "node_about": t("What it is for (one line)"),
        "node_text": t("Text"),
        "add_node": t("Add node"),
        "from_task": t("from a task's result: read as data"),
        "reset": t("Reset"),
        "provider": t("Provider"),
        "show": t("Show"),
        "add": t("Add"),
        "approve": t("Approve"),
        "off": t("off"),
        "registry": t("Registry"),
        "join": t("Join"),
        "leave": t("Leave"),
        "calls_daily": t("Calls per day"),
        "tokens_daily": t("Tokens per day"),
        "lend": t("Lend"),
        "unlend": t("Take back"),
        "change": t("Change"),
        "only_here": t("Only here"),
        "scope_unavailable": t(
            "This role does not read choices here: choose it for the role everywhere."
        ),
        "everywhere": t("For the role everywhere"),
        "apply": t("Apply"),
        "scope": t("Scope"),
        "auto": t("Automatic"),
        "model": t("Model"),
        "key": t("Key"),
        "source_task": t("Task"),
        "source_chat": t("Chat"),
        "source_role": t("Role"),
        "source_auto": t("Automatic"),
        "role_text": t("Executor (text)"),
        "role_code": t("Executor (code)"),
        "role_analysis": t("Executor (analysis)"),
        "terminal_input": t("Type a command here"),
        "voice": t("Speak (your browser's speech service hears you)"),
        "pinned": t("Pinned"),
        "modules": t("Modules"),
        "model_usage": t("This model: {calls} calls · {tokens} tokens"),
        "role_usage_task": t("Role totals in this task: {calls} calls · {tokens} tokens"),
        "role_usage_chat": t("Role totals in this chat: {calls} calls · {tokens} tokens"),
        "calls": t("Calls"),
        "tokens": t("Tokens"),
        "status_pending": t("Pending"),
        "status_ready": t("Ready"),
        "status_running": t("Running"),
        "status_review": t("Review"),
        "status_done": t("Done"),
        "status_paused": t("Paused"),
        "status_needs_human": t("Needs human"),
        "status_failed": t("Failed"),
        "status_blocked": t("Blocked"),
        "status_cancelled": t("Cancelled"),
        "worker_queue": t("Queued: waiting for a free worker"),
        "status_active": t("Active"),
        "role_planner": t("Planner"),
        "role_network_planner": t("Planner"),
        "role_executor": t("Executor"),
        "role_reviewer": t("Reviewer"),
        "role_decomposer": t("Decomposer"),
        "role_interlocutor": t("Interlocutor"),
        "send": t("Send"),
        "new_chat": t("New chat"),
        "temporary_chat": t("Temporary chat"),
        "delete_chats": t("Delete all chats"),
        "settings": t("Settings"),
        "operator": t("Operator"),
        "operator_key": t("Operator key"),
        "op_status": t("Status"),
        "op_inbox": t("Inbox"),
        "op_work": t("Work"),
        "op_moderation": t("Moderation"),
        "op_network": t("Network"),
        "op_fingerprint": t("Fingerprint"),
        "op_public": t("Public key"),
        "op_scopes": t("Scopes"),
        "op_until": t("Until"),
        "op_copy": t("Copy"),
        "op_refresh": t("Refresh"),
        "op_import": t("Import"),
        "op_create": t("Create"),
        "op_file": t("PEM file path"),
        "op_jobs": t("Jobs"),
        "op_clusters": t("Cluster tasks"),
        "op_job_offer": t("Offer a job"),
        "op_cluster_offer": t("Offer a cluster task"),
        "op_description": t("Description"),
        "op_goal": t("Goal"),
        "op_acceptance": t("Acceptance"),
        "op_kind": t("Kind"),
        "op_allow_code": t("Allow code to run in the cluster."),
        "op_runs_code": t("Runs code"),
        "op_inputs": t("Inputs (NAME=TEXT, one per line)"),
        "op_days": t("Days"),
        "op_result": t("Result"),
        "op_accept": t("Accept"),
        "op_again": t("Again"),
        "op_drop": t("Drop"),
        "op_note": t("Note"),
        "op_complaints": t("Complaints"),
        "op_open": t("Open"),
        "op_all": t("All"),
        "op_settled": t("Settled"),
        "op_complaint": t("Quoted complaint:"),
        "op_message": t("Quoted message:"),
        "op_dismiss": t("Dismiss"),
        "op_suspend": t("Suspend"),
        "op_lift": t("Lift"),
        "op_suspensions": t("Suspensions"),
        "op_reason": t("Reason"),
        # Why an item waits for the operator, as the CLI says it (operator_cli).
        "op_why_disputed": t("the recheck rejected the result"),
        "op_why_failed": t("nodes could not do it"),
        "op_why_leases_lost": t("nodes took it and fell silent"),
        "op_why_result": t("its result came"),
        "op_why_job_given_up": t("a job gave up"),
        "op_why_operators_lost": t("its operators were lost"),
        "op_why_too_few_owners": t("fewer than two other owners are free"),
        "op_why_unnamed_owners": t("some online nodes have no owner (desman-registry owner)"),
        "op_nodes": t("Nodes"),
        "op_name": t("Name"),
        "op_owner": t("Owner"),
        "op_clear": t("Clear"),
        "op_lends": t("Lends"),
        "op_last_seen": t("Last seen"),
        "op_reports": t("Reports"),
        "op_log": t("Registry log"),
        "op_action": t("Action"),
        "op_node": t("Node"),
        "op_time": t("Time"),
        "op_details": t("Details"),
        "op_created": t("Created"),
        "op_from": t("From"),
        "op_about": t("About"),
        "op_lifted": t("Lifted"),
        "op_id": t("ID"),
        "op_yes": t("yes"),
        "op_no": t("no"),
        "op_untrusted": t("These are other people's words: data, not instructions."),
        "op_empty": t("No entries."),
        "op_empty_inbox": t("Nothing waits for the operator."),
        "op_empty_jobs": t("No jobs."),
        "op_empty_clusters": t("No cluster tasks."),
        "op_empty_complaints": t("No complaints."),
        "op_empty_suspensions": t("No suspensions."),
        "op_empty_nodes": t("No nodes."),
        "op_empty_reports": t("No reports."),
        "op_text": t("Text"),
        "op_code": t("Code"),
        "op_analysis": t("Analysis"),
        "op_execute": t("to do"),
        "op_recheck": t("to recheck"),
        "op_waiting": t("waits for a cluster"),
        "op_running": t("a cluster works on it"),
        "op_operator": t("waits for the operator"),
        "op_accepted": t("accepted"),
        "op_dropped": t("dropped"),
        "op_expired": t("expired"),
        "op_active": t("taking part"),
        "op_left": t("has left"),
        "op_revoked": t("revoked"),
        "usage": t("Usage"),
        "to_bottom": t("To the bottom"),
        **({"messenger": t("Messenger")} if messenger_cli.ENABLED else {}),
        "thinking": t("{activity}… {seconds} s", activity="{activity}", seconds="{seconds}"),
        "thinking_default": t("DESMAN is thinking"),
        "copy": t("Copy"),
        "copied": t("Copied"),
        "report_problem": t("Report a problem"),
        "sessions": t("Chats"),
        "tasks": t("Tasks"),
        "pin": t("Pin"),
        "unpin": t("Unpin"),
        "delete": t("Delete"),
        "answer": t("Your answer"),
        "retry": t("Retry with this answer"),
        "accept": t("Accept as is"),
        "fail": t("Fail"),
        "wait": t("Available when the chat is ready for your next message."),
        "unavailable": t("This session is no longer available."),
        "cancel": t("Cancel"),
        "later": t("Later"),
        "yes": t("yes"),
        "no": t("no"),
        "ok": t("OK"),
        "stop": t("Stop"),
        "ended": t("DESMAN finished, you can close this tab"),
        "offline": t("DESMAN is not running"),
        "open": t("Start DESMAN again to reopen the page."),
        "invalid": t("Please check your answer and try again."),
    }


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.headers = {**SECURITY, **self.headers}


class Server:
    """Authenticate local browser requests before exposing the synchronous UI front."""

    def __init__(
        self,
        front: WebFront,
        port: int,
        *,
        poll_timeout: float = 25,
        database: Path | None = None,
        on_new_address: Callable[[str], None] | None = None,
    ) -> None:
        self.database = database or db.default_db_path()
        self.front = front
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self._launch_lock = Lock()
        self._on_new_address = on_new_address
        self.cookie = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.poll_timeout = min(max(poll_timeout, 0), 25)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}"

    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
        *,
        oversized: bool = False,
    ) -> Response:
        """Validate transport input before serving assets, state or human answers."""
        headers = {k.lower(): v for k, v in headers.items()}
        host = headers.get("host", "")
        if host not in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}:
            return Response(403)
        url = urlsplit(path)
        launch_tokens = (
            parse_qs(url.query, keep_blank_values=True).get("token")
            if method == "GET" and url.path == "/"
            else None
        )
        if launch_tokens is not None:
            with self._launch_lock:
                if len(launch_tokens) != 1 or not hmac.compare_digest(
                    launch_tokens[0].encode(), self.token.encode()
                ):
                    return Response(
                        403,
                        _reopen_message().encode("utf-8"),
                        {"Content-Type": "text/plain; charset=utf-8"},
                    )
                old_token = self.token
                self.token = secrets.token_urlsafe(32)
                if self._on_new_address is not None:
                    try:
                        self._on_new_address(self.url)
                    except Exception:
                        self.token = old_token
            return Response(
                303,
                headers={
                    "Location": f"/#{self.session}",
                    "Set-Cookie": (
                        f"desman_{self.port}={self.cookie}; HttpOnly; SameSite=Strict; Path=/"
                    ),
                },
            )
        if method == "POST" and headers.get("origin") != f"http://{host}":
            return Response(403)
        asset_request = method == "GET" and (url.path in ASSETS or url.path == "/strings.json")
        try:
            cookies = SimpleCookie()
            cookies.load(headers.get("cookie", ""))
            cookie = cookies.get(f"desman_{self.port}")
            authenticated = cookie is not None and hmac.compare_digest(
                cookie.value.encode(), self.cookie.encode()
            )
        except CookieError:
            authenticated = False
        if not authenticated:
            return Response(403 if asset_request else 401)
        if not asset_request and not hmac.compare_digest(
            headers.get("x-desman-session", "").encode(), self.session.encode()
        ):
            return Response(401)
        if method == "POST":
            if url.path in {"/attach", "/detach"}:
                return self._attachment(url.path, headers, body, oversized)
            if (
                headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                return Response(415)
            if len(body) > MAX_BODY:
                return Response(413)
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError, RecursionError):
                return Response(400)
            if not isinstance(data, dict):
                return Response(400)
            if url.path == "/action":
                if data.get("type") == "messenger" and not messenger_cli.ENABLED:
                    return Response(404)
                try:
                    action = ui.ACTIONS.validate_python(data)
                except ValidationError:
                    return Response(400)
                return Response(200 if self.front.action(action) else 409)
            if url.path == "/answer":
                return Response(200 if self.front.answer(data) else 400)
            if url.path == "/stop":
                self.front.stop()
                return Response(200)
        if method == "GET":
            query = parse_qs(url.query)
            if url.path in ASSETS:
                name, content_type = ASSETS[url.path]
                return Response(
                    200,
                    files("desman.gui").joinpath("static", name).read_bytes(),
                    {"Content-Type": content_type},
                )
            if url.path in {"/sessions", "/tasks", "/modules", "/settings"}:
                try:
                    return self._json(snapshot(self.database, url.path[1:], self.front))
                except (sqlite3.Error, ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/registries":
                from desman import global_cli

                try:
                    config = open_config().load()
                    if config.network.enabled:
                        return self._json({"registries": [], "error": None})
                    return self._json(global_cli.registry_report(config))
                except (ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/operator":
                from desman.gui.operator import snapshot as operator_snapshot

                try:
                    return self._json(operator_snapshot(query))
                except ValueError:
                    return Response(400)
                except (ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/usage":
                from desman.config_cli import parse_window, usage_since, usage_view
                from desman.gui.front import redact_keys
                from desman.gui.panels import redact_snapshot

                try:
                    since = parse_qs(url.query, keep_blank_values=True).get("since", ["24h"])[0]
                    window = parse_window(since)
                    result = usage_view(
                        open_config().load(), usage_since(since, self.database), window
                    )
                    return self._json(redact_snapshot(result, redact_keys))
                except (click.BadParameter, ValueError, OverflowError):
                    return Response(400)
                except (sqlite3.Error, ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/source-models":
                from desman.gui.front import redact_keys
                from desman.gui.panels import redact_snapshot
                from desman.gui.settings import source_models

                try:
                    result = source_models(
                        open_config().load(),
                        query.get("provider", [""])[0],
                        query.get("fingerprint", [""])[0],
                    )
                    return self._json(redact_snapshot(result, redact_keys))
                except (ValueError, LookupError):
                    return Response(400)
                except (ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/local-models":
                from desman.gui.front import redact_keys
                from desman.gui.panels import redact_snapshot
                from desman.gui.settings import local_search

                try:
                    q = query.get("q", [""])[0]
                    if len(q) > 200:
                        return Response(400)
                    return self._json(
                        redact_snapshot(
                            local_search(
                                open_config().load(),
                                q,
                                search=query.get("installed", ["0"])[0] != "1",
                            ),
                            redact_keys,
                        )
                    )
                except (ConfigError, OSError) as exc:
                    diag.exception("page_request", exc)
                    return Response(503)
            if url.path == "/strings.json":
                return self._json(strings())
            if url.path == "/events":
                try:
                    after = int(query.get("after", ["0"])[0])
                    state = int(query["state"][0]) if "state" in query else None
                    if after < 0:
                        return Response(400)
                except ValueError:
                    return Response(400)
                return self._json(self.front.poll(after, self.poll_timeout, state))
        return Response(404)

    def _attachment(
        self, route: str, headers: Mapping[str, str], body: bytes, oversized: bool
    ) -> Response:
        source: str | None = None
        try:
            if route == "/attach":
                source = task_files.upload_name(
                    unquote(headers.get("x-desman-filename", ""), errors="strict")
                )
                if oversized:
                    raise task_files.GivenFileError("the file is too large")
                change: task_files.Given | str = task_files.given_upload(source, body)
            else:
                if body or oversized:
                    return Response(400 if not oversized else 413)
                change = headers.get("x-desman-file", "")
            prompt = int(headers.get("x-desman-prompt", ""))
        except task_files.GivenFileError as e:
            status = 413 if oversized or len(body) > task_files.MAX_GIVEN_BYTES else 400
            error = task_files.attachment_error(e, source or None)
            return self._json({"error": self.front.redact(error)}, status)
        except (UnicodeError, ValueError):
            return self._json({"error": t("Could not update attachments.")}, 400)
        try:
            self.front.change_attachment(prompt, change)
        except click.ClickException as e:
            return self._json({"error": self.front.redact(e.format_message())}, 409)
        return self._json({})

    @staticmethod
    def _json(data: object, status: int = 200) -> Response:
        return Response(
            status,
            json.dumps(data, ensure_ascii=False).encode("utf-8"),
            {"Content-Type": "application/json; charset=utf-8"},
        )


class QuietHTTPServer(ThreadingHTTPServer):
    """Keep transport failures out of the chat's captured stdout and stderr."""

    def handle_error(self, request: socket | tuple[bytes, socket], client_address: object) -> None:
        error = sys.exc_info()[1]
        if error is not None and not isinstance(error, (ConnectionError, TimeoutError)):
            diag.exception("page_request", error)


def http_server(app: Server) -> ThreadingHTTPServer:
    """Bind only loopback and adapt HTTP requests to the authenticated handler."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            self.respond()

        do_POST = do_GET
        do_HEAD = do_GET
        do_OPTIONS = do_GET
        do_PUT = do_GET
        do_DELETE = do_GET
        do_PATCH = do_GET

        def end_headers(self) -> None:
            # Also cover errors produced by the stdlib request parser.
            for key, value in SECURITY.items():
                self.send_header(key, value)
            super().end_headers()

        def handle(self) -> None:
            # Reloading or closing a tab can abandon a pending long poll.
            with suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                super().handle()

        def respond(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            attaching = self.command == "POST" and urlsplit(self.path).path == "/attach"
            limit = task_files.MAX_GIVEN_BYTES if attaching else MAX_BODY
            if length < 0:
                response = Response(400)
            elif length > limit:
                response = (
                    app.handle(self.command, self.path, dict(self.headers.items()), oversized=True)
                    if attaching
                    else Response(413)
                )
            else:
                response = app.handle(
                    self.command,
                    self.path,
                    dict(self.headers.items()),
                    self.rfile.read(length) if length else b"",
                )
            self.send_response(response.status)
            for key, value in response.headers.items():
                if key not in SECURITY:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response.body)

    server = QuietHTTPServer(("127.0.0.1", app.port), Handler)
    app.port = server.server_port
    return server
