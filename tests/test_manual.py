"""Tests for the interlocutor's manual (ROADMAP C.10): its texts against the code, and the
lookup turn that reads them."""

from __future__ import annotations

import itertools
import json
import re
from typing import Any

import click
import pytest
from click.testing import CliRunner, Result

from desman import chat, commands, knowledge, manual, runs
from desman.cli import cli
from desman.config import ConfigManager, default_config_path
from desman.core import db
from desman.core.profile import Profile
from desman.core.sessions import Role, Sessions
from desman.interlocutor import AGAIN, CHAT, LAST, LOOKED_UP, LOOKUP, Interlocutor, tree_contents
from desman.llm.base import Request
from desman.llm.fake import FakeLLM
from helpers import make_config

# ── The texts ────────────────────────────────────────────────────────────────


def test_uninstall_manual_describes_the_preview_and_later_container_removal() -> None:
    topic = next(topic for topic in manual.TOPICS if topic.name == "data")
    assert "the preview or confirmation says the container will stay" in topic.text
    assert "Remove it later with docker rm -f desman-searxng" in topic.text


@pytest.mark.parametrize("topic", manual.TOPICS, ids=lambda topic: topic.name)
def test_every_command_a_topic_names_exists(topic: manual.Topic) -> None:
    """Check that every command in backticks has valid syntax for the chat or its launcher."""
    chat_commands = set(chat._commands())
    for quoted in re.findall(r"`([^`]*)`", topic.text):
        if quoted == "desman" or quoted in chat_commands:
            continue
        if re.fullmatch(r"desman( -\w)+", quoted):  # the chat's own options: `desman -t`
            assert typed(cli, quoted.split()[1:]), f"{topic.name}: `{quoted}`"
            continue
        assert quoted.startswith("/"), f"{topic.name}: `{quoted}` is not a chat command"
        words = quoted[1:].split()
        if words == ["gui", "shortcut"]:
            words = ["gui", "--shortcut"]
        if words in (["global", "cloud", "on"], ["global", "cloud", "off"]):
            words[-1] = "STATE"
        name = list(itertools.takewhile(lambda w: not w.startswith("-") and not w.isupper(), words))
        entry = commands.find(" ".join(name))
        assert entry is not None, f"{topic.name}: no command `{quoted}`"
        command = commands.cli_command(cli, entry.name)
        assert command is not None, f"{topic.name}: `{quoted}` is not in the CLI"
        assert typed(command, words[len(name) :]), f"{topic.name}: `{quoted}` would not run"
    assert topic.text.count("`") % 2 == 0, f"{topic.name}: an unclosed backtick"


def typed(command: click.Command, words: list[str]) -> bool:
    """Whether `words` (options; upper-case placeholders for values) are what `command` takes:
    known options, each given its value, every required argument and option there."""
    by_opt = {o: p for p in command.params for o in (*p.opts, *p.secondary_opts)}
    arguments = [p for p in command.params if isinstance(p, click.Argument)]
    seen: set[str | None] = set()
    positional = 0
    rest = iter(words)
    for word in rest:
        if word.isupper():
            positional += 1
        elif word in by_opt:
            option = by_opt[word]
            seen.add(option.name)
            takes_value = isinstance(option, click.Option) and not option.is_flag
            if takes_value and not next(rest, "").isupper():
                return False  # an option that takes a value, without one
        else:
            return False
    needed = [p.name for p in command.params if isinstance(p, click.Option) and p.required]
    return sum(a.required for a in arguments) <= positional <= len(arguments) and all(
        name in seen for name in needed
    )


@pytest.mark.parametrize("topic", manual.TOPICS, ids=lambda topic: topic.name)
def test_every_topic_is_short_and_listed_in_one_line(topic: manual.Topic) -> None:
    assert len(topic.text) <= manual.TOPIC_CHARS, f"{topic.name}: {len(topic.text)} chars"
    assert re.fullmatch(r"[a-z]+", topic.name)
    assert "\n" not in topic.about and len(topic.about) <= 100


def test_topics_have_unique_names_and_the_prompt_lists_each() -> None:
    assert len(manual.BY_NAME) == len(manual.TOPICS)
    listed = manual.contents().splitlines()
    assert [line.split(":")[0] for line in listed] == [f"- {t.name}" for t in manual.TOPICS]


# ── The lookup turn ──────────────────────────────────────────────────────────

REPLY = '{"type": "reply", "text": "A subtask that runs out of attempts waits for you."}'


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    llm = FakeLLM()
    monkeypatch.setattr(runs, "models", lambda config, conn, **_: runs.Models(llm, None))
    ConfigManager(default_config_path()).save(make_config(language="en", configured=True))
    return llm


