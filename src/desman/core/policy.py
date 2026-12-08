"""Tool policy: which role may use which tool, within what the human allowed (ROADMAP 3.2).

Two layers, both set by people only:

- the human's switches in config.json (`permissions`, set in `desman config`) are the upper
  bound: a tool that needs the network, a shell, files outside the workspace or admin rights is
  refused while its switch is off, whatever the policy says;
- `policy.toml` (shipped in the package, under version control) says which tools each role may
  use. A tool it does not list is refused even when every switch is on.

A tool is usable only when both allow it; the workspace tools need no switch. Agents can change
neither layer: they reach files only through the workspace tools, and neither file is in a
workspace. Every refusal is recorded in the audit (`tool_refused`, with the reason).

`admin_rights` stays available for the owner's test machines: off by default, and while it is
on, every run warns about it and every call of a tool that needs it is audited as elevated.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from desman.core.tools import Tool

POLICY_PATH: Final = Path(__file__).resolve().parent.parent / "policy.toml"


class Permission(StrEnum):
    """What a tool needs. The values are the human's switches in config.json (`permissions`)."""

    WORKSPACE = "workspace"
    """The task's own directory: needs no switch."""
    NETWORK = "network_access"
    SHELL = "shell_execution"
    FS_OUTSIDE = "fs_outside_access"
    ADMIN = "admin_rights"
    EXTENSIONS = "extensions"
    """Tools DESMAN made for itself and the person installed (ADR 0025 §4), and proposing one."""


EXT_PREFIX: Final = "ext_"
"""The names of installed extensions' tools (`desman.extensions`): given to a role by its
`extensions` flag in the policy, never by name."""


class Role(StrEnum):
    """Roles that may be given tools."""

    PLANNER = "planner"
    EXECUTOR = "executor"
    REVIEWER = "reviewer"
    NETWORK_EXECUTOR = "network_executor"
    """The executor of a job from desman-global (ROADMAP G.6b): someone else's task, so less."""
    NETWORK_CLUSTER_EXECUTOR = "network_cluster_executor"
    """A cluster job's executor when the cluster task does not allow code (ADR 0021)."""
    NETWORK_PLANNER = "network_planner"
    NETWORK_REVIEWER = "network_reviewer"


class PolicyError(ValueError):
    """policy.toml cannot be used. Never treated as "no policy" at a run's start: that would
    refuse everything silently or, worse, be mistaken for permission."""


class RolePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: list[str] = []
    extensions: bool = False
    """The role may use the installed extensions (`ext_*`), within the person's switch."""


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    roles: dict[Role, RolePolicy] = {}

    def tools_for(self, role: Role) -> frozenset[str]:
        rules = self.roles.get(role)
        return frozenset(rules.tools) if rules else frozenset()

    def extensions_for(self, role: Role) -> bool:
        rules = self.roles.get(role)
        return rules is not None and rules.extensions


def load_policy(path: Path = POLICY_PATH, known_tools: Iterable[str] | None = None) -> Policy:
    """Read and check a policy; with `known_tools`, a tool name not among them is an error (a
    misspelt name would otherwise refuse that tool without saying why)."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise PolicyError(f"{path}: cannot read it ({e})") from e
    try:
        policy = Policy.model_validate(data)
    except ValidationError as e:
        raise PolicyError(f"{path}: {e}") from e
    if known_tools is not None:
        known = set(known_tools)
        for role, rules in policy.roles.items():
            unknown = sorted(set(rules.tools) - known)
            if unknown:
                raise PolicyError(f"{path}: unknown tools for {role.value}: {', '.join(unknown)}")
    return policy


@cache
def _known_tools() -> frozenset[str]:
    from desman.core.tools import SELF_TOOLS, builtin_registry

    # Registered for self-change tasks only (`desman.selfcode`, ADR 0025).
    return frozenset(builtin_registry().names) | set(SELF_TOOLS)


def default_policy() -> Policy:
    """Read the shipped policy. A live access checks it at every tool call."""
    return load_policy(POLICY_PATH, known_tools=_known_tools())


def switched_on(permissions: Mapping[str, Any]) -> frozenset[Permission]:
    """The human's switches that are on, e.g. from `Config.permissions.model_dump()`."""
    names = {p.value for p in Permission}
    return frozenset(Permission(name) for name, on in permissions.items() if on and name in names)


class Access:
    """The checked policy bounds live policy changes. Human switches can go either way."""

    def __init__(
        self,
        policy: Policy,
        role: Role,
        switches: Iterable[Permission] = (),
        *,
        read_policy: Callable[[], Policy] | None = None,
        read_switches: Callable[[], Iterable[Permission]] | None = None,
    ) -> None:
        self.policy = policy
        self.role = role
        self._allowed = policy.tools_for(role)
        self._current_tools = self._allowed
        self._extensions = policy.extensions_for(role)
        self._current_extensions = self._extensions
        self._read_policy = read_policy
        self._switches = frozenset(switches)
        self._read_switches = read_switches

    @property
    def switches(self) -> frozenset[Permission]:
        return self._switches if self._read_switches is None else frozenset(self._read_switches())

    def refusal(self, tool: Tool[Any]) -> str | None:
        """Why the tool may not be used, or None if it may."""
        if self._read_policy is not None:
            # Keep the last successfully read policy if the file is temporarily unreadable.
            with suppress(PolicyError):
                current = self._read_policy()
                self._current_tools = current.tools_for(self.role)
                self._current_extensions = current.extensions_for(self.role)
        if tool.name.startswith(EXT_PREFIX):
            if not (self._extensions and self._current_extensions):
                return f"the tool policy gives no extensions to the {self.role.value}"
        elif tool.name not in self._allowed or tool.name not in self._current_tools:
            return f"the tool policy does not give {tool.name!r} to the {self.role.value}"
        if (
            tool.permission in (Permission.FS_OUTSIDE, Permission.EXTENSIONS)
            and self.role is not Role.EXECUTOR
        ):
            return f"{tool.name!r} is available only to the person's own executor"
        if tool.permission is not Permission.WORKSPACE and tool.permission not in self.switches:
            return (
                f"{tool.name!r} needs the permission {tool.permission.value!r}, "
                "which the human has not turned on"
            )
        return None


def executor_access(switches: Iterable[Permission] = ()) -> Access:
    """The executor's access under the shipped policy."""
    return Access(default_policy(), Role.EXECUTOR, switches)
