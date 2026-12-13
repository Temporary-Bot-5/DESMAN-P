"""Delegation by code, never by a model (ADR 0028): whether a master may hand work to the
modules (MB.3), and whether a part's result is accepted (MB.4)."""

import contextlib
from collections.abc import Mapping
from typing import Any, Final

from desman.core.store import Store
from desman.core.tools import FILE_WRITE_TOOLS, ToolResult, untrusted_file
from desman.core.webguard import saved_pages
from desman.core.workspace import PathEscapeError, Workspace
from desman.quotes import missing, quotes, string_values

READING_BYTES: Final = 80_000
OWN_FILES: Final = 5
"""Below both, the brief, the check and reading the results cost more than the work itself.
shortcut: a first guess that sees only the task's files; MB.6 sets the numbers."""

WEB_TOOLS: Final = frozenset({"web_search", "web_fetch"})


def worth_delegating(workspace: Workspace) -> bool:
    """Whether the task's files are too much reading for the master alone. Saved pages and tool
    results do not count: they are already read. A master with `WEB_TOOLS` may delegate anyway."""
    files = [path for path in workspace.files() if not untrusted_file(path)]
    return len(files) > OWN_FILES or sum(map(workspace.size, files)) > READING_BYTES


def unmet(check: Mapping[str, Any], content: object, sources: list[str]) -> str | None:
    """Why code rejects a part's result, or None (MB.4). `check` is what the master asked for:
    `keys` the result must fill, and `quotes`: it quotes the sources, word for word."""
    result = content if isinstance(content, dict) else {}
    if empty := [k for k in check.get("keys") or [] if result.get(k) in (None, "", [], {})]:
        return f"the result lacks {', '.join(empty)}"
    if check.get("quotes"):
        found = [quote for value in string_values(content) for quote in quotes(value)]
        if not found:
            return 'the result quotes nothing: put exact words from the files in "quotation marks"'
        if absent := missing(dict.fromkeys(found), sources, titles=False):
            return f"not in the files: {'; '.join(absent[:3])}"
    return None


def quotable(store: Store, task_id: str, workspace: Workspace) -> list[str]:
    """The texts a part's quote may come from: the task's files no model wrote, and the pages
    web_fetch saved, unchanged.
    shortcut: a file a command wrote still counts; hash the given files when that matters."""
    written = {
        output.get("path") for tool in FILE_WRITE_TOOLS for output in _outputs(store, task_id, tool)
    }
    texts = saved_pages(workspace, _outputs(store, task_id, "web_fetch"))
    for path in workspace.files():
        if path not in written and not untrusted_file(path):
            with contextlib.suppress(OSError, UnicodeError, PathEscapeError):
                texts.append(workspace.read_text(path))
    return texts


def _outputs(store: Store, task_id: str, tool: str) -> list[dict[str, Any]]:
    results = map(ToolResult.model_validate_json, store.completed_effects(task_id, tool))
    return [r.output for r in results if r.ok and isinstance(r.output, dict)]
