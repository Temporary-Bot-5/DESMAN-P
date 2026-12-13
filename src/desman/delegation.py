"""When a master may hand work to the modules: decided by code, never by a model (MB.3, ADR 0028)."""

import contextlib
from collections.abc import Mapping
from typing import Any, Final

from desman.core.tools import untrusted_file
from desman.core.workspace import PathEscapeError, Workspace
from desman.quotes import missing, quotes, string_values

READING_BYTES: Final = 80_000
OWN_FILES: Final = 5
"""Below both, the brief, the check and reading the results cost more than the work itself.
shortcut: a first guess that sees only the task's files; MB.6 sets the numbers."""


def worth_delegating(workspace: Workspace) -> bool:
    """Whether the task's files are too much reading for the master alone. Saved pages and tool
    results do not count: they are already read."""
    files = [path for path in workspace.files() if not untrusted_file(path)]
    return len(files) > OWN_FILES or sum(map(workspace.size, files)) > READING_BYTES


def unmet(check: Mapping[str, Any], content: object, sources: list[str]) -> str | None:
    """Why code rejects a part's result, or None (MB.4). `check` is what the master asked for:
    `keys` the result must fill, and `quotes`: it quotes the files, word for word."""
    keys = check.get("keys") or []
    if empty := [k for k in keys if not (isinstance(content, dict) and content.get(k))]:
        return f"the result lacks {', '.join(empty)}"
    if check.get("quotes"):
        found = [quote for value in string_values(content) for quote in quotes(value)]
        if not found:
            return "the result quotes nothing from the files"
        if absent := missing(dict.fromkeys(found), sources):
            return f"not in the files: {'; '.join(absent[:3])}"
    return None


def file_texts(workspace: Workspace) -> list[str]:
    """The texts of the files a quote may come from."""
    texts = []
    for path in workspace.files():
        with contextlib.suppress(OSError, UnicodeError, PathEscapeError):
            texts.append(workspace.read_text(path))
    return texts