def talk(*lines: str) -> Result:
    result = CliRunner().invoke(cli, [], input="".join(f"{line}\n" for line in lines))
    assert result.exit_code == 0, result.output
    return result


def turns(llm: FakeLLM) -> list[Request]:
    return [r for r in llm.calls if r.prompt.startswith(CHAT)]


def payload(request: Request) -> Any:
    return json.loads(request.prompt.split("\n", 1)[1])


def system(request: Request) -> str:
    return request.messages[0].content


def said() -> list[tuple[Role, str]]:
    sessions = Sessions(db.open_db(db.default_db_path()))
    latest = sessions.latest()
    assert latest is not None
    return [(m.role, m.text) for m in sessions.messages(latest.id)]


def test_the_prompt_lists_the_topics_not_their_texts(fake: FakeLLM) -> None:
    fake.on(CHAT, REPLY)
    talk("hi")
    (request,) = turns(fake)
    assert tree_contents() in system(request)
    assert LOOKUP.split("{topics}")[0] in system(request)
    assert manual.BY_NAME["retries"].text not in request.prompt + system(request)
    # The commands with their arguments, but what each does only in its node (ADR 0009).
    entry = commands.find("keys add")
    assert entry is not None and entry.about not in system(request)
    assert "- keys add {" in system(request)


def test_a_lookup_asks_again_with_the_topics_texts(fake: FakeLLM) -> None:
    fake.on(CHAT, '{"type": "lookup", "nodes": ["retries", " DESMAN/Manual/tasks"]}', REPLY)
    result = talk("what happens when a task keeps failing?")
    first, second = turns(fake)
    assert "knowledge" not in payload(first)
    assert payload(second)["knowledge"] == {
        "DESMAN/Manual/retries": {"text": manual.BY_NAME["retries"].text, "plan": False},
        "DESMAN/Manual/tasks": {"text": manual.BY_NAME["tasks"].text, "plan": False},
    }
    assert payload(second)["conversation"] == payload(first)["conversation"]
    assert LOOKED_UP.split("{again}")[0] in system(second)
    assert tree_contents() not in system(second) and LAST in system(second)
    assert "A subtask that runs out of attempts waits for you." in result.output
    assert said() == [  # the lookup itself is not part of the conversation
        (Role.USER, "what happens when a task keeps failing?"),
        (Role.INTERLOCUTOR, "A subtask that runs out of attempts waits for you."),
    ]


@pytest.mark.parametrize(
    "lookup",
    [
        '{"type": "lookup", "nodes": ["weather"]}',
        '{"type": "lookup", "nodes": []}',
        '{"type": "lookup", "nodes": ["tasks", "retries", "chat", "files"]}',
    ],
    ids=["unknown node", "no node", "too many"],
)
def test_a_bad_lookup_is_repaired_once(fake: FakeLLM, lookup: str) -> None:
    fake.on(CHAT, lookup, '{"type": "lookup", "nodes": ["chat"]}', REPLY)
    talk("how do sessions work?")
    first, repair, second = turns(fake)
    assert "nodes" in repair.prompt  # the model was shown what was wrong
    assert list(payload(second)["knowledge"]) == ["DESMAN/Manual/chat"]


def test_after_a_lookup_another_one_is_refused(fake: FakeLLM) -> None:
    again = '{"type": "lookup", "nodes": ["chat"]}'
    fake.on(CHAT, '{"type": "lookup", "nodes": ["tasks"]}', again, again)
    result = talk("tell me about tasks")
    assert len(turns(fake)) == 3  # the lookup, the turn with the texts, its one repair
    assert "made no sense" in result.output
    assert said() == [(Role.USER, "tell me about tasks")]  # the message is kept


def test_profile_edits_given_with_a_lookup_are_kept(fake: FakeLLM) -> None:
    config = make_config(language="en", configured=True)
    config.personalize = True
    ConfigManager(default_config_path()).save(config)
    lookup = {"type": "lookup", "nodes": ["profile"], "profile": [{"add": "Likes it short"}]}
    answer = {
        "type": "reply",
        "text": "I keep notes.",
        "profile": [{"add": "Likes it short"}, {"add": "Asks about DESMAN"}],
    }
    fake.on(CHAT, json.dumps(lookup), json.dumps(answer))
    result = talk("forget nothing; how do you note things? and be short")
    second = turns(fake)[1]
    assert payload(second)["profile_edits_given"] == [{"add": "Likes it short"}]
    notes = Profile(db.open_db(db.default_db_path())).notes()
    assert [n.text for n in notes] == ["Likes it short", "Asks about DESMAN"]  # once each
    assert "I keep notes." in result.output


