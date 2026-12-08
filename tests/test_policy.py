"""Tool policy (ROADMAP 3.2): the role's tools, bounded by the human's permissions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from pydantic import BaseModel

from desman import runs as runs_module
from desman.cli import EXIT_DONE, cli
from desman.config import Config, ConfigManager, Permissions, default_config_path
from desman.core import db
from desman.core.policy import (
    POLICY_PATH,
    Access,
    Permission,
    Policy,
    PolicyError,
    Role,
    RolePolicy,
    default_policy,
    load_policy,
    switched_on,
)
from desman.core.tools import READ_FILE, Registry, Tool, Toolbox, ToolCall, builtin_registry
from desman.core.workspace import Workspace
from helpers import make_config


class _NoArgs(BaseModel):
    pass


def tool(name: str, permission: Permission, ran: list[str] | None = None) -> Tool[_NoArgs]:
    def run(args: _NoArgs, workspace: Workspace) -> dict[str, Any]:
        if ran is not None:
            ran.append(name)
        return {}

    return Tool(name, f"{name} tool", _NoArgs, permission, run)


SEARCH = tool("search", Permission.NETWORK)
SHELL = tool("shell", Permission.SHELL)
READ = READ_FILE


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


# ── The shipped policy ───────────────────────────────────────────────────────


def test_the_shipped_policy_gives_tools_to_the_executor_only() -> None:
    policy = default_policy()
    executor = {
        "read_file",
        "write_file",
        "edit_file",
        "list_files",
        "search_code",
        "outline",
        "run_command",
        "web_search",
        "web_fetch",
        "suggest_model",
        "make_folder",
        "place_file",
        "read_node",
        "check_desman",
        "propose_tool",
    }
    assert policy.tools_for(Role.EXECUTOR) == executor
    assert policy.tools_for(Role.PLANNER) == policy.tools_for(Role.REVIEWER) == frozenset()
    assert POLICY_PATH.name == "policy.toml" and POLICY_PATH.parent.name == "desman"


def test_a_policy_edit_holds_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write(tmp_path / "policy.toml", '[roles.executor]\ntools = ["read_file"]\n')
    monkeypatch.setattr("desman.core.policy.POLICY_PATH", path)
    assert default_policy().tools_for(Role.EXECUTOR) == {"read_file"}
    write(path, "[roles.executor]\ntools = []\n")  # the human takes the tool away
    assert default_policy().tools_for(Role.EXECUTOR) == frozenset()


# ── Loading ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[roles.executor\n", "cannot read it"),
        ('[roles.janitor]\ntools = ["read_file"]\n', "janitor"),
        ('[roles.executor]\ntools = ["read_file"]\nadmin = true\n', "admin"),
        ('[roles.executor]\ntools = "read_file"\n', "tools"),
        ('[roles.executor]\ntools = ["raed_file"]\n', "unknown tools for executor: raed_file"),
        ('everyone = "all tools"\n', "everyone"),
    ],
)
def test_a_broken_policy_is_an_error(tmp_path: Path, text: str, problem: str) -> None:
    path = write(tmp_path / "policy.toml", text)
    with pytest.raises(PolicyError, match=problem):
        load_policy(path, known_tools=builtin_registry().names)


def test_a_missing_policy_is_an_error_not_an_empty_one(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="cannot read it"):
        load_policy(tmp_path / "nope.toml")


def test_roles_left_out_get_no_tools(tmp_path: Path) -> None:
    policy = load_policy(write(tmp_path / "p.toml", '[roles.executor]\ntools = ["read_file"]\n'))
    assert policy.tools_for(Role.REVIEWER) == frozenset()


# ── Both layers must allow a tool ────────────────────────────────────────────


def test_a_tool_needs_the_policy_and_the_human_switch() -> None:
    policy = Policy(roles={Role.EXECUTOR: RolePolicy(tools=["read_file", "search"])})
    every_switch = list(Permission)

    off = Access(policy, Role.EXECUTOR)
    assert off.refusal(READ) is None  # the workspace needs no switch
    reason = off.refusal(SEARCH)
    assert reason is not None and "'network_access'" in reason and "not turned on" in reason

    on = Access(policy, Role.EXECUTOR, [Permission.NETWORK])
    assert on.refusal(SEARCH) is None
    # Every switch on does not give a tool the policy does not list.
    unlisted = Access(policy, Role.EXECUTOR, every_switch).refusal(SHELL)
    assert unlisted is not None and "does not give 'shell' to the executor" in unlisted
    # Nor a tool listed for another role.
    reviewer = Access(policy, Role.REVIEWER, every_switch).refusal(READ)
    assert reviewer is not None and "to the reviewer" in reviewer


def test_switches_come_from_the_human_config() -> None:
    assert switched_on(Permissions().model_dump()) == frozenset()
    permissions = Permissions(network_access=True, admin_rights=True)
    assert switched_on(permissions.model_dump()) == {Permission.NETWORK, Permission.ADMIN}
    assert {p.value for p in Permission} - {"workspace"} == set(Permissions.model_fields)


def test_refusals_and_elevated_calls_are_audited(tmp_path: Path) -> None:
    ran: list[str] = []
    admin = tool("reboot", Permission.ADMIN, ran)
    registry = Registry([admin, SEARCH])
    policy = Policy(roles={Role.EXECUTOR: RolePolicy(tools=["reboot"])})
    entries: list[tuple[str, dict[str, Any]]] = []

    def box(*switches: Permission) -> Toolbox:
        access = Access(policy, Role.EXECUTOR, switches)
        return Toolbox(
            Workspace(tmp_path, "t"),
            registry,
            access=access,
            record=lambda a, d: entries.append((a, d)),
        )

    assert box().specs() == []  # nothing usable is offered
    assert not box().call(ToolCall(tool="reboot")).ok
    assert not box(*Permission).call(ToolCall(tool="search")).ok  # not in the policy
    assert box(Permission.ADMIN).call(ToolCall(tool="reboot")).ok
    assert ran == ["reboot"]
    assert [(a, d.get("permission"), d.get("elevated")) for a, d in entries] == [
        ("tool_refused", "admin_rights", None),
        ("tool_refused", "network_access", None),
        ("tool_called", "admin_rights", True),
    ]
    assert "not turned on" in entries[0][1]["reason"]
    assert "does not give 'search'" in entries[1][1]["reason"]


def test_agents_cannot_reach_the_policy_or_the_config(tmp_path: Path) -> None:
    box = Toolbox(Workspace(tmp_path, "t"))
    config = default_config_path()
    for target in (str(POLICY_PATH), str(config), f"../../{config.name}", "../policy.toml"):
        result = box.call(ToolCall(tool="write_file", args={"path": target, "content": "{}"}))
        assert not result.ok and "PathEscapeError" in (result.error or "")
    assert not config.exists()


# ── desman run ───────────────────────────────────────────────────────────────


def fake_script(tmp_path: Path) -> Path:
    routes = [
        {"match": "Execute", "steps": ['{"text": "Done."}']},
        {"match": "Review", "steps": ['{"verdict": "accept"}'], "repeat_last": True},
    ]
    return write(tmp_path / "fake.json", json.dumps({"routes": routes}))


def desman(*args: str | Path) -> Result:
    return CliRunner().invoke(cli, [str(a) for a in args])


ADMIN_WARNING = "admin_rights is on: agents may act with elevated privileges."


def test_every_run_warns_while_admin_rights_is_on(tmp_path: Path) -> None:
    quiet = desman("run", "g", "--fake-llm", fake_script(tmp_path))
    assert quiet.exit_code == EXIT_DONE, quiet.output
    assert ADMIN_WARNING not in quiet.output

    config = make_config()
    config.permissions.admin_rights = True
    ConfigManager(default_config_path()).save(config)
    loud = desman("run", "g", "--fake-llm", fake_script(tmp_path))
    assert loud.exit_code == EXIT_DONE, loud.output
    assert ADMIN_WARNING in loud.output
    as_json = desman("run", "g", "--fake-llm", fake_script(tmp_path), "--json")
    assert ADMIN_WARNING in as_json.stderr
    json.loads(as_json.stdout)  # the warning does not break machine output
    task_id = db.open_db().execute("SELECT id FROM tasks LIMIT 1").fetchone()[0]
    resumed = desman("resume", task_id, "--fake-llm", fake_script(tmp_path))
    assert ADMIN_WARNING in resumed.output


def test_a_broken_policy_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Policy:
        raise PolicyError("policy.toml: cannot read it (gone)")

    monkeypatch.setattr(runs_module, "default_policy", broken)
    result = desman("run", "g", "--fake-llm", fake_script(tmp_path))
    assert result.exit_code == 1
    assert "Cannot use the tool policy: policy.toml: cannot read it (gone)" in result.output
    assert not db.default_db_path().exists()  # stopped before creating a task


def test_running_executor_reloads_permissions_and_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from desman.core import policy as policy_module

    manager = ConfigManager(default_config_path())
    config = make_config(permissions=Permissions(network_access=True))
    manager.save(config)
    path = tmp_path / "policy.toml"
    path.write_text('[roles.executor]\ntools = ["web_fetch", "read_file"]\n', encoding="utf-8")
    monkeypatch.setattr(policy_module, "POLICY_PATH", path)
    access = runs_module.executor_access(manager.load(), load=manager.load)
    fetch = builtin_registry().get("web_fetch")
    assert fetch is not None and access.refusal(fetch) is None

    with manager.edit() as saved:
        saved.permissions.network_access = False
    assert "has not turned on" in (access.refusal(fetch) or "")
    manager.config_path.write_text("{", encoding="utf-8")
    assert "has not turned on" in (access.refusal(fetch) or "")

    manager.save(config)
    assert access.refusal(fetch) is None
    manager.config_path.write_text("{", encoding="utf-8")
    assert access.refusal(fetch) is None
    manager.config_path.unlink()
    assert "has not turned on" in (access.refusal(fetch) or "")

    write(path, '[roles.executor]\ntools = ["web_fetch", "read_file", "write_file"]\n')
    extra = builtin_registry().get("write_file")
    assert extra is not None and "does not give" in (access.refusal(extra) or "")
    assert "has not turned on" in (access.refusal(fetch) or "")
    manager.save(config)
    assert access.refusal(fetch) is None

    write(path, '[roles.executor]\ntools = ["read_file"]\n')
    assert "does not give" in (access.refusal(fetch) or "")
    write(path, "[roles.executor")
    assert "does not give" in (access.refusal(fetch) or "")
    assert access.refusal(READ_FILE) is None
    path.unlink()
    assert "does not give" in (access.refusal(fetch) or "")
    assert access.refusal(READ_FILE) is None
    write(path, "[roles.executor")
    assert access.refusal(READ_FILE) is None


def test_executor_access_uses_supplied_switches_without_a_loader() -> None:
    manager = ConfigManager(default_config_path())
    manager.save(make_config(permissions=Permissions(network_access=True)))
    access = runs_module.executor_access(make_config())
    fetch = builtin_registry().get("web_fetch")
    assert fetch is not None
    assert "has not turned on" in (access.refusal(fetch) or "")


def test_live_access_rereads_unchanged_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from desman.core import policy as policy_module

    manager = ConfigManager(tmp_path / "config.json")
    config = make_config()
    manager.save(config)
    path = write(tmp_path / "policy.toml", '[roles.executor]\ntools = ["web_fetch"]\n')
    monkeypatch.setattr(policy_module, "POLICY_PATH", path)
    config_reads = policy_reads = 0

    def load_config() -> Config:
        nonlocal config_reads
        config_reads += 1
        return manager.load()

    def read_policy(path: Path, known_tools: frozenset[str]) -> Policy:
        nonlocal policy_reads
        policy_reads += 1
        return load_policy(path, known_tools)

    monkeypatch.setattr(policy_module, "load_policy", read_policy)
    access = runs_module.executor_access(config, load=load_config)
    fetch = builtin_registry().get("web_fetch")
    assert fetch is not None
    for _ in range(3):
        assert "has not turned on" in (access.refusal(fetch) or "")
    assert (config_reads, policy_reads) == (3, 4)
    manager.save(make_config(permissions=Permissions(network_access=True)))
    write(path, '[roles.executor]\ntools = ["web_fetch", "read_file"]\n')
    for _ in range(3):
        assert access.refusal(fetch) is None
    assert (config_reads, policy_reads) == (6, 7)


def test_live_access_detects_in_place_edits_with_preserved_mtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager = ConfigManager(tmp_path / "config.json")
    config = make_config(permissions=Permissions(network_access=True))
    manager.save(config)
    path = write(tmp_path / "policy.toml", '[roles.executor]\ntools = ["read_file", "web_fetch"]\n')
    monkeypatch.setattr("desman.core.policy.POLICY_PATH", path)
    access = runs_module.executor_access(config, load=manager.load)
    fetch = builtin_registry().get("web_fetch")
    assert fetch is not None and access.refusal(fetch) is None

    before = manager.config_path.stat()
    saved = manager.config_path.read_bytes()
    updated = saved.replace(b'"network_access": true', b'"network_access":false')
    assert updated != saved
    manager.config_path.write_bytes(updated)
    os.utime(manager.config_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = manager.config_path.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert "has not turned on" in (access.refusal(fetch) or "")

    before = path.stat()
    write(path, '[roles.executor]\ntools = [             "web_fetch"]\n')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert "does not give" in (access.refusal(READ_FILE) or "")
