"""Code tasks with hidden tests (ROADMAP L.7, ADR 0026): the measure of how well DESMAN writes
code, by model.

Each case is a goal asking for one Python file; the task is planned and worked to its end like
any other, with the executor's tools (files in the task's workspace, `run_command` in the
sandbox). When it ends, code — never a model — runs the case's hidden tests against the files the
work left, in a throwaway copy, through the same sandboxed runner as the reviewer's tests
(`runs._run_review_tests`, ADR 0019). No model ever sees the hidden tests: they are not in any
prompt, and the run happens after the task is over.

A case is solved when its task is done and every hidden test passed in a verified run. `desman
bench code` keeps each run's cases in `code_checks`, and `desman stats` shows the share solved
by model (`shares`).

This file holds the measure, so it is protected: the analyst can never propose a change to it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from desman import bench, runs
from desman.config import Config, Tuning
from desman.core import calls, db
from desman.core.coordinator import ReviewTestRun
from desman.core.models import Kind
from desman.core.policy import Access, Permission, Role, default_policy
from desman.core.retry import FailureKind
from desman.core.sandbox import Sandbox
from desman.core.states import TaskStatus
from desman.core.store import Store
from desman.core.workspace import Workspace, workspace_root_for
from desman.llm.base import Request
from desman.llm.fake import FakeLLM
from desman.llm.waiting import PROVIDER_WAIT
from desman.planner import PLAN, SPLIT, master_plan, plan

VERSION = 1
"""Of the case set; runs of different versions are not counted together."""

Mode = Literal["fake", "real"]
Stop = Literal["limit", "provider", "sandbox", "tests", "shell_off"]


@dataclass(frozen=True)
class CodeCase:
    id: str
    file: str
    """The file the goal asks for; the hidden tests import it."""
    goal: str
    tests: str
    """A pytest module run by code after the task ends. Never shown to a model."""
    reference: str
    """A solution the hidden tests accept: the scripted fake writes it, and the test suite
    checks that it passes (and that the hidden tests are not trivially passed)."""


_ROMAN_TESTS = """
import pytest
from roman import from_roman, to_roman


@pytest.mark.parametrize(
    ("number", "text"),
    [(1, "I"), (4, "IV"), (9, "IX"), (14, "XIV"), (40, "XL"), (90, "XC"), (400, "CD"),
     (944, "CMXLIV"), (1994, "MCMXCIV"), (2024, "MMXXIV"), (3999, "MMMCMXCIX")],
)
def test_known(number, text):
    assert to_roman(number) == text
    assert from_roman(text) == number


def test_round_trip():
    for number in range(1, 4000):
        assert from_roman(to_roman(number)) == number


@pytest.mark.parametrize("number", [0, -1, 4000, 2.5, "7", None])
def test_to_roman_refuses(number):
    with pytest.raises(ValueError):
        to_roman(number)


@pytest.mark.parametrize("text", ["", "IIII", "IC", "VX", "MMMM", "iv", "XIIV", "IIX", "A", " X"])
def test_from_roman_refuses(text):
    with pytest.raises(ValueError):
        from_roman(text)