def test_the_topics_texts_take_the_place_of_older_messages() -> None:
    sessions = Sessions(db.open_db(":memory:"))
    session = None
    for n in range(40):  # far more than the interlocutor's budget
        session = sessions.add(session, Role.USER, f"message {n} " + "word " * 80).session_id
    assert session is not None
    llm = FakeLLM().on(CHAT, '{"type": "lookup", "nodes": ["providers", "tasks"]}', REPLY)
    Interlocutor(llm, "en").turn(sessions.history(session, last=100))
    first, second = turns(llm)
    assert len(second.prompt) <= len(first.prompt) + 400  # about as large as the first
    assert len(payload(second)["conversation"]) < len(payload(first)["conversation"])
    assert payload(second)["conversation"][-1] == payload(first)["conversation"][-1]


def test_a_command_group_and_a_section_with_one_more_lookup(fake: FakeLLM) -> None:
    adr = "DESMAN/Docs/ADR/0009-knowledge-tree/Decision"
    fake.on(
        CHAT,
        '{"type": "lookup", "nodes": ["Commands/keys", "DESMAN/Docs/ADR/"]}',
        json.dumps({"type": "lookup", "nodes": [adr]}),
        REPLY,
    )
    result = talk("how will the knowledge tree work, and how do I add a key?", "/context")
    first, second, third = turns(fake)
    assert f"The last answer also read: Commands/keys, DESMAN/Docs/ADR/, {adr}." in result.output
    found = payload(second)["knowledge"]
    entry = commands.find("keys add")
    assert entry is not None and entry.about in found["Commands/keys"]["text"]
    assert "0009-knowledge-tree" in found["DESMAN/Docs/ADR/"]["contents"]
    assert AGAIN in system(second)  # a section opened: one more lookup allowed
    known = payload(third)["knowledge"]
    assert known[adr]["plan"] is True and "Commands/keys" in known  # kept, and the new one
    assert LAST in system(third)


def test_a_section_with_a_preamble_opens_as_a_section_and_texts_are_bounded() -> None:
    from desman.interlocutor import KNOWLEDGE_TOKENS, opened, resolve

    assert resolve("DESMAN/Docs/ROADMAP/") == "DESMAN/Docs/ROADMAP/"  # its table of contents
    assert resolve("DESMAN/Docs/ROADMAP") == "DESMAN/Docs/ROADMAP"  # its preamble node
    assert resolve("desman/docs/adr/") == "DESMAN/Docs/ADR/"  # any case, sections too
    assert resolve("commands/KEYS") == "Commands/keys" and resolve("Retries") == (
        "DESMAN/Manual/retries"
    )
    assert resolve("nowhere/") is None
    tree = knowledge.release_tree()
    longest = sorted(tree, key=lambda n: len(n.text))[-3:]
    found = opened([n.path for n in longest])
    size = sum(len(json.dumps(v, ensure_ascii=False)) for v in found.values()) // 4
    assert size <= KNOWLEDGE_TOKENS + 50
    assert any(v["text"].endswith("[… cut]") for v in found.values())


def test_files_topic_keeps_the_interlocutor_honesty_rule() -> None:
    assert (
        "The interlocutor itself does nothing: only DESMAN's own messages tell what was done."
        in manual.BY_NAME["files"].text
    )


def test_master_topic_explains_the_chat_setting_lifetime() -> None:
    assert "master mode for this session until the chat ends" in manual.BY_NAME["master"].text


@pytest.mark.parametrize("operator_access", [False, True])
def test_prompt_routes_reports_and_network_questions(
    monkeypatch: pytest.MonkeyPatch, operator_access: bool
) -> None:
    from desman import interlocutor
    from desman.core.sessions import History

    monkeypatch.setattr(interlocutor, "has_operator_key", lambda: operator_access)
    request = Interlocutor(FakeLLM(), "en", None).build_request(History(summary=None, messages=[]))
    system = request.messages[0].content
    assert "desman-global messenger (global messages)" not in system
    assert "offer the command report chat with scope chat" in system
    assert "global status command describes this node's state" in system
    assert ("Use operator nodes for the network's node list or count." in system) == operator_access


def test_a_cut_text_fits_with_its_escapes() -> None:
    from desman.core.context import CHARS_PER_TOKEN
    from desman.interlocutor import opened

    text = "line\n" * 4000  # each line break doubles in JSON
    tree = (knowledge.Node("DESMAN/Docs/many-lines", "lines", text),)
    found = opened(["DESMAN/Docs/many-lines"], room=500, tree=tree)
    cut = found["DESMAN/Docs/many-lines"]["text"]
    assert cut.endswith(" [… cut]")
    body = cut.removesuffix(" [… cut]")
    assert len(json.dumps(body, ensure_ascii=False)) <= 500 * CHARS_PER_TOKEN
    assert len(json.dumps(body, ensure_ascii=False)) > 500 * CHARS_PER_TOKEN - 10
