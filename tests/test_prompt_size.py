"""The interlocutor's turn prompt is sent with every chat message: it must leave room for the
conversation within the smallest request limit of a chat model (Groq qwen: 6000 tokens, as the
router estimates them). It was over that limit once, and the chat silently skipped qwen."""

from __future__ import annotations

import pytest

from desman import interlocutor
from desman.core.sessions import History
from desman.llm import catalog, router
from desman.llm.fake import FakeLLM

ROOM_FOR_THE_CONVERSATION = 500
"""Tokens of the smallest request limit left for the first messages (a longer conversation
moves to a model with a larger limit)."""


def test_the_turn_prompt_leaves_room_for_the_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interlocutor, "has_operator_key", lambda: False)
    talker = interlocutor.Interlocutor(FakeLLM(), "en", profile=[], nodes=())
    request = talker.build_request(History(summary=None, messages=[]))
    smallest = min(
        m.request_tokens
        for models in catalog.CATALOG.values()
        for m in models
        if m.request_tokens is not None
    )
    assert router.estimated_tokens(request) + ROOM_FOR_THE_CONVERSATION <= smallest