"""

_ROMAN = """
_VALUES = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
           (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def to_roman(number):
    if type(number) is not int or not 1 <= number <= 3999:
        raise ValueError(f"not a number from 1 to 3999: {number!r}")
    parts = []
    for value, letters in _VALUES:
        count, number = divmod(number, value)
        parts.append(letters * count)
    return "".join(parts)


_CANONICAL = {to_roman(n): n for n in range(1, 4000)}


def from_roman(text):
    if not isinstance(text, str) or text not in _CANONICAL:
        raise ValueError(f"not a canonical Roman numeral: {text!r}")
    return _CANONICAL[text]
"""

_INTERVALS_TESTS = """
import pytest
from intervals import merge


def test_empty():
    assert merge([]) == []


def test_example():
    assert merge([(1, 3), (2, 6), (8, 10), (15, 18)]) == [(1, 6), (8, 10), (15, 18)]


def test_unsorted_and_contained():
    assert merge([(8, 10), (1, 10), (2, 3), (20, 21)]) == [(1, 10), (20, 21)]


def test_touching_merge():
    assert merge([(4, 5), (1, 4)]) == [(1, 5)]


def test_separate_stay():
    assert merge([(1, 2), (3, 4)]) == [(1, 2), (3, 4)]


def test_points_and_floats():
    assert merge([(2.5, 2.5), (0.5, 2.5), (3, 3)]) == [(0.5, 2.5), (3, 3)]


def test_negative():
    assert merge([(-5, -1), (-2, 0)]) == [(-5, 0)]


def test_lists_in_tuples_out_input_kept():
    data = [[3, 4], [1, 3]]
    result = merge(data)
    assert result == [(1, 4)]
    assert all(type(item) is tuple for item in result)
    assert data == [[3, 4], [1, 3]]


def test_reversed_pair_refused():
    with pytest.raises(ValueError):
        merge([(1, 2), (5, 1)])
"""

_INTERVALS = """
def merge(intervals):
    pairs = []
    for start, end in intervals:
        if start > end:
            raise ValueError(f"start after end: {(start, end)!r}")
        pairs.append((start, end))
    pairs.sort()
    merged = []
    for start, end in pairs:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
"""

_CALC_TESTS = """
import ast
import inspect

import pytest
import calc
from calc import evaluate


@pytest.mark.parametrize(
    ("expression", "value"),
    [("1+2*3", 7), ("(1+2)*3", 9), ("10/4", 2.5), ("8-3-2", 3), ("16/4/2", 2), ("-3+5", 2),
     ("-(2+3)", -5), ("2*-3", -6), (" 3.5 * 2 ", 7), ("2*(3+(4-1))/3", 4), ("0.1+0.2", 0.3),
     ("((7))", 7), ("1 - -1", 2), ("100", 100), ("2-3*4+5", -5)],
)
def test_values(expression, value):
    result = evaluate(expression)
    assert isinstance(result, float)
    assert result == pytest.approx(value)


def test_division_by_zero():
    with pytest.raises(ZeroDivisionError):
        evaluate("1/(2-2)")


@pytest.mark.parametrize(
    "expression", ["", "   ", "2 +", "(1", "1)", "1 2", "3 $ 4", "()", "*2", "1..2", "2(3)"]
)
def test_malformed(expression):
    with pytest.raises(ValueError):
        evaluate(expression)


def test_no_eval():
    tree = ast.parse(inspect.getsource(calc))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert not names & {"eval", "exec", "compile"}
"""

_CALC = r"""
import re

_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|(.))")


def _tokens(expression):
    tokens = []
    position = 0
    text = expression.rstrip()
    while position < len(text):
        match = _TOKEN.match(text, position)
        number, symbol = match.groups()
        if number is not None:
            tokens.append(float(number))
        elif symbol in "+-*/()":
            tokens.append(symbol)
        else:
            raise ValueError(f"unexpected {symbol!r}")
        position = match.end()
    return tokens


def evaluate(expression):
    tokens = _tokens(expression)
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take():
        nonlocal position
        token = peek()
        position += 1
        return token

    def expression_():
        value = term()
        while peek() in ("+", "-"):
            value = value + term() if take() == "+" else value - term()
        return value

    def term():
        value = factor()
        while peek() in ("*", "/"):
            value = value * factor() if take() == "*" else value / factor()
        return value

    def factor():
        token = take()
        if token == "-":
            return -factor()
        if token == "(":
            value = expression_()
            if take() != ")":
                raise ValueError("missing )")
            return value
        if isinstance(token, float):
            if isinstance(peek(), float) or peek() == "(":
                raise ValueError("missing operator")
            return token
        raise ValueError(f"unexpected {token!r}")

    value = expression_()
    if position != len(tokens):
        raise ValueError("unexpected text at the end")
    return float(value)
"""

_LRU_TESTS = """
import pytest
from lru import LRUCache


def test_get_and_default():
    cache = LRUCache(2)
    cache.put("a", 1)
    assert cache.get("a") == 1
    assert cache.get("b") is None
    assert cache.get("b", 7) == 7


def test_evicts_least_recently_used():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.get("a")
    cache.put("c", 3)
    assert "b" not in cache
    assert cache.get("a") == 1 and cache.get("c") == 3
    assert len(cache) == 2


def test_put_counts_as_use_and_replaces():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.put("a", 10)
    cache.put("c", 3)
    assert "b" not in cache
    assert cache.get("a") == 10
    assert len(cache) == 2


def test_contains_is_not_a_use():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert "a" in cache
    cache.put("c", 3)
    assert "a" not in cache and "b" in cache


def test_capacity_one():
    cache = LRUCache(1)
    cache.put(1, "x")
    cache.put(2, "y")
    assert 1 not in cache and cache.get(2) == "y" and len(cache) == 1


