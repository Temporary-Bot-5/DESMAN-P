"""Preview and confirm diagnostic reports."""

from __future__ import annotations

import hashlib
import re
from typing import Any

import click

from desman import diag_report
from desman.cli_args import FreeText
from desman.config_cli import load_config
from desman.core import db
from desman.global_cli import _report_command, _report_ready, journal, proposal_confirmation
from desman.i18n import t
from desman.net import protocol as p
from desman.net import registry
from desman.net.sign import canonical


@click.group("report")
def report_group() -> None:
    """Preview and send a diagnostic report."""


def _options(command: Any) -> Any:
    command = click.argument("text", cls=FreeText, required=False)(command)
    command = click.option(
        "--confirm", metavar="SHA256", help="Send only if this matches the preview's hash."
    )(command)
    return click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")(
        command
    )


@report_group.command("chat")
@click.option("--session", "ref", help="Select a chat session.")
@_options
def report_chat(ref: str | None, text: str | None, confirm: str | None, as_json: bool) -> None:
    """Report a chat session."""
    _run("chat", ref.strip() if ref is not None else None, text or "", confirm, as_json)


@report_group.command("task")
@click.argument("ref", metavar="ID")
@_options
def report_task(ref: str, text: str | None, confirm: str | None, as_json: bool) -> None:
    """Report a task."""
    _run("task", ref, text or "", confirm, as_json)


def _run(
    scope: p.DiagnosticScope, ref: str | None, text: str, confirm: str | None, as_json: bool
) -> None:
    manager = load_config()
    config = manager.load()
    _report_ready(config)
    address = registry(config)
    assert address is not None
    request_hash = hashlib.sha256(canonical([scope, ref, text])).hexdigest()
    with journal(None) as conn:
        if confirm is None:
            signed, _ = diag_report.build(conn, config, scope, ref, text)
            wire = p.SubmitReport(signed=signed).model_dump(mode="json", exclude_none=True)
            digest = proposal_confirmation(address, wire)
            diag_report.write_private(f"pending-{digest}-{request_hash}.json", canonical(wire))
        else:
            confirm = confirm.strip().casefold()
            try:
                if not re.fullmatch(r"[a-f0-9]{64}", confirm):
                    raise ValueError("invalid digest")
                pending = db.data_dir() / "reports" / f"pending-{confirm}-{request_hash}.json"
                with pending.open("rb") as file:
                    raw = file.read(p.MAX_BODY + 1)
                if len(raw) > p.MAX_BODY:
                    raise ValueError("oversized preview")
                signed = p.SubmitReport.model_validate_json(raw).signed
                if signed.report.kind != "diagnostic" or signed.report.scope != scope:
                    raise ValueError("invalid preview scope")
                if scope == "chat":
                    assert isinstance(signed.report, p.DiagnosticReport)
                    session = p.unpack(signed.report).session
                    row = conn.execute(
                        "SELECT temporary FROM sessions WHERE id = ?",
                        (session.id if session is not None else None,),
                    ).fetchone()
                    if row is None or row["temporary"]:
                        raise click.ClickException(t("Select a non-temporary chat session."))
            except (OSError, ValueError):
                raise click.ClickException(
                    t("The preview changed; nothing was sent. Preview it again.")
                ) from None
        _report_command(manager, conn, config, signed, confirm, as_json)
