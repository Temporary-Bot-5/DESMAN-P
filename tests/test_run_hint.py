"""A broken `-c` command or an empty test run is named as such in the run_command result."""

from pathlib import Path

import pytest

from desman.core.sandbox import Sandbox
from desman.core.tools import RunCommandArgs, run_command_tool
from desman.core.workspace import Workspace


@pytest.mark.parametrize(
    ("command", "hinted"),
    [
        (["python3", "-c", "x = 1; try: pass"], True),
        (["python3", "-m", "unittest", "empty.py"], True),
        (["python3", "-c", "import broken"], False),  # the file is at fault
        (["python3", "-c", "raise SystemExit(1)"], False),
    ],
)
def test_run_hint(tmp_path: Path, command: list[str], hinted: bool) -> None:
    sandbox = Sandbox()
    if reason := sandbox.unavailable():
        pytest.skip(reason)
    workspace = Workspace(tmp_path, "task")
    workspace.root.mkdir(parents=True, exist_ok=True)
    (workspace.root / "empty.py").write_text("")
    (workspace.root / "broken.py").write_text("def (:\n")
    result = run_command_tool(sandbox).run(RunCommandArgs(command=command), workspace)
    assert ("hint" in result) is hinted, result