def test_none_values_kept():
    cache = LRUCache(2)
    cache.put("a", None)
    assert "a" in cache and cache.get("a", 5) is None


def test_many():
    cache = LRUCache(100)
    for number in range(1000):
        cache.put(number, number * 2)
    assert len(cache) == 100
    assert cache.get(899) is None and cache.get(900) == 1800


@pytest.mark.parametrize("capacity", [0, -3])
def test_bad_capacity(capacity):
    with pytest.raises(ValueError):
        LRUCache(capacity)
"""

_LRU = """
from collections import OrderedDict


class LRUCache:
    def __init__(self, capacity):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self.capacity = capacity
        self._items = OrderedDict()

    def get(self, key, default=None):
        if key not in self._items:
            return default
        self._items.move_to_end(key)
        return self._items[key]

    def put(self, key, value):
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self.capacity:
            self._items.popitem(last=False)

    def __len__(self):
        return len(self._items)

    def __contains__(self, key):
        return key in self._items
"""

_WORDS_TESTS = """
from wordfreq import top_words


def test_counts_case_insensitive():
    assert top_words("The cat and the hat. THE end", 2) == [("the", 3), ("and", 1)]


def test_ties_alphabetical():
    assert top_words("b a c b a c d", 3) == [("a", 2), ("b", 2), ("c", 2)]


def test_apostrophes_inside_words():
    text = "Don't stop; don't! 'quoted' rock'n'roll"
    assert top_words(text, 10) == [("don't", 2), ("quoted", 1), ("rock'n'roll", 1), ("stop", 1)]


def test_any_alphabet():
    assert top_words("Été, été... ÉTÉ! Москва москва", 5) == [("été", 3), ("москва", 2)]


def test_digits_and_underscores_split():
    assert top_words("abc 123 abc_def x2y", 5) == [("abc", 2), ("def", 1), ("x", 1), ("y", 1)]


def test_n_bounds():
    assert top_words("one two", 0) == []
    assert top_words("one two", -1) == []
    assert top_words("one two", 9) == [("one", 1), ("two", 1)]
    assert top_words("", 3) == []
    assert top_words("... ''' !!!", 3) == []


def test_tuples():
    [item] = top_words("word", 1)
    assert type(item) is tuple
"""

_WORDS = """
import re
from collections import Counter

_WORD = re.compile(r"[^\\W\\d_]+(?:'[^\\W\\d_]+)*")


def top_words(text, n):
    if n <= 0:
        return []
    counts = Counter(word.lower() for word in _WORD.findall(text))
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [(word, count) for word, count in ranked[:n]]
"""

_CSV_TESTS = '''
import pytest
from csvstats import column_stats

DATA = (
    'name,price,note\\n'
    'apple, 1.5 ,"fresh, red"\\n'
    'pear,2,\\n'
    '"plum, dark",,"said ""ok"""\\n'
    'kiwi,abc,x\\n'
    'fig,-0.5,y\\n'
)


def test_numbers_only():
    assert column_stats(DATA, "price") == {"count": 3, "min": -0.5, "max": 2, "mean": 1.0}


def test_no_numbers():
    assert column_stats(DATA, "note") == {"count": 0, "min": None, "max": None, "mean": None}


def test_quoted_header_and_cells():
    text = 'a,"b, c"\\n1,"2"\\n3,"4"\\n'
    assert column_stats(text, "b, c") == {"count": 2, "min": 2, "max": 4, "mean": 3.0}


def test_unknown_column():
    with pytest.raises(KeyError):
        column_stats(DATA, "weight")


def test_header_only():
    assert column_stats("x,y\\n", "y")["count"] == 0


def test_short_rows_skipped():
    assert column_stats("x,y\\n1\\n2,5\\n", "y") == {"count": 1, "min": 5, "max": 5, "mean": 5.0}
