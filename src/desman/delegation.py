"""When a master may hand work to the modules: decided by code, never by a model (MB.3, ADR 0028)."""

from typing import Final

from desman.core.tools import untrusted_file
from desman.core.workspace import Workspace

READING_BYTES: Final = 80_000
OWN_FILES: Final = 5
"""Below both, the brief, the check and reading the results cost more than the work itself.
shortcut: a first guess that sees only the task's files; MB.6 sets the numbers."""


def worth_delegating(workspace: Workspace) -> bool:
    """Whether the task's files are too much reading for the master alone. Saved pages and tool
    results do not count: they are already read."""
    files = [path for path in workspace.files() if not untrusted_file(path)]
    return len(files) > OWN_FILES or sum(map(workspace.size, files)) > READING_BYTES
