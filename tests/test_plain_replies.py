"""Replies the executor no longer has to send again (SC.4e)."""

import pytest

from desman.agents import _plain_result, _ToolExchange, _ToolHistory
from desman.core.tools import ToolCall
from desman.llm.structured import _closed, json_object

BROKEN = '{"tool_calls": [{"tool": "write_file", "args": {"path": "a", "content": "x[0] = {}"}]}'


def test_a_missing_brace_is_put_in() -> None:
    assert json_object(BROKEN) is None
    assert json_object(_closed(BROKEN)) == {
        "tool_calls": [{"tool": "write_file", "args": {"path": "a", "content": "x[0] = {}"}}]
    }
    assert json_object(_closed('{"a": [1, 2')) == {"a": [1, 2]}


@pytest.mark.parametrize("text", ['{"a": "cut of', "see {a", '{"a": 1]', '{"a": 1,'])
def test_other_damage_stays_damage(text: str) -> None:
    assert json_object(_closed(text)) is None


def _history(*done: tuple[str, int | None]) -> bool:
    history = _ToolHistory.__new__(_ToolHistory)
    history.rounds = [
        [
            _ToolExchange(
                ToolCall(tool=tool, args={}),
                "",
                {"ok": True, "output": {} if code is None else {"exit_code": code}},
                "",
            )
        ]
        for tool, code in done
    ]
    return history.verified()


def test_a_report_may_quote_code_only_after_the_work_passed_a_run() -> None:
    report = "Done:\n```python\nx = [1]\n```"
    assert _plain_result(report) is None
    assert _plain_result(report, verified=True) is not None
    assert _plain_result('{"tool_calls": [', verified=True) is None
    assert _plain_result('Now: {"tool": "edit_file"}', verified=True) is None
    assert _history(("write_file", None), ("run_command", 0), ("read_file", None))
    assert not _history(("write_file", None), ("run_command", 0), ("check_desman", 1))
    assert not _history(("write_file", None), ("run_command", 1))
    assert not _history(("run_command", 0), ("edit_file", None))
    assert not _history(("run_command", 0))
