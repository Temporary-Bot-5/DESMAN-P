"""The page reports through the catalog, retaining the open chat and terminal output."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from desman import global_cli, ui
from desman.chat import Chat
from desman.config import Network, open_config
from desman.core import db
from desman.core.sessions import Role, Sessions
from desman.net import protocol, sign
from helpers import make_config


@pytest.mark.parametrize("mode", ["off", "decline", "send", "secret", "empty"])
def test_report_action(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    config = make_config(api_keys={"GROQ_API_KEY": "private-key-marker"})
    if mode not in ("off", "empty"):
        config.network = Network(enabled=True, registry="https://registry.test")
        sign.node_key(sign.default_node_key_path())
    open_config().save(config)
    conn = db.open_db(":memory:")
    sessions = Sessions(conn)
    chat = Chat(sessions)
    session = sessions.add(None, Role.USER, "open chat").session_id
    chat.session_id = session
    description = (
        "private-key-marker" if mode == "secret" else "" if mode == "empty" else "It crashes"
    )
    monkeypatch.setattr(ui, "text", lambda question: description)
    previews: list[tuple[Path, dict[str, Any]]] = []
    sent: list[Any] = []

    def confirmed(question: str, *, default: bool) -> bool:
        assert not default
        path = Path(question.split("Preview file: ", 1)[1].splitlines()[0])
        previews.append((path, json.loads(path.read_text(encoding="utf-8"))))
        return mode == "send"

    def send(*args: Any, **kwargs: Any) -> protocol.ReportReceived:
        sent.append(args[2])
        return protocol.ReportReceived(id="receipt", kind="diagnostic")

    monkeypatch.setattr(ui, "confirm", confirmed)
    monkeypatch.setattr(global_cli, "send_report", send)
    chat._action(ui.ACTIONS.validate_python({"type": "report_problem"}))
    assert chat.session_id == session and not chat.in_terminal
    assert len(sessions.messages(session)) == 1
    output = "\n".join(m.text for m in sessions.messages(sessions.terminal()))
    assert "private-key-marker" not in output
    if mode in ("send", "decline", "secret"):
        [(path, payload)] = previews
        assert path.exists() is (mode == "send")
        assert payload["meta"]["text"] == ("[key removed]" if mode == "secret" else description)
        assert payload["session"]["messages"][0]["text"] == "open chat"
    else:
        assert not previews
    assert len(sent) == int(mode == "send")
    if mode == "off":
        assert "desman-global" in output
    if mode == "send":
        assert "receipt" in output
    conn.close()


def test_report_action_is_strict() -> None:
    with pytest.raises(ValidationError):
        ui.ACTIONS.validate_python({"type": "report_problem", "text": "untrusted"})


@pytest.mark.parametrize("temporary", [False, True])
def test_report_uses_page_text_and_confirmation(
    monkeypatch: pytest.MonkeyPatch, temporary: bool
) -> None:
    import threading

    from desman.gui.front import WebFront

    config = make_config()
    config.network = Network(enabled=True, registry="https://registry.test")
    open_config().save(config)
    sign.node_key(sign.default_node_key_path())
    conn = db.open_db(":memory:")
    history = Sessions(conn)
    session = history.add(None, Role.USER, "Open chat", temporary=temporary).session_id
    chat = Chat(history, temporary=temporary)
    chat.session_id = session
    front = WebFront()
    prompts: list[dict[str, Any]] = []
    sent: list[Any] = []
    monkeypatch.setattr(global_cli, "send_report", lambda *a, **kw: sent.append(a))

    def answer() -> None:
        previous = None
        for value in ("Page problem", False):
            with front.condition:
                if not front.condition.wait_for(
                    lambda: (
                        front.prompt is not None
                        and (not prompts or front.prompt["id"] != prompts[-1]["id"])
                    ),
                    timeout=3,
                ):
                    return
                assert front.prompt is not None
                prompt = dict(front.prompt)
            prompts.append(prompt)
            previous = prompt["id"]
            front.answer({"id": previous, "value": value})

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    with ui.use(front):
        chat._action(ui.ACTIONS.validate_python({"type": "report_problem"}))
    thread.join(3)
    assert not thread.is_alive()
    assert [p["kind"] for p in prompts] == ["text", "confirm"]
    question = prompts[1]["question"]
    assert "registry.test" in question
    terminal = chat.sessions.messages(chat.sessions.terminal())
    assert not sent
    assert not list((db.data_dir() / "reports").glob("report-*.json"))
    if temporary:
        assert "No preview file is kept." in question
        assert "Page problem" in question
        assert not terminal
    else:
        assert "Preview file" in question
        assert "Page problem" not in question
        assert "Nothing changed" in terminal[-1].text
    conn.close()


def test_report_action_only_answers_an_open_line() -> None:
    import threading

    from desman.gui.front import WebFront
    from desman.gui.server import Server
    from test_gui import headers

    front = WebFront()
    app = Server(front, 12345, poll_timeout=0)
    body = b'{"type":"report_problem"}'
    assert app.handle("POST", "/action", headers(app), body).status == 409
    received: list[Any] = []
    thread = threading.Thread(target=lambda: received.append(front.line()))
    thread.start()
    with front.condition:
        assert front.condition.wait_for(lambda: front.prompt is not None, timeout=2)
    assert app.handle("POST", "/action", headers(app), body).status == 200
    thread.join(2)
    assert received == [ui.ACTIONS.validate_python({"type": "report_problem"})]
    assert app.handle("POST", "/action", headers(app), body).status == 409


def test_cancelling_the_description_returns_to_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel on the description window is not an end of the chat (Devin, PR #101)."""
    open_config().save(make_config())
    conn = db.open_db(":memory:")
    sessions = Sessions(conn)
    chat = Chat(sessions)
    session = sessions.add(None, Role.USER, "open chat").session_id
    chat.session_id = session

    def cancel(question: str) -> str:
        raise ui.Cancelled

    monkeypatch.setattr(ui, "text", cancel)
    chat._action(ui.ACTIONS.validate_python({"type": "report_problem"}))  # raises nothing
    assert chat.session_id == session
    conn.close()
