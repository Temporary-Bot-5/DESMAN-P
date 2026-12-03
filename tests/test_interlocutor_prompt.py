"""The interlocutor's turn prompt is sent with every chat message: it must leave room for the
conversation within the smallest request limit of a chat model (Groq qwen: 6000 tokens, as the
router estimates them). It was over that limit once, and the chat silently skipped qwen. What
it shortens must still name real commands and nodes."""

from __future__ import annotations

import re

import pytest

from desman import commands, interlocutor, knowledge
from desman.config import Behaviour
from desman.core.sessions import History
from desman.llm import catalog, router
from desman.llm.fake import FakeLLM

ROOM_FOR_THE_CONVERSATION = 500
"""Tokens of the smallest request limit left for the first messages, profile notes and the
person's nodes (more of them move the chat to a model with a larger limit, as a long
conversation does). The operator's commands are named on one line, without arguments. The
messenger's lines count as shipped (hidden now): showing it must make room for them."""


@pytest.mark.parametrize("operator_access", [False, True])
def test_the_turn_prompt_leaves_room_for_the_conversation(
    monkeypatch: pytest.MonkeyPatch, operator_access: bool
) -> None:
    monkeypatch.setattr(interlocutor, "has_operator_key", lambda: operator_access)
    talker = interlocutor.Interlocutor(
        FakeLLM(), "en", profile=[], behaviour=Behaviour(length="short"), nodes=()
    )
    request = talker.build_request(History(summary=None, messages=[]))
    smallest = min(
        m.request_tokens
        for models in catalog.CATALOG.values()
        for m in models
        if m.request_tokens is not None
    )
    room = ROOM_FOR_THE_CONVERSATION
    assert router.estimated_tokens(request) + room <= smallest


def test_every_name_of_a_merged_command_line_is_a_command() -> None:
    listing = commands.for_model(about=False)
    merged = 0
    *lines, operating = listing.splitlines()
    names = operating.removeprefix("- operator ").split(" (", 1)[0].split("|")
    assert "look up Commands/operator" in operating and len(names) > 10
    for name in names:
        assert commands.find(f"operator {name}") is not None, name
    for line in lines:
        words = line[2:].split(" {", 1)[0].split(" ", 1)
        if len(words) == 2 and "|" in words[1]:
            merged += 1
            for rest in words[1].split("|"):
                assert commands.find(f"{words[0]} {rest}") is not None, line
        else:
            assert commands.find(" ".join(words)) is not None, line
    assert merged
    assert "- retry {" in listing and "- accept {" in listing  # one-word commands stay apart
    assert '"' not in re.sub(r'"[a-z_]+"', "", listing)  # argument names unquoted


def test_every_document_and_topic_listed_can_be_looked_up() -> None:
    tree = knowledge.release_tree()
    contents = interlocutor.tree_contents()
    topics = re.findall(r"^  - ([^:]+):", contents, re.M)
    docs = contents.rsplit("NAME one of: ", 1)[1].split("; more:")[0]
    docs = re.sub(r" \(also guide-XX, XX: [a-z, ]+\)", "", docs).split(", ")
    assert topics and len(docs) > 5 and "ADR [plan]" in docs
    for topic in topics:
        assert knowledge.resolve(tree, f"DESMAN/Manual/{topic}") is not None, topic
    for doc in docs:
        name = doc.removesuffix(" [plan]")
        assert knowledge.resolve(tree, f"DESMAN/Docs/{name}") is not None, name
        assert knowledge.resolve(tree, f"DESMAN/Docs/{name}/") is not None, name


def test_a_turn_naming_two_commands_at_once_is_repaired() -> None:
    with pytest.raises(ValueError, match="name one of them"):
        interlocutor.Command.model_validate(
            {"type": "command", "name": "modules stop|continue", "args": {}}
        )


def test_a_long_documents_line_keeps_the_plans_and_points_to_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra = tuple(
        knowledge.Node(f"DESMAN/Docs/extra-{n}", "an extra document", "text") for n in range(40)
    )
    whole = knowledge.release_tree() + extra
    monkeypatch.setattr(knowledge, "release_tree", lambda: whole)
    interlocutor.tree_contents.cache_clear()
    try:
        line = interlocutor.tree_contents().rsplit("\n", 1)[1]
    finally:
        interlocutor.tree_contents.cache_clear()
    assert "ADR [plan]" in line and "ROADMAP [plan]" in line
    assert "guide-en (also guide-XX, XX: de, es," in line
    assert line.endswith("more: look up DESMAN/Docs/") and "extra-39" not in line


def test_an_enum_class_shows_its_values() -> None:
    line = next(
        line
        for line in commands.for_model(about=True).splitlines()
        if line.startswith("- operator job add ")
    )
    assert '"code"' in line and "any" not in line.split(":", 1)[0] + line.split("}", 1)[0]