'''

_CSV = """
import csv
import io


def _number(cell):
    try:
        return float(cell.strip())
    except ValueError:
        return None


def column_stats(csv_text, column):
    rows = csv.reader(io.StringIO(csv_text))
    header = next(rows, [])
    if column not in header:
        raise KeyError(column)
    index = header.index(column)
    values = []
    for row in rows:
        if index < len(row):
            value = _number(row[index])
            if value is not None and value == value and abs(value) != float("inf"):
                values.append(value)
    if not values:
        return {"count": 0, "min": None, "max": None, "mean": None}
    return {
        "count": len(values),
        "min": min(values),
        "max": max(values),
        "mean": sum(values) / len(values),
    }
"""


CASES: tuple[CodeCase, ...] = (
    CodeCase(
        "roman",
        "roman.py",
        "Create the Python file roman.py, using only the standard library, with two functions. to_roman(number) turns an int from 1 "
        "to 3999 into an upper-case Roman numeral (4 is IV, 9 is IX, 1994 is MCMXCIV). "
        "from_roman(text) turns such a numeral back into the int, accepting only the canonical "
        "upper-case form that to_roman produces. Both raise ValueError for anything else: numbers "
        "outside 1-3999, values that are not an int, and strings such as '', 'IIII', 'IC' or 'iv'.",
        _ROMAN_TESTS,
        _ROMAN,
    ),
    CodeCase(
        "intervals",
        "intervals.py",
        "Create the Python file intervals.py, using only the standard library, with a function merge(intervals). It takes a list of "
        "(start, end) pairs of numbers, in any order, and returns a new list of (start, end) "
        "tuples sorted by start in which overlapping intervals, and intervals that touch (one "
        "ends where the next starts), are merged into one. The input list is not changed; an "
        "empty list gives an empty list; a pair whose start is greater than its end raises "
        "ValueError.",
        _INTERVALS_TESTS,
        _INTERVALS,
    ),
    CodeCase(
        "calc",
        "calc.py",
        "Create the Python file calc.py, using only the standard library, with a function evaluate(expression) that computes an "
        "arithmetic expression given as a string: non-negative integer and decimal numbers "
        "(like 12 or 3.5), the operators + - * /, unary minus, and parentheses, with the usual "
        "precedence (* and / before + and -, left to right within a level); spaces are allowed "
        "before, between and after tokens. It returns the value as a float. Division by zero "
        "raises ZeroDivisionError; an empty, blank or malformed expression (such as '2 +', '(1', '1 2', "
        "'3 $ 4' or '()') raises ValueError. Do not use eval, exec or compile.",
        _CALC_TESTS,
        _CALC,
    ),
    CodeCase(
        "lru",
        "lru.py",
        "Create the Python file lru.py, using only the standard library, with a class LRUCache(capacity) that keeps at most "
        "capacity items. get(key, default=None) returns the stored value or default, and counts "
        "as a use of the key; put(key, value) adds or replaces a value and counts as a use; when "
        "adding a new key would exceed the capacity, the least recently used key is removed. "
        "len(cache) is the number of items kept, and `key in cache` tells whether a key is kept "
        "without counting as a use. A capacity below 1 raises ValueError.",
        _LRU_TESTS,
        _LRU,
    ),
    CodeCase(
        "wordfreq",
        "wordfreq.py",
        "Create the Python file wordfreq.py, using only the standard library, with a function top_words(text, n). A word is a run "
        "of letters of any alphabet, and may contain single apostrophes between letters (don't, "
        "rock'n'roll); digits, underscores and other characters separate words. Words are "
        "compared ignoring case and returned in lower case. It returns a list of (word, count) "
        "tuples for the n most frequent words, most frequent first, ties in alphabetical order; "
        "n of 0 or less gives an empty list, and fewer distinct words than n gives all of them.",
        _WORDS_TESTS,
        _WORDS,
    ),
    CodeCase(
        "csvstats",
        "csvstats.py",
        "Create the Python file csvstats.py, using only the standard library, with a function column_stats(csv_text, column). "
        "csv_text is CSV text with a header row, quoted the way Python's csv module reads it; "
        "column is a header name. It returns a dict with the keys count, min, max and mean over "
        "the cells of that column that hold a number (an integer or decimal, possibly negative, "
        "surrounding spaces ignored); empty cells, cells that are not numbers and rows too short to have the "
        "column are skipped. With no number in the column, count is 0 and min, max and mean "
        "are None. An unknown column raises KeyError.",
        _CSV_TESTS,
        _CSV,
    ),
)


class CaseResult(BaseModel):
    id: str
    status: str
    """The task's `TaskStatus` when the run stopped (active: a provider's limit paused it)."""
    tested: bool
    """The hidden tests ran (a verified report was read)."""
    solved: bool
    """The task is done and every hidden test passed."""
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    """Failed tests plus errors (a module that does not import fails them all)."""
    provider: str | None = None
    model: str | None = None
    """The executor's model on the task's last successful call: whom the case measures."""
    reason: str | None = Field(default=None, max_length=500)
    """Why the hidden tests did not run, or which of them failed (stored as it is, English)."""
    judged: bool = True
    """False: the case says nothing about the model, so it is not kept: its task was left
    unfinished by a provider's limit, or the hidden tests could not run for a reason outside the
    code (no sandbox, low disk space, a stopped run)."""
    infrastructure: bool = False
    """The hidden tests could not run for a reason outside the code (no sandbox, low disk
    space, a stopped run): the next cases would meet it too."""


class Result(BaseModel):
    version: int
    mode: Mode
    cases: list[CaseResult]
    stopped: Stop | None = None
    """Why the cases after the last one were not run: a provider's limit or the sandbox paused
    a task for longer than a short wait, a provider failed a task (a limit, an outage or a
    refusal that used up its retries), or the person turned `shell_execution` off."""

    @property
    def solved(self) -> int:
        return sum(case.solved for case in self.cases)


def access(read_switches: Callable[[], frozenset[Permission]] | None = None) -> Access:
    """The executor's tools for the cases: the task's workspace and `run_command` in the sandbox,
    never the network or the person's files. The caller has checked that the person's
    `shell_execution` is on and the sandbox can run; `read_switches` (the person's switches,
    read live) turns `run_command` off as soon as they turn it off. The tool policy is read
    live too, like any run's."""
    live = read_switches
    return Access(
        default_policy(),
        Role.EXECUTOR,
        {Permission.SHELL},
        read_policy=default_policy,
        read_switches=None if live is None else (lambda: live() & {Permission.SHELL}),
    )


def exposed(sandbox: Sandbox) -> str | None:
    """Where the sandbox could read this file (and so the hidden tests and references), or
    None. bwrap binds the system's folders read-only: DESMAN installed in one of them (a
    system-wide pip) would show the cases to the code being measured. Docker, WSL and WASI see
    only the workspace."""
    if sandbox.backend != "bwrap":
        return None
    here = Path(__file__).resolve()
    # The interpreter's own tree is bound too (`/opt/desman/runtime`) when it is not in /usr:
    # DESMAN installed straight into it (no virtual environment) is readable there.
    for folder in ("/usr", *_SYSTEM_FOLDERS, str(Path(sys.base_prefix).resolve())):
        if here.is_relative_to(folder):
            return folder
    return None


_SYSTEM_FOLDERS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc")


def run(
    store: Store,
    mode: Mode,
    sandbox: Sandbox,
    *,
    config: Config | None = None,
    provider: str | None = None,
    model: str | None = None,
    calls_conn: sqlite3.Connection | None = None,
    load: Callable[[], Config] | None = None,
    keep: Callable[[CaseResult], None] | None = None,
    on_pause: Callable[[float], None] | None = None,
    on_sandbox_pause: Callable[[float, str], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    cases: tuple[CodeCase, ...] = CASES,
    master: bool = False,
) -> Result:
    """Plan and work each case on `store` (a database of its own), then run its hidden tests.
    Real mode uses the person's models (`config`) and records the calls in `calls_conn`.
    `load` reads the person's config live (their switches); `keep` gets each case as soon as
    it is judged, so a run that breaks off keeps what it did. A short pause (a provider's
    per-minute limit, up to `PROVIDER_WAIT`) is waited for, announced by `on_pause` and
    `on_sandbox_pause` (`sleep`: how to wait, the coordinator's own by default); a longer
    one ends the run, as does a provider failing a task or the person turning
    `shell_execution` off. `master`: each case is one master task (ADR 0015) instead of a
    planned one, to measure the master alone or with the modules (MB.6)."""
    config = config if config is not None else Config()
    # A fixed measure: the workflow's limits are the defaults, whatever the person tuned; only
    # which models and keys each role asks first are theirs (as in the master check).
    tuning = Tuning(models=config.tuning.models, keys=config.tuning.keys)
    config = config.model_copy(update={"tuning": tuning})
    if mode == "fake":
        models = runs.Models(bench.Recorded(fake(), store.conn), None)
    else:
        shared = calls_conn is not None and calls_conn is not store.conn
        # The calls count against the person's limits in their database; which task each was
        # for stays in the run's own (`calls.recorder`), where `_check` reads it.
        models = runs.models(
            config,
            calls_conn if calls_conn is not None else store.conn,
            provider=provider,
            model=model,
            cache=False,
            task_conn=store.conn if shared else None,
        )
    read = None if load is None else runs._live_switches(config, load)
    # Whether commands were off at any read during the current case: its work may have been
    # refused for that, whatever the switch says once the case is over.
    off = [False]

    def live() -> frozenset[Permission]:
        assert read is not None
        switches = read()
        if Permission.SHELL not in switches:
            off[0] = True
        return switches

    coordinator = runs.coordinator(
        store, models, access(None if read is None else live), config, sandbox=sandbox
    )
    if sleep is not None:
        coordinator.sleep = sleep
    # Whom a case measures when no executor call of its task succeeded: the named model, or
    # the one the executor asks first.
    choices = getattr(models.executor(Kind.CODE)[0], "choices", None)
    first = choices[0] if choices else None
    lineup = tuple((c.provider.id, c.model) for c in choices or ())
    pinned = provider is not None and model is not None
    if provider is not None and model is not None:
        named: tuple[str, str] | None = (provider, model)
    else:
        named = None if first is None else (first.provider.id, first.model)
    results: list[CaseResult] = []
    for case in cases:
        if master:
            spec, details = runs.tuned_spec(master_plan(case.goal), tuning), {}
        else:
            with calls.for_(calls.Purpose(calls.Role.PLANNER)):
                planned = plan(
                    models.for_(calls.Role.PLANNER),
                    case.goal,
                    limit=runs.tuned(tuning, "max_subtasks"),
                )
            spec, details = runs.tuned_spec(planned.spec, tuning), planned.details()
        task_id = store.create_task(spec, details=details | {"code_bench": case.id})
        off[0] = False
        ran = coordinator.run(
            task_id,
            short_pause_seconds=PROVIDER_WAIT,
            on_pause=on_pause,
            on_sandbox_pause=on_sandbox_pause,
        )

        def allowed() -> bool:
            return read is None or (Permission.SHELL in live() and not off[0])

        result = _check(
            store,
            sandbox,
            case,
            task_id,
            ran.status,
            named,
            pinned=pinned,
            lineup=lineup,
            allowed=allowed,
        )
        results.append(result)
        if keep is not None and result.judged:
            keep(result)
        stop: Stop | None = None
        if not allowed():
            stop = "shell_off"
        elif ran.status is TaskStatus.ACTIVE:
            stop = "sandbox" if ran.sandbox_pause_reason is not None else "limit"
        elif _provider_failed(store, task_id):
            stop = "provider"
        elif not result.judged and result.infrastructure:
            stop = "tests"
        if stop is not None:
            return Result(version=VERSION, mode=mode, cases=results, stopped=stop)
    return Result(version=VERSION, mode=mode, cases=results)


def _check(
    store: Store,
    sandbox: Sandbox,
    case: CodeCase,
    task_id: str,
    status: TaskStatus,
    named: tuple[str, str] | None,
    *,
    pinned: bool = False,
    lineup: tuple[tuple[str, str], ...] = (),
    allowed: Callable[[], bool] = lambda: True,
) -> CaseResult:
    """`named`: the model the person named (it did all the work), or the code executor's first
    choice (shown only when no executor call got an answer). `allowed`: whether the person's
    commands are on, and stayed on during the case: read right before the work's code runs."""
    found = store.conn.execute(
        "SELECT provider, model FROM model_calls WHERE task_id = ? AND role = ? "
        "AND error_kind IS NULL ORDER BY seq DESC LIMIT 1",
        (task_id, calls.Role.EXECUTOR.value),
    ).fetchone()
    # The provider's answer may name the model otherwise (a dated alias): a named model is
    # kept under the person's label.
    who = named if pinned or found is None else _requested(found[0], found[1], lineup)
    base = CaseResult(
        id=case.id,
        status=status.value,
        tested=False,
        solved=False,
        provider=None if who is None else who[0],
        model=None if who is None else who[1],
        # Unfinished (paused), no executor call got an answer, or a provider failed the task:
        # the case says nothing about how the model writes code.
        judged=status is not TaskStatus.ACTIVE
        and found is not None
        and not _provider_failed(store, task_id),
    )
    if status is TaskStatus.ACTIVE:
        return base.model_copy(update={"reason": "unfinished: the task was paused"})
    if not allowed():
        # The person turned commands off: maybe why the work failed, and its code is not run,
        # even to judge it.
        return base.model_copy(update={"reason": "shell_execution was turned off", "judged": False})
    workspace = Workspace(workspace_root_for(store.conn), task_id)
    if not workspace.exists(case.file):
        return base.model_copy(update={"reason": f"{case.file} not written"})
    [*_, last] = store.list_subtasks(task_id)
    try:
        run: ReviewTestRun = runs._run_review_tests(sandbox, last, workspace, case.tests, 1)
    except OSError as e:
        # The copy or the report could not be read or written here: not the code's doing.
        return base.model_copy(
            update={
                "reason": f"the hidden tests could not run: {e}"[:500],
                "judged": False,
                "infrastructure": True,
            }
        )
    if run.sandbox_unavailable or run.disk_low or run.stopped or run.workspace_full or not run.ran:
        why = run.workspace_full or run.reason_not_run or run.stopped or "the tests did not run"
        # The code's own doing counts against it: a package outside the standard library, files
        # over the sandbox's quota (copied, or written while the tests ran: the sandbox stops a
        # run whose workspace grows too much). Not the code's: no sandbox, a disk low on space
        # (other programs write to it too), a run stopped from outside.
        own = bool(run.missing_packages or run.copy_over_quota) or (
            run.ran
            and not run.disk_low
            and not run.sandbox_unavailable
            and bool(run.workspace_full or run.stopped)
        )
        return base.model_copy(
            update={
                "reason": why[:500],
                "judged": base.judged and own,
                "infrastructure": not own,
                "tested": run.ran and own,
                "failed": 1 if run.ran and own else 0,
            }
        )
    failed = run.failed + run.errors
    verified = not run.report_missing and not run.report_unverified
    # None of the hidden tests skips by itself: a skip is the code under test's doing.
    passed = verified and run.exit_code == 0 and failed == 0 and run.skipped == 0 and run.passed > 0
    if passed:
        reason = None if status is TaskStatus.DONE else f"the task ended {status.value}"
    elif run.timed_out:
        reason = "the code hung: the hidden tests timed out"
    elif run.hang:
        reason = "the code crashed the test run: " + run.hang
    elif not verified:
        reason = "no verified test report: the code under test crashed or interfered"
    elif run.skipped:
        reason = f"{run.skipped} hidden tests were skipped by the code under test"
    else:
        reason = (
            run.executor_setup_error
            or run.script_import_error
            or ("failing: " + ", ".join(run.failing) if run.failing else "the hidden tests failed")
        )
    return base.model_copy(
        update={
            "tested": True,
            "solved": passed and status is TaskStatus.DONE,
            "passed": run.passed,
            "failed": max(failed + run.skipped, 0 if passed else 1),
            "reason": None if reason is None else reason[:500],
        }
    )


def _requested(
    provider: str, answered: str, lineup: tuple[tuple[str, str], ...]
) -> tuple[str, str]:
    """The model as the lineup names it: a provider may answer with another name for it (a
    dated alias), which would split one model's share in two. When the provider has one model
    in the code executor's lineup, that is the one asked."""
    if (provider, answered) in lineup:
        return provider, answered
    asked = [model for source, model in lineup if source == provider]
    return (provider, asked[0]) if len(asked) == 1 else (provider, answered)


def _provider_failed(store: Store, task_id: str) -> bool:
    """A provider, not the work, ended the task: a subtask last stopped (waiting for the person,
    or failed) for a limit or an outage, or for an interruption or a refusal while the task's
    latest model call had failed. The same kinds also come from the work itself (a package the
    tests cannot have, tests that cannot run): then the latest call got its answer."""
    kinds = {
        row[0]
        for row in store.conn.execute(
            """SELECT json_extract(a.details_json, '$.failure') FROM audit_log a
               WHERE a.task_id = ? AND a.subtask_id IS NOT NULL
                 AND a.to_status IN ('needs_human', 'failed')
                 AND a.seq = (SELECT MAX(seq) FROM audit_log b
                              WHERE b.subtask_id = a.subtask_id AND b.to_status IS NOT NULL)""",
            (task_id,),
        )
    }
    if kinds & {FailureKind.LIMIT.value, FailureKind.OUTAGE.value}:
        return True
    if not kinds & {FailureKind.TRANSIENT.value, FailureKind.PERMANENT.value}:
        return False
    last = store.conn.execute(
        "SELECT error_kind FROM model_calls WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return last is not None and last[0] is not None


# ── The scripted fake ────────────────────────────────────────────────────────

_PLAN_FORMAT = ('"subtasks"', '"description"', '"acceptance_criteria"', '"depends_on"')
_FILE = re.compile(r"Create the Python file (\w+\.py)")
_TRIVIAL_TESTS = "def test_written():\n    assert True\n"


def fake() -> FakeLLM:
    """A model that solves every case the same way: a one-step code plan, the reference
    written with `write_file`, a summary, and an accept carrying a trivial test module. It shows
    that the way from plan to hidden tests works, not how good a model is."""

    def planned(request: Request) -> str:
        system = next((m.content for m in request.messages if m.role == "system"), "")
        if not all(word in system for word in _PLAN_FORMAT):
            return "I would rather not."
        goal = request.prompt.removeprefix(f"{PLAN}:\n")
        step = {
            "description": goal,
            "acceptance_criteria": "The file exists and does what the goal says.",
            "kind": "code",
            "depends_on": [],
        }
        return json.dumps({"subtasks": [step]})

    def executed(request: Request) -> str:
        if any(message.role == "assistant" for message in request.messages):
            return json.dumps({"summary": "written"})
        found = _FILE.search(request.prompt)
        case = next((c for c in CASES if found and c.file == found.group(1)), None)
        if case is None:
            return json.dumps({"summary": "nothing to write"})
        call = {"tool": "write_file", "args": {"path": case.file, "content": case.reference}}
        return json.dumps({"tool_calls": [call]})

    return (
        FakeLLM(name="fake")
        .on(PLAN, planned, repeat_last=True)
        .on(SPLIT, "I would rather not.", repeat_last=True)
        .on("Review", json.dumps({"verdict": "accept", "tests": _TRIVIAL_TESTS}), repeat_last=True)
        .on("Execute", executed, repeat_last=True)
    )


# ── Keeping runs ─────────────────────────────────────────────────────────────


class Keeper:
    """Keeps a run's judged cases in the person's database (`code_checks`, append-only), each
    as soon as it is judged; `desman stats` reads them (`shares`)."""

    def __init__(self, conn: sqlite3.Connection, version: int, mode: Mode) -> None:
        self.conn = conn
        self.version = version
        self.mode = mode
        self.run: int | None = None
        """The run's number, given with its first case."""

    def __call__(self, case: CaseResult) -> None:
        with db.transaction(self.conn):
            run = self.run
            if run is None:
                row = self.conn.execute("SELECT COALESCE(MAX(run), 0) + 1 FROM code_checks")
                run = int(row.fetchone()[0])
            self.conn.execute(
                "INSERT INTO code_checks (run, version, mode, case_id, status, tested, solved, "
                "passed, failed, provider, model, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run,
                    self.version,
                    self.mode,
                    case.id,
                    case.status,
                    int(case.tested),
                    int(case.solved),
                    case.passed,
                    case.failed,
                    case.provider,
                    case.model,
                    case.reason,
                ),
            )
        # Only once the row is in: a failed first insert takes no number.
        self.run = run


def record(conn: sqlite3.Connection, result: Result) -> int | None:
    """Keep a finished run's judged cases; returns the run's number (None: nothing judged)."""
    keeper = Keeper(conn, result.version, result.mode)
    for case in result.cases:
        if case.judged:
            keeper(case)
    return keeper.run


# ── The share solved, by model ───────────────────────────────────────────────


@dataclass(frozen=True)
class CodeShare:
    """How a model did on the cases, over the runs kept in `code_checks`."""

    provider: str
    model: str
    cases: int
    """Cases kept for it (judged), over all runs."""
    solved: int
    """Done, and every hidden test passed."""
    runs: int
    last: str
    """When it was last checked."""


def shares(conn: sqlite3.Connection) -> list[CodeShare]:
    """The share of cases each model solved, over the real runs of the newest case set (runs of
    an older set are other tasks, so they are not counted together); best first. What `desman
    stats` shows: part of the measure, so here, in a protected file."""
    rows = conn.execute(
        """SELECT provider, model, COUNT(*), SUM(solved), COUNT(DISTINCT run), MAX(checked_at)
           FROM code_checks
           WHERE mode = 'real' AND provider IS NOT NULL AND model IS NOT NULL
             AND status != 'active'
             AND version = (SELECT MAX(version) FROM code_checks WHERE mode = 'real')
           GROUP BY provider, model"""
    ).fetchall()
    found = [CodeShare(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]
    return sorted(found, key=lambda s: (-s.solved / s.cases, -s.cases, s.provider, s.model))
