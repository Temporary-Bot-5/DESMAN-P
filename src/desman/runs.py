"""What a run of the local operator is made of, shared by `desman run`/`resume` and the chat.

The operator (ADR 0003) is the coordinator with its planner, executor and reviewer. Here it is
put together from the config: the models (a lineup per role, `llm.router`; the executor's per
kind of subtask, each with its other lineup for retries with another model), the executor's
access (the tool policy within the human's permissions) and its tools.
A valid review seal shows that the report the host reads was present at pytest's session end
in a run that reached it. Rewriting the report, summary and exit status outside pytest is
refused. Code under test that patches pytest, the runner or builtins in process can still
make tests appear to pass. The owner accepted this residual risk on 2026-12-02.
"""

from __future__ import annotations

import ast
import errno
import functools
import hashlib
import hmac
import posixpath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Collection, Mapping, Set
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

import click
import httpx

from desman import documents, extensions, knowledge, net, providers, selfcode, ui
from desman.agents import (
    CODE_TOOL_ROUNDS,
    MASTER_TOOL_ROUNDS,
    MAX_TOOL_ROUNDS,
    evidence_budget,
    llm_executor,
    llm_reviewer,
)
from desman.config import (
    Config,
    ConfigError,
    MasterChoices,
    Tuning,
    open_config,
)
from desman.core import calls, db, holds, protected
from desman.core import choices as module_choices
from desman.core.context import DEFAULT_BUDGET_TOKENS, Knowledge
from desman.core.coordinator import (
    REVIEW_TEST_TIMEOUT,
    Coordinator,
    Crew,
    Executor,
    Failure,
    Labels,
    Outcome,
    ReviewTestRun,
    ReviewTestRunner,
    ReviewTests,
    SelfChanges,
    Work,
    review_test_modules,
    review_test_names,
)
from desman.core.effects import evidence, last_review_tests, quote_sources
from desman.core.models import Kind, Subtask, TaskSpec
from desman.core.owner import current_owner, owner_is_gone
from desman.core.policy import (
    Access,
    Permission,
    Policy,
    PolicyError,
    Role,
    default_policy,
    switched_on,
)
from desman.core.retry import FailureKind, RetryPolicy, Strategy, strategy_for
from desman.core.sandbox import MOUNT_POINT, Sandbox, SandboxUnavailable
from desman.core.search import Tavily, client, open_sources
from desman.core.states import Actor
from desman.core.store import DEFAULT_LEASE_SECONDS, DEFAULT_REVIEW_SECONDS, Store
from desman.core.tools import Registry, builtin_registry
from desman.core.web import SearchEngine, Web, WebCache
from desman.core.workspace import PathEscapeError, Workspace, is_work_file, workspace_root_for
from desman.i18n import t
from desman.llm import catalog, hub, router
from desman.llm.base import LLM, Completion, RateLimited, Request
from desman.llm.cache import Cached
from desman.llm.limiter import Buckets, Limited, Local
from desman.llm.openai_compat import key_id
from desman.llm.structured import translating
from desman.net import jobs, protocol
from desman.net.node import EXTEND_WHEN, capabilities
from desman.net.search_lend import Lent, borrower_identity
from desman.planner import MAX_PARTS, MAX_SUBTASKS, decomposer
from desman.searxng import engine as searxng_engine

PAGE_TUNING_DEFAULTS: Mapping[str, int] = {"workers": 3, "chat_turns": 4}

TUNING_DEFAULTS: Mapping[str, int] = {
    "master_rounds": MASTER_TOOL_ROUNDS,
    "code_rounds": CODE_TOOL_ROUNDS,
    "max_subtasks": MAX_SUBTASKS,
    "max_parts": MAX_PARTS,
    "context_tokens": DEFAULT_BUDGET_TOKENS,
    "max_attempts": RetryPolicy().max_attempts,
    "max_transient": RetryPolicy().max_transient,
}
"""What each number of `config.Tuning` is when the person left it unset."""


def tuned(tuning: Tuning, name: str) -> int:
    """A number of the tuning: the person's, or the default."""
    value: int | None = getattr(tuning, name)
    return {**TUNING_DEFAULTS, **PAGE_TUNING_DEFAULTS}[name] if value is None else value


def tuned_spec(spec: TaskSpec, tuning: Tuning) -> TaskSpec:
    """A planned task with the retry budgets of the tuning (a --spec keeps its own)."""
    retry = RetryPolicy(
        max_attempts=tuned(tuning, "max_attempts"), max_transient=tuned(tuning, "max_transient")
    )
    return spec.model_copy(update={"retry": retry})


@dataclass(frozen=True)
class Master:
    """Who may be the master module (ADR 0015), as found at one moment."""

    models: tuple[LLM, LLM | None] | None
    choice: router.Choice | None = None
    problem: str | None = None
    """Why none may (`router.NoProvider`)."""
    other_choice: router.Choice | None = None
    """The model an "other model" attempt of the master asks first (None: there is none)."""


@dataclass(frozen=True)
class Models:
    llm: LLM
    """The executor's models; every role without its own (`roles`) asks them too."""
    other: LLM | None
    """For "other model" retries (ROADMAP 2.9); None if there is no other model."""
    choice: router.Choice | None = None
    """The executor's first model; None for a fake."""
    roles: Mapping[calls.Role, LLM] = field(default_factory=dict)
    other_choice: router.Choice | None = None
    kinds: Mapping[Kind, tuple[LLM, LLM | None]] = field(default_factory=dict)
    """The executor's main and other models for subtasks of each kind (ROADMAP 4.5); a kind
    not in it (all of them, for a fake) asks `llm` and `other`."""
    step_seconds: int = 0
    """The longest one step of an agent may wait on its models (0: unknown, a fake). A lease
    or a review's reservation shorter than that could run out while nobody can renew it."""
    master: tuple[LLM, LLM | None] | None = None
    """The main and other models of a master subtask (ADR 0015); None: no qualified model is
    ready (a fake serves it with `llm`)."""
    master_choice: router.Choice | None = None
    """The model a master subtask asks first (None for a fake, or without one)."""
    no_master: str | None = None
    """Why no model may be the master now (None: one may, or a fake)."""
    find_master: Callable[[], Master] | None = None
    """The master as the tuning is now (a worker's is refreshed while it runs): a model the
    person names after the run started serves the next attempt. None: `master` is all there is."""

    def for_(self, role: calls.Role) -> LLM:
        return self.roles.get(role, self.llm)

    def executor(self, kind: Kind, master: bool = False) -> tuple[LLM, LLM | None]:
        """The main and other models of the executor of a subtask of `kind` (of a master
        subtask: the master's, or the kind's when no model qualifies; the executor refuses
        such work, `_executor`)."""
        current = self.current_master() if master else None
        if current is not None:
            return current
        return self.kinds.get(kind, (self.llm, self.other))

    def master_status(self) -> Master:
        """The current lineup and the information shown to the person choosing it."""
        if self.find_master is not None:
            return self.find_master()
        return Master(self.master, self.master_choice, self.no_master)

    def current_master(self) -> tuple[LLM, LLM | None] | None:
        """The main and other models of a master subtask now; None: none qualifies."""
        return self.master_status().models

    def labels(self, subtask: Subtask) -> Labels:
        """How the coordinator tells apart the models the executor asks for `subtask`."""
        main, other = self.executor(subtask.kind, subtask.master)
        with calls.for_(calls.Purpose(calls.Role.EXECUTOR, task_id=subtask.task_id)):
            chain = other.current() if isinstance(other, Scoped) else other
            choices = getattr(chain, "choices", None) if chain is not None else None
            main_chain = main.current() if isinstance(main, Scoped) else main
            main_choices = getattr(main_chain, "choices", None)
            if main_choices:
                alternatives = tuple(c.label for c in router.other_lineup(main_choices))
            else:
                alternatives = tuple(c.label for c in choices) if choices else ()
            return label(main), (alternatives or (label(other),)) if other is not None else None

    def first(self, role: calls.Role) -> router.Choice | None:
        """The model `role` asks first (None for a fake)."""
        choices = getattr(self.for_(role), "choices", None)
        return choices[0] if choices else None


def models(
    config: Config,
    conn: sqlite3.Connection,
    *,
    provider: str | None = None,
    model: str | None = None,
    cache: bool = True,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] | None = None,
    only: Collection[str] | None = None,
    timeout_cap: float | None = None,
    wrap: Callable[[LLM, router.Choice], LLM] | None = None,
    read_tuning: Callable[[], Tuning] | None = None,
    read_master: Callable[[], MasterChoices] | None = None,
    master_candidate: str | None = None,
    task_conn: sqlite3.Connection | None = None,
) -> Models:
    """A lineup of models per role (`router.lineup`), each model paced by the rate limiter in
    the database, quick blips retried, calls logged and accepted replies kept there. `provider`
    and `model` narrow the choice like `desman run --provider/--model`; only a pinned `model`
    leaves no other model for retries. `only`: the models of these providers alone (the ones
    lent to desman-global); `wrap` goes around each model inside the cache (a quota). Raises
    `router.NoProvider`. `read_tuning` supplies the worker’s in-memory tuning snapshot,
    and `read_master` its admissions. Both are refreshed at its config checks.
    `master_candidate` pins the benchmark executor to one named model. If `task_conn` is
    supplied, benchmark task attribution and per-run call totals are recorded there."""
    clients: dict[tuple[str, str | None, tuple[str, ...]], LLM] = {}
    timeouts: list[float] = []
    buckets = Buckets(conn, clock)
    recorder = calls.recorder(conn, task_conn=task_conn)
    used: dict[tuple[calls.Role, catalog.Lane | None, tuple[str, str] | None], str] = {}

    def member(
        choice: router.Choice, first: str | None, *, held: Set[tuple[str, str]] = frozenset()
    ) -> LLM:
        # Share key state between roles with the same model and effective key order.
        keys = config.keys(choice.provider.key_env or "")
        applicable = first if any(key_id(k.value) == first for k in keys) else None
        # Identical orders share refusal/limit state, including an explicit default key.
        if keys and applicable == key_id(keys[0].value):
            applicable = None
        keys = [k for k in keys if (key_id(k.value), choice.label) not in held]
        cfg = config.model_copy(
            update={
                "api_keys": {
                    **config.api_keys,
                    **({choice.provider.key_env: keys} if choice.provider.key_env else {}),
                }
            }
        )
        identity = (choice.label, applicable, tuple(key_id(k.value) for k in keys))
        if identity not in clients:
            api = router.connect(
                cfg,
                choice,
                first_key=applicable,
                timeout_cap=timeout_cap,
                on_call=recorder,
                client=client,
            )
            timeouts.append(min(api.timeout, api.max_timeout))
            paced: LLM
            server = None
            if choice.provider.local:  # paced by the machine, not by a rate
                server = f"{choice.provider.id}@{api.base_url}"
                paced = Local(api, buckets, choice.label, server, sleep=sleep)
            else:
                key_count = max(1, len(api.keys))
                paced = Limited(
                    api, buckets, choice.label, choice.spec.rpm * key_count, sleep=sleep
                )
            backed: LLM = router.Backoff(paced, sleep=sleep)
            if wrap is not None:
                backed = wrap(backed, choice)
            clients[identity] = (
                Cached(backed, conn, choice.model, server=server) if cache else backed
            )
        return clients[identity]

    def chain(
        choices: list[router.Choice],
        role: calls.Role = calls.Role.EXECUTOR,
        kind: catalog.Lane | None = None,
        current: Config = config,
        *,
        other: bool = False,
        held: Set[tuple[str, str]] = frozenset(),
    ) -> router.Fallback:
        first = router.preferred_key(current, role, kind)
        automatic = (
            provider is None
            and model is None
            and router.preferred(current, role, kind) is None
            and router.preferred_key(current, role, kind) is None
        )
        capacity = (
            router.capacity_order(
                conn, current, router.spread_tier(choices, role, kind), buckets.clock
            )
            if automatic
            else None
        )

        def order(available: list[router.Choice]) -> list[router.Choice]:
            actual = used.get((role, kind, router.call_scope()))
            if other:
                if actual is None:
                    alternatives = router.other_lineup(available)
                    return alternatives or available
                main = next((c for c in available if c.label == actual), None)
                rest = [c for c in available if c.label != actual]
                if main is not None:
                    rest.sort(key=lambda c: c.provider.id == main.provider.id)
                return rest or available
            return capacity(available) if capacity else available

        def remember(label: str) -> None:
            identity = (role, kind, router.call_scope())
            used.pop(identity, None)
            used[identity] = label
            if len(used) > 256:
                used.pop(next(iter(used)))

        def actual_label() -> str | None:
            if other:
                try:
                    alternatives = order(choices)
                except ModuleWaiting:
                    return None
                return alternatives[0].label if alternatives else None
            return used.get((role, kind, router.call_scope()))

        result = router.Fallback(
            [(member(c, first, held=held), c) for c in choices],
            order=order if other or capacity else None,
            sticky=not other,
            health=(
                router.health_order(
                    conn,
                    buckets.clock,
                    keep=choices[0].label
                    if (router.preferred(current, role, kind) is not None or first is not None)
                    and not other
                    else None,
                )
                if model is None
                else None
            ),
            on_used=None if other else remember,
            label_for=actual_label,
            conn=conn,
        )
        if other:
            alternatives = router.other_lineup(choices)
            if alternatives:
                result.label = alternatives[0].label
        return result

    local_choices = {
        (p.id, p.model(config)): router._choice(config, p, p.model(config))
        for p in providers.ready(config)
        if p.local
    }
    candidate = (
        router.master_candidate(config, master_candidate, local_choices=local_choices)
        if master_candidate is not None
        else None
    )
    if (
        candidate is not None
        and provider is None
        and not any(not p.paid for p in providers.ready(config))
    ):
        provider = candidate.provider.id

    def master_identity(current: Config) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return tuple(current.master.admitted), tuple(current.master.revoked)

    def current_config() -> Config:
        if read_tuning is None and read_master is None:
            return config
        return config.model_copy(
            update={
                "tuning": config.tuning if read_tuning is None else read_tuning(),
                "master": config.master if read_master is None else read_master(),
            }
        )

    lineups: dict[
        tuple[
            calls.Role,
            catalog.Lane | None,
            tuple[tuple[str, ...], tuple[str, ...]] | None,
            str | None,
            str | None,
        ],
        list[router.Choice],
    ] = {}

    def lineup(
        role: calls.Role, kind: catalog.Lane | None = None, current: Config = config
    ) -> list[router.Choice]:
        if kind == catalog.MASTER and candidate is not None:
            return [candidate]
        identity = (
            role,
            kind,
            master_identity(current) if kind == catalog.MASTER else None,
            router.preferred(current, role, kind),
            router.preferred_key(current, role, kind),
        )
        if identity not in lineups:
            lineups[identity] = router.lineup(
                current, role, provider, model, kind=kind, local_choices=local_choices
            )
        choices = lineups[identity]
        if only is not None:
            choices = [c for c in choices if c.provider.id in only]
            if not choices:
                raise router.NoProvider("none of the providers lent has a model for this")
        return choices

    def scoped(
        role: calls.Role,
        kind: catalog.Lane | None = None,
        *,
        other: bool = False,
        base: Config = config,
    ) -> LLM | None:
        own = lineup(role, kind, base)
        selected = router.other_lineup(own) if other else own
        if other and (model is not None or not selected):
            return None
        default = chain(own, role, kind, base, other=other)
        field = router.tuning_field(role, kind)
        chains: dict[tuple[str, ...], router.Fallback] = {}

        def current() -> router.Fallback:
            purpose = calls.purpose()
            scope: holds.Scope = (
                "network"
                if only is not None
                else "session"
                if role == calls.Role.INTERLOCUTOR
                else "task"
            )
            identity = (
                ""
                if only is not None
                else (purpose.session_id if scope == "session" else purpose.task_id) or ""
            )
            cfg = current_config() if only is None else config
            if only is None and identity and field:
                own_choice = module_choices.get(
                    conn, "session" if scope == "session" else "task", identity, field
                )
                cfg = module_choices.effective(cfg, field, own_choice)
            own = lineup(role, kind, cfg)
            current_holds = holds.active(conn, scope, identity)
            removed = {(h.source, h.model) for h in current_holds if h.state == "removed"}
            own = [
                c
                for c in own
                if any((source, c.label) not in removed for source in router.sources(cfg, c))
            ]
            # A stopped interlocutor queues instead of silently answering through a replacement.
            if (
                role == calls.Role.INTERLOCUTOR
                and own
                and any(h.state == "stopped" for h in current_holds)
            ):
                first = own[0]
                preferred = router.preferred_key(cfg, role, kind)
                sources = [
                    source
                    for source in router.sources(cfg, first)
                    if (source, first.label) not in removed
                ]
                source = preferred if preferred in sources else next(iter(sources), "")
                session = conn.execute(
                    "SELECT created_at FROM sessions WHERE id=?", (identity,)
                ).fetchone()
                latest = conn.execute(
                    "SELECT provider, model, key_id FROM model_calls WHERE session_id=? "
                    "AND role='interlocutor' AND error_kind IS NULL ORDER BY seq DESC LIMIT 1",
                    (identity,),
                ).fetchone()
                serving = {(source, first.label)}
                if latest is not None:
                    serving.add(
                        (
                            latest["key_id"] or latest["provider"],
                            f"{latest['provider']}/{latest['model']}",
                        )
                    )
                if any(
                    h.state == "stopped"
                    and (h.source, h.model) in serving
                    and (h.scope == "session" or session is not None and session[0] <= h.at)
                    for h in current_holds
                ):
                    raise ModuleWaiting(field or role.value)
            held = {(h.source, h.model) for h in current_holds}
            own = [
                c
                for c in own
                if any((source, c.label) not in held for source in router.sources(cfg, c))
            ]
            selected = own
            if not selected:
                raise ModuleWaiting(field or role.value)
            signature = (
                router.preferred_key(cfg, role, kind) or "",
                *(
                    c.label
                    + ":"
                    + ",".join(
                        source for source in router.sources(cfg, c) if (source, c.label) not in held
                    )
                    for c in selected
                ),
            )
            if signature not in chains:
                chains[signature] = chain(selected, role, kind, cfg, other=other, held=held)
            return chains[signature]

        return Scoped(current, default)

    main_roles: dict[calls.Role, LLM] = {}
    for role in calls.Role:
        main = scoped(role)
        assert main is not None
        main_roles[role] = main
    kinds: dict[Kind, tuple[LLM, LLM | None]] = {}
    for kind in Kind:
        main = scoped(calls.Role.EXECUTOR, kind)
        assert main is not None
        kinds[kind] = (main, scoped(calls.Role.EXECUTOR, kind, other=True))
    found: dict[tuple[str | None, str | None, tuple[tuple[str, ...], tuple[str, ...]]], Master] = {}

    def find_master() -> Master:
        cfg = current_config()
        # Only the master's own choices decide who it is (`router._master_lineup`).
        identity = (cfg.tuning.models.master, cfg.tuning.keys.master, master_identity(cfg))
        if identity not in found:
            try:
                masters = lineup(calls.Role.EXECUTOR, catalog.MASTER, cfg)
            except router.NoProvider as e:
                found[identity] = Master(None, problem=str(e))
            else:
                main = scoped(calls.Role.EXECUTOR, catalog.MASTER, base=cfg)
                assert main is not None
                other = scoped(calls.Role.EXECUTOR, catalog.MASTER, other=True, base=cfg)
                others = router.other_lineup(masters) if other is not None else []
                found[identity] = Master(
                    (main, other), masters[0], other_choice=others[0] if others else None
                )
        return found[identity]

    # Never for desman-global (ADR 0015, decision 6).
    first_master = find_master() if only is None else Master(None)
    executor = lineup(calls.Role.EXECUTOR)
    others = [] if model is not None else router.other_lineup(executor)
    return Models(
        main_roles[calls.Role.EXECUTOR],
        scoped(calls.Role.EXECUTOR, other=True),
        executor[0],
        main_roles,
        others[0] if others else None,
        kinds,
        step_seconds(max(timeouts, default=0.0)),
        first_master.models,
        first_master.choice,
        first_master.problem,
        find_master if only is None else None,
    )


class ModuleWaiting(RateLimited):
    """A human hold is a LIMIT wait: it never spends a task attempt."""

    automatic_wait = False

    def __init__(self, role: str) -> None:
        super().__init__("modules", retry_after=30)
        self.role = role
        self.args = (f"no module left for {role}",)

    def display(self) -> str:
        return t("no module left for {role}", role=self.role)


class Scoped(router.Fallback):
    """Resolve a task/session preference at every call, retaining acceptance on its chain."""

    def __init__(self, current: Callable[[], router.Fallback], default: router.Fallback) -> None:
        super().__init__(default.members)
        self.current = current
        self.last: router.Fallback | None = None

    @property
    def label(self) -> str:
        return self.current().label if hasattr(self, "current") else self._label

    @label.setter
    def label(self, value: str) -> None:
        self._label = value

    @property
    def choices(self) -> list[router.Choice]:
        return self.current().choices

    @property
    def last_call(self) -> router.LastCall:
        return self.last.last_call if self.last is not None else router.LastCall()

    def largest_request(self, *, known_only: bool = False) -> int | None:
        return self.current().largest_request(known_only=known_only)

    @property
    def has_untried(self) -> bool:
        return self.last is not None and self.last.has_untried

    def complete(self, request: Request) -> Completion:
        self.last = self.current()
        return self.last.complete(request)

    def accept(self, request: Request, reply: Completion) -> None:
        if self.last is not None:
            self.last.accept(request, reply)


CALLS_PER_STEP = 2
"""Model calls one step of an agent may make in a row: its request and one repair request
(`llm.structured.complete_json`)."""
WAITS_PER_CALL = 30.0
"""Seconds a call may spend besides the model's answer: quick repeats (`router.Backoff`) and
waiting its turn (`llm.limiter`)."""


def step_seconds(timeout: float) -> int:
    """How long one step may take when each call may take up to `timeout` seconds."""
    if timeout <= 0:
        return 0
    return int(CALLS_PER_STEP * (timeout + WAITS_PER_CALL) + WAITS_PER_CALL)


def label(llm: LLM) -> str:
    """How the coordinator tells the executor's models apart (`Failure.unfit_provider`)."""
    return str(getattr(llm, "label", llm.name))


def _live_switches(
    config: Config, load: Callable[[], Config]
) -> Callable[[], frozenset[Permission]]:
    """Read switches live, retaining the last good switches if a read fails."""
    current = switched_on(config.permissions.model_dump())

    def read() -> frozenset[Permission]:
        nonlocal current
        try:
            current = switched_on(load().permissions.model_dump())
        except FileNotFoundError:
            current = frozenset()
        except (OSError, ConfigError):
            pass
        return current

    return read


def executor_access(
    config: Config,
    *,
    stderr: bool = False,
    sandbox: Sandbox | None = None,
    load: Callable[[], Config] | None = None,
) -> Access:
    """What the executor's tools may do: the tool policy within the human's permissions. Warns
    about switches that are on but cannot work, and about admin_rights at every run."""
    permissions = config.permissions
    if permissions.admin_rights:  # at every run, not only when it was turned on
        ui.warn(t("admin_rights is on: agents may act with elevated privileges."), stderr=stderr)
    if permissions.shell_execution:
        sandbox = Sandbox() if sandbox is None else sandbox
        problem = sandbox.unavailable()
        if problem is not None:  # the switch alone would look like commands can run
            ui.warn(
                t(
                    "shell_execution is on, but there is no sandbox to run commands in "
                    "({reason}): run_command stays off.",
                    reason=problem,
                ),
                stderr=stderr,
            )
            if sandbox.image_present is False:
                ui.warn(t("Set up the Docker sandbox with `desman sandbox setup`."), stderr=stderr)
            elif sandbox.backend == "docker" and not sandbox.docker:
                ui.warn(t("Install Docker with `desman docker install`."), stderr=stderr)
    if permissions.extensions:
        sandbox = Sandbox() if sandbox is None else sandbox
        problem = sandbox.unavailable()
        if problem is not None:  # installed tools would vanish from the offer without a word
            ui.warn(
                t(
                    "extensions is on, but there is no sandbox to run tools in ({reason}): "
                    "installed tools stay off.",
                    reason=problem,
                ),
                stderr=stderr,
            )
    if (
        permissions.network_access
        and not providers.search_engines(config)
        and borrower_identity(config) is None
    ):
        ui.warn(
            t(
                "network_access is on, but no engine for the whole web is set up: web_search "
                "covers only Wikipedia, Stack Overflow, arXiv and GitHub. Add one in `desman "
                "search setup` or use `desman config`."
            ),
            stderr=stderr,
        )
    return Access(
        _checked_policy(),
        Role.EXECUTOR,
        switched_on(permissions.model_dump()),
        read_policy=default_policy,
        read_switches=_live_switches(config, load) if load is not None else None,
    )


def _checked_policy() -> Policy:
    try:
        return default_policy()
    except PolicyError as e:
        raise click.ClickException(t("Cannot use the tool policy: {error}", error=e)) from e


def guard(store: Store) -> None:
    """Refuse to run while protected files changed without the person's approval (ROADMAP
    5.3): called before any work starts, and again by every coordinator put together here."""
    try:
        protected.require(store.conn)
    except protected.ProtectedError as e:
        raise click.ClickException(t("Cannot check the protected files: {error}", error=e)) from e
    except protected.Blocked as e:
        raise click.ClickException(blocked(e.changes)) from e


def blocked(changes: list[protected.Change]) -> str:
    return t(
        "Protected files changed without your approval: {files}. Nothing runs until you look "
        "at the change (`desman protected show --diff`) and approve it (`desman protected "
        "approve`).",
        files=", ".join(c.path for c in changes),
    )


def web(
    config: Config,
    store: Store,
    http: httpx.Client | None = None,
    *,
    load: Callable[[], Config] | None = None,
) -> Web:
    """The web tools' view of the config: the open sources, the engines the human set up (in
    `providers.SEARCH` order), the cache. The engines share `http`; a new client without it
    (a one-task process), so a long-lived caller passes its own and closes it."""
    http = client() if http is None else http
    engines: list[SearchEngine] = []
    for p in providers.search_engines(config):
        if p.id == "searxng":
            engines.append(searxng_engine(config, http, store.clock))
        elif p.id == "tavily" and p.key_env is not None:
            engines.append(Tavily([k.value for k in config.keys(p.key_env)], http))
    if not engines and (lent := Lent.from_config(config, store.conn, http, store.clock, load=load)):
        engines.append(lent)
    return Web(engines=engines, sources=open_sources(http), cache=WebCache(store.conn, store.clock))


def document_fetch_allowed(access: Access) -> bool:
    fetch = builtin_registry().get("web_fetch")
    return fetch is not None and access.refusal(fetch) is None


def document_web(
    goal: str, config: Config, store: Store, access: Access, http: httpx.Client | None = None
) -> Web | None:
    """Prefetch only when the executor could use the registered fetch tool."""
    if not documents.reading_urls(goal) or not document_fetch_allowed(access):
        return None
    return web(config, store, http)


def prefetch_notices(fetched: documents.Prefetched) -> list[str]:
    chars = {item["url"]: item.get("chars") for item in fetched.details}
    return [
        t(
            "Saved the page {url} ({chars} characters) to read it in parts.",
            url=file.source,
            chars=chars[file.source],
        )
        for file in fetched.given
    ]


def task_tree(conn: sqlite3.Connection, personalize: bool) -> tuple[knowledge.Node, ...]:
    """The knowledge tree tasks choose from (K.3): the release part, and the person's nodes
    (K.4) while they agreed to personalisation."""
    return knowledge.for_tasks(knowledge.personal(conn) if personalize else ())


def _personalize() -> bool:
    """Whether the person agrees to personalisation now (no config that loads: no)."""
    try:
        return open_config().load().personalize
    except ConfigError:
        return False


_REVIEW_COPY_PREFIX = "review-"
_REVIEW_REPORT_LIMIT = 1024 * 1024
_REVIEW_SEAL_PREFIX = "desman-review-seal "
_REVIEW_DUMP_PERIOD = 5
_REVIEW_RUNNER = "run_review.py"
_REVIEW_SCRIPT_INPUT = re.compile(rb"\b(?:sys\.(?:argv|stdin)\b|input\s*\()")
_REVIEW_SCRIPT_SOURCE = re.compile(
    rb"\b(?:sys\.(?:argv|stdin)\b|(?:input|parse_args)\s*\(|getopt\b)"
)


def _review_runner() -> str:
    return f"""\
import sys


def main():
    import hmac
    import os
    import stat
    import traceback
    from hashlib import sha256

    try:
        import faulthandler
        stderr_fd = os.dup(2)
        faulthandler.enable(file=stderr_fd)
        faulthandler.dump_traceback_later({_REVIEW_DUMP_PERIOD}, repeat=True, file=stderr_fd, exit=False)
    except (ImportError, AttributeError, OSError, RuntimeError):
        pass

    args = ["-p", "no:faulthandler", *sys.argv[1:]]

    # Consume the key before pytest or workspace code loads. WASI has no dup syscall;
    # write directly to its inherited fd 1, bypassing pytest's sys-level capture.
    key = bytes.fromhex(sys.stdin.readline(66))
    if len(key) != 32:
        sys.exit("Review runner requires a 32-byte seal key on stdin")
    seal = hmac.new(key, digestmod=sha256)
    del key
    update_seal, seal_digest = seal.update, seal.hexdigest
    open_report, read_report, close_report = os.open, os.read, os.close
    stat_report, is_regular, write_seal = os.fstat, stat.S_ISREG, os.write
    read_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if sys.platform == "wasi":
        os.close(0)
        stdout_fd = 1
    else:
        # Sandbox stdin can be seekable. Detach it before collecting workspace code.
        with open(os.devnull, "rb") as empty:
            os.dup2(empty.fileno(), 0)
        stdout_fd = os.dup(1)
    sys.argv = [sys.argv[0]]
    if sys.platform == "wasi":
        sys.path.append("/site")
        args += ["--capture=sys", "-p", "no:logging"]
    else:
        # bwrap and Docker mount pytest here. Isolated Python ignores PYTHONPATH.
        sys.path.insert(0, "/opt/desman/python")

    import pytest


    class CollectionExit:
        @pytest.hookimpl(wrapper=True)
        def pytest_make_collect_report(self, collector):
            # pytest normally turns a collection-time SystemExit into an internal error.
            try:
                return (yield)
            except SystemExit as error:
                stack = "".join(traceback.format_tb(error.__traceback__))
                return pytest.CollectReport(
                    collector.nodeid, "failed", stack + f"E   SystemExit: {{error}}", []
                )


    class SealReport:
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_sessionfinish(self, session):
            # The JUnit plugin writes its report in the inner sessionfinish hooks.
            report = session.config.option.xmlpath
            result = yield
            try:
                fd = open_report(report, read_flags)
                try:
                    if not is_regular(stat_report(fd).st_mode):
                        return result
                    data = bytearray()
                    while len(data) <= {_REVIEW_REPORT_LIMIT}:
                        chunk = read_report(fd, {_REVIEW_REPORT_LIMIT} + 1 - len(data))
                        if not chunk:
                            break
                        data.extend(chunk)
                finally:
                    close_report(fd)
            except OSError:
                return result
            if len(data) <= {_REVIEW_REPORT_LIMIT}:
                update_seal(f"{{int(session.exitstatus)}}\\n".encode() + data)
                write_seal(stdout_fd, f"\\n{_REVIEW_SEAL_PREFIX}{{seal_digest()}}\\n".encode())
            return result


    return pytest.main(args, plugins=[CollectionExit(), SealReport()])


sys.exit(main())
"""


def _review_trace_frames(trace: str) -> list[tuple[str, int, str]]:
    # Pytest renders collection frames, failure locations and syntax errors differently.
    frames = re.findall(
        r'(?m)^(?:(?:E +| +)File "([^"\n]+)", line ([0-9]{1,9})(?:, in ([^\n]+))?'
        # A frame is a .py path, never pytest's `E   ...` message (e.g. "bad time 10:30").
        r"|(<frozen runpy>|[^\sE][^\n]*?\.py|E[^\s][^\n]*?\.py):([0-9]{1,9})"
        r"(?:: (?:in ([^\n]+)|[A-Za-z_][\w.]*))?)$",
        trace,
    )
    result = []
    for syntax_path, syntax_line, syntax_function, path, line, function in frames:
        # The ini's `pythonpath = ..` makes paths like /workspace/.desman-review-X/../calc.py.
        relative = posixpath.normpath(syntax_path or path).removeprefix(f"{MOUNT_POINT}/")
        result.append((relative, int(syntax_line or line), syntax_function or function))
    return result


_COMMON_PYPI_IMPORTS = frozenset(
    [
        "flask",
        "django",
        "fastapi",
        "numpy",
        "pandas",
        "scipy",
        "matplotlib",
        "requests",
        "httpx",
        "aiohttp",
        "bs4",
        "lxml",
        "yaml",
        "toml",
        "pydantic",
        "sqlalchemy",
        "torch",
        "tensorflow",
        "sklearn",
        "PIL",
        "cv2",
        "click",
        "typer",
        "rich",
        "tqdm",
        "jinja2",
        "boto3",
        "redis",
        "psycopg2",
        "pymongo",
        "openai",
        "anthropic",
        "transformers",
        "seaborn",
        "plotly",
        "dash",
        "streamlit",
        "nltk",
        "spacy",
        "sympy",
        "networkx",
        "dateutil",
        "pytz",
        "arrow",
        "ujson",
        "orjson",
        "msgpack",
        "websockets",
        "paramiko",
        "cryptography",
        "jwt",
        "markdown",
        "docx",
        "openpyxl",
        "xlrd",
        "reportlab",
        "pygame",
        "kivy",
    ]
)


_REVIEW_STACK_LINE = r"  (?:File [^\n]*|<no Python frame>|\.\.\.)"
_REVIEW_DUMP = re.compile(
    r"(?m)^Timeout \(\d+:\d{2}:\d{2}(?:\.\d+)?\)![ \t]*(?:\n|$)"
    rf"(?:\n*(?:Current thread|Thread) [^\n]*(?:\n|$)(?:{_REVIEW_STACK_LINE}(?:\n|$))*)*"
)


def _review_dump_complete(dump: str) -> bool:
    # An interrupted dump can end at its header, thread heading or a partial frame.
    return bool(
        re.search(r'(?m)^  (?:File ".+", line \d+ in .+|<no Python frame>|\.\.\.)\n\Z', dump)
    )


def _review_hang(stderr: str, root: Path, copied_files: set[str], reviewer_file: str) -> str | None:
    dumps = _REVIEW_DUMP.findall(stderr)
    if dumps and not _review_dump_complete(dumps[-1]):
        dumps.pop()
    window = dumps[-4:]
    if len(window) < 4 or not all(map(_review_dump_complete, window)):
        return None
    samples = [_blame_stack(dump, root, copied_files, reviewer_file, "hung") for dump in window]
    last = samples[-1]
    if last and all(sample and sample[0] == last[0] for sample in samples):
        return last[1]
    return None


def _review_crash(
    output: str, root: Path, copied_files: set[str], reviewer_file: str
) -> str | None:
    """A run killed by the code under test (segfault, abort): pytest's faulthandler prints the
    stack after "Fatal Python error", and no report is written."""
    dumps = re.split(r"(?m)^Fatal Python error: [^\n]*$", output)
    if len(dumps) == 1:
        return None
    blame = _blame_stack(dumps[-1], root, copied_files, reviewer_file, "crashed")
    return blame[1] if blame else None


def _blame_stack(
    dump: str, root: Path, copied_files: set[str], reviewer_file: str, what: str
) -> tuple[tuple[str, ...], str] | None:
    stacks = re.findall(
        r"(?m)^(?:Current thread|Thread) [^\n]+ \(most recent call first\):\n"
        rf"((?:{_REVIEW_STACK_LINE}(?:\n|$))+)",
        dump,
    )
    runner = posixpath.join(posixpath.dirname(reviewer_file), _REVIEW_RUNNER)
    for stack in stacks:
        frames = []
        for path, line, function in re.findall(
            r'(?m)^  File "([^"\n]+)", line ([0-9]{1,9}) in ([^\n]+)$', stack
        ):
            normalized = posixpath.normpath(path.replace("\\", "/"))
            relative = normalized.removeprefix(f"{MOUNT_POINT}/")
            relative = relative.removeprefix(f"{root.as_posix()}/")
            if relative == runner:
                continue
            if relative != normalized or relative in copied_files or relative == reviewer_file:
                frames.append((relative, line, function))
        if not frames or frames[0][0] not in copied_files:
            continue
        path, line, function = frames[0]
        where = f"{path}:{line}"
        reviewer_frames = [frame for frame in frames if frame[0] == reviewer_file]
        if not reviewer_frames:
            if what == "hung" and stack.endswith("  ...\n"):
                return ("<deep>", where), f"test hung in {where} (deep recursion)"
            continue
        test = next((frame for frame in reviewer_frames if frame[2].startswith("test")), None)
        _, reviewer_line, reviewer_function = test or reviewer_frames[-1]
        key = (reviewer_function, reviewer_line, where)
        if reviewer_function == "<module>":
            if function == "<module>":
                return key, f"import of {path} {what} in {where}"
            return key, f"collection of the tests {what} in {where}"
        return (
            key,
            f"test {reviewer_function} {what} in {where}" if test else f"test {what} in {where}",
        )
    return None


def _review_script_input_error(
    source: bytes, line: bytes, error_text: str, *, same_file_import: bool
) -> bool:
    exception = error_text.partition(":")[0]
    if exception in {"SystemExit", "EOFError"} or (
        exception == "OSError" and "reading from stdin while output is captured" in error_text
    ):
        return same_file_import and bool(_REVIEW_SCRIPT_SOURCE.search(source))
    return exception in {"IndexError", "ValueError"} and bool(_REVIEW_SCRIPT_INPUT.search(line))


def _missing_review_import(error_text: str, local_names: set[str]) -> tuple[str | None, str]:
    match = re.fullmatch(r"ModuleNotFoundError: No module named '([^'\n]+)'", error_text)
    if match is None:
        return None, error_text
    name = match[1]
    root = name.partition(".")[0]
    if root in sys.stdlib_module_names and all(part.isidentifier() for part in name.split(".")):
        # The sandbox's Python lacks a standard module (e.g. _sqlite3 under WASI): the code
        # cannot be tested here, which is not the executor's doing.
        return f"{name} (a standard module)", error_text
    if (
        all(part.isidentifier() for part in name.split("."))
        and root not in sys.stdlib_module_names
        and root not in local_names
    ):
        if root in _COMMON_PYPI_IMPORTS:
            return name, error_text
        return None, (
            f"your code imports {name}, which is not in the workspace "
            "and is not an installable package known here"
        )
    return None, error_text


@dataclass
class _ReviewReport:
    counts: dict[str, int]
    failing: list[str]
    executor_packages: set[str]
    collection_setup_error: str | None
    executor_setup_error: str | None
    script_import_error: str | None
    review_cannot_spawn: str | None
    verified: bool


def _summary_matches(stdout: str, counts: dict[str, int]) -> bool:
    categories = {
        "passed": "passed",
        "failed": "failed",
        "error": "errors",
        "errors": "errors",
        "skipped": "skipped",
        "xfailed": "skipped",
        "xpassed": "passed",
    }
    summaries = []
    for line in stdout.splitlines():
        match = re.fullmatch(
            r"(.*?) in [0-9]+(?:\.[0-9]+)?s(?: \(\d+:\d+:\d+\))?", line.strip(" =")
        )
        if not match:
            continue
        summary = dict.fromkeys(counts, 0)
        fields = match[1].split(", ")
        if fields != ["no tests ran"]:
            recognized = False
            for field in fields:
                item = re.fullmatch(r"([0-9]{1,9}) ([a-z]+(?: [a-z]+)*)", field)
                if not item:
                    break
                label = item[2]
                if label in categories:
                    summary[categories[label]] += int(item[1])
                    recognized = True
                elif label in {"warning", "warnings", "deselected"}:
                    recognized = True
            else:
                if recognized:
                    summaries.append(summary)
            continue
        summaries.append(summary)
    return summaries == [counts]


def _review_issue_text(issue: ET.Element) -> str:
    return next(
        (
            line.removeprefix("E").strip()
            for line in reversed((issue.text or "").splitlines())
            if line.startswith("E ") and line[1:].strip()
        ),
        issue.get("message", "pytest error outside the test call"),
    )[:500]


def _review_spawn_error(
    frames: list[tuple[str, int, str]],
    workspace_frames: list[tuple[str, int, str]],
    reviewer_file: str,
    error: str,
    backend: str,
) -> bool:
    if not (
        frames
        and re.search(r"(?:^|/)python[0-9]+(?:\.[0-9]+|\.zip)/subprocess\.py$", frames[-1][0])
        and workspace_frames
        and workspace_frames[-1][0] == reviewer_file
    ):
        return False
    exception, _, message = error.partition(":")
    if exception == "NotImplementedError":
        return True
    if exception not in {"OSError", "PermissionError", "BlockingIOError"}:
        return False
    number = re.match(r"\s*\[Errno ([0-9]+)\]", message)
    if not number:
        return message.strip().lower() in {"not supported", "operation not supported"}
    if backend == "wasi":
        # WASI preview 1 ABI: EAGAIN, ENOSYS, ENOTSUP/EOPNOTSUPP, EPERM.
        outage_errnos = {6, 52, 58, 63}
    elif sys.platform == "linux":
        outage_errnos = {errno.EAGAIN, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}
    else:
        # Docker and WSL use Linux errno values even on macOS and Windows hosts.
        outage_errnos = {11, 38, 95, 1}
    return int(number[1]) in outage_errnos


def _read_review_report(
    workspace: Workspace,
    report: str,
    copied_files: set[str],
    local_names: set[str],
    reviewer_file: str,
    reviewer_tree: ast.Module,
    stdout: str,
    exit_code: int | None,
    *,
    timed_out: bool,
    backend: str = "bwrap",
    seal: tuple[bytes, list[str]] | None = None,
) -> _ReviewReport | None:
    try:
        data = workspace.read(report, limit=_REVIEW_REPORT_LIMIT + 1)
        if len(data) > _REVIEW_REPORT_LIMIT:
            return None
        content = data.decode("utf-8")
        if "<!DOCTYPE" in content or "\x00" in content:
            return None
        root = ET.fromstring(content)
    except (OSError, PathEscapeError, UnicodeError, ET.ParseError):
        return None
    seal_verified = True
    if seal is not None:
        key, signatures = seal
        expected = hmac.new(key, f"{exit_code}\n".encode() + data, hashlib.sha256).hexdigest()
        seal_verified = (
            exit_code is not None
            and len(signatures) == 1
            and re.fullmatch(r"[a-f0-9]{64}", signatures[0]) is not None
            and hmac.compare_digest(signatures[0], expected)
        )
    if root.tag != "testsuites":
        return None
    suites = root.findall("testsuite")
    if len(suites) != 1:
        return None
    [suite] = suites
    counts = dict.fromkeys(("passed", "failed", "errors", "skipped"), 0)
    failing: list[str] = []
    missing_packages: set[str] = set()
    all_issues_need_packages = True
    declared_names = review_test_names(reviewer_tree)
    collection_errors = 0
    matching_name = False
    all_cases_in_module = True
    collection_setup_error = None
    executor_setup_error = None
    script_import_error = None
    review_cannot_spawn = None
    previous_failure: tuple[str, str] | None = None
    for case in suite.iterfind("testcase"):
        name = case.get("name", "")
        group = case.get("classname", "")
        error = case.find("error")
        failure = case.find("failure")
        teardown_error = error is not None and error.get("message", "").startswith(
            "failed on teardown"
        )
        if teardown_error:
            counts["errors"] += 1
        if error is not None and not teardown_error:
            status = "errors"
            issue = error
        elif failure is not None:
            status = "failed"
            issue = failure
        elif case.find("skipped") is not None:
            status = "skipped"
            issue = None
        else:
            status = "passed"
            issue = None
        # Pytest emits a second testcase for teardown when the call already failed.
        separate_teardown = (
            teardown_error and status == "passed" and previous_failure == (group, name)
        )
        if not separate_teardown:
            counts[status] += 1
        previous_failure = (group, name) if status == "failed" else None
        collection_error = error is not None and error.get("message") == "collection failure"
        if collection_error and not group and name == "test_review":
            collection_errors += 1
        else:
            case_file = case.get("file")
            in_module = (
                case_file.removeprefix(f"{MOUNT_POINT}/").removeprefix("./")
                in {reviewer_file, "test_review.py"}
                if case_file
                else group == "test_review" or group.startswith("test_review.")
            )
            all_cases_in_module &= in_module
            matching_name |= name.partition("[")[0] in declared_names
        setup_error = error is not None and error.get("message", "").startswith(
            "failed on setup with "
        )
        if teardown_error:
            all_issues_need_packages = False
        if error is not None and collection_setup_error is None:
            collection_setup_error = _review_issue_text(error)
        if issue is None:
            continue
        error_text = _review_issue_text(issue)
        frames = _review_trace_frames(issue.text or "")
        workspace_frames = [frame for frame in frames if not frame[0].startswith(("/", "<", ".."))]
        if issue is failure and _review_spawn_error(
            frames, workspace_frames, reviewer_file, error_text, backend
        ):
            if review_cannot_spawn is None:
                review_cannot_spawn = error_text
            all_issues_need_packages = False
            continue
        missing = None
        if (
            (collection_error or setup_error or failure is not None)
            and workspace_frames
            and workspace_frames[-1][0] in copied_files
        ):
            # The innermost workspace frame owns the error even if a package raised it.
            path, lineno, function = workspace_frames[-1]
            same_file_import = (collection_error and not function) or any(
                file == path and name == "<module>" for file, _, name in workspace_frames
            )
            importing = collection_error or any(
                file in copied_files and function == "<module>"
                for file, _, function in workspace_frames
            )
            ran_as_script = any(
                file == "<frozen runpy>" or posixpath.basename(file) == "runpy.py"
                for file, _, _ in frames
            )
            with suppress(OSError, PathEscapeError):
                source = workspace.read(path)
                lines = source.splitlines()
                if 1 <= lineno <= len(lines):
                    if (
                        importing
                        and not ran_as_script
                        and _review_script_input_error(
                            source, lines[lineno - 1], error_text, same_file_import=same_file_import
                        )
                    ):
                        if script_import_error is None:
                            script_import_error = f"{path}: {error_text}"[:500]
                        # Keep the pytest count for verification and omit the executor failure.
                        all_issues_need_packages = False
                        continue
                    if collection_error or setup_error:
                        missing, feedback = _missing_review_import(error_text, local_names)
                        if missing is None and executor_setup_error is None:
                            executor_setup_error = feedback
        if failure is not None and len(failing) < 20:
            failing.append((f"{group}::{name}" if group else name)[:250])
        if missing is None:
            all_issues_need_packages = False
        else:
            missing_packages.add(missing)
    names_match = (
        collection_errors == 1 and sum(counts.values()) == 1 and exit_code == 2
        if collection_errors
        else all_cases_in_module and (matching_name or not any(counts.values()))
    )
    return _ReviewReport(
        counts,
        failing,
        missing_packages if all_issues_need_packages else set(),
        collection_setup_error,
        executor_setup_error,
        script_import_error,
        review_cannot_spawn,
        # A timeout can interrupt the terminal summary after pytest writes its XML report.
        seal_verified and names_match and (timed_out or _summary_matches(stdout, counts)),
    )


def _sweep_review_copies(root: Path) -> None:
    cutoff = time.time() - 3_600
    for path in root.glob(f"{_REVIEW_COPY_PREFIX}*"):
        with suppress(OSError):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)


def _run_review_tests(
    sandbox: Sandbox,
    subtask: Subtask,
    workspace: Workspace,
    module: str,
    _attempt: int,
    cover: Callable[[float], None] = lambda _: None,
) -> ReviewTestRun:
    cover(30)
    reviewer_tree = ast.parse(module)
    generated_modules = review_test_modules.get()
    generated_bytes = sum(len(item.source.encode()) for item in generated_modules)
    skipped = 0
    skipped_names: list[str] = []

    def skip(path: str) -> None:
        nonlocal skipped
        skipped += 1
        if len(skipped_names) < 5:
            skipped_names.append(path)

    def over_quota(entries: int, size: int) -> ReviewTestRun:
        message = (
            f"The workspace is too large for the reviewer's test run "
            f"(at least {entries} entries, {size} bytes; sandbox quota: "
            f"{limits.workspace_files} entries, {limits.workspace_bytes} bytes)."
        )
        return ReviewTestRun(
            ran=False,
            reason_not_run=message,
            copy_over_quota=message,
            skipped_files=skipped,
            skipped_names=skipped_names,
        )

    estimated = 0
    try:
        if problem := sandbox.unavailable():
            raise SandboxUnavailable(problem)
        root = workspace.root.parent
        _sweep_review_copies(root)
        paths = []
        directories: list[str] = []
        for path in workspace.iter_files(on_skip=skip, on_directory=directories.append):
            if not is_work_file(path):
                continue
            try:
                estimated += workspace.size(path)
            except (FileNotFoundError, PermissionError, PathEscapeError):
                skip(path)
                continue
            paths.append(path)
        directories = [path for path in directories if is_work_file(path + "/entry")]
        entries = len(directories)
        base_limits = sandbox.limits
        # A copy of the initial files fits even if they already exceed the configured quota.
        limits = replace(
            base_limits,
            workspace_files=max(base_limits.workspace_files, entries + len(paths)),
            workspace_bytes=max(base_limits.workspace_bytes, estimated),
        )

        def copy_seconds(remaining: int) -> float:
            return 30 + estimated / 10_000_000 + 0.05 * remaining

        paths.sort()
        cover(copy_seconds(len(paths) + entries))
        with TemporaryDirectory(
            prefix=_REVIEW_COPY_PREFIX, dir=root, ignore_cleanup_errors=True
        ) as directory:
            location = Path(directory)
            copy = Workspace(location.parent, location.name)
            for index, path in enumerate(directories):
                if index and index % 500 == 0:
                    cover(copy_seconds(len(paths) + entries - index))
                copy.mkdir(path)
            copied_files: set[str] = set()
            local_names = {PurePosixPath(path).name for path in directories}
            size = 0
            for index, path in enumerate(paths):
                if index and index % 500 == 0:
                    cover(copy_seconds(len(paths) - index))
                next_entries = entries + 1
                try:
                    next_size = size + workspace.size(path)
                    if next_entries > limits.workspace_files or next_size > limits.workspace_bytes:
                        return over_quota(next_entries, next_size)
                    executable = workspace.is_executable(path)
                    data = workspace.read(path, limit=limits.workspace_bytes - size + 1)
                except (FileNotFoundError, PermissionError, PathEscapeError):
                    skip(path)
                    continue
                next_size = size + len(data)
                if next_size > limits.workspace_bytes:
                    return over_quota(next_entries, next_size)
                copy.write(path, data, executable=executable)
                entries, size = next_entries, next_size
                copied_files.add(path)
                if path.endswith(".py"):
                    local_names.add(PurePosixPath(path).stem)
            for item in generated_modules:
                path = f"{item.name}.py"
                copy.write(path, item.source)
                copied_files.add(path)
                local_names.add(item.name)
            review_dir = f".desman-review-{secrets.token_hex(16)}"
            copy.mkdir(review_dir)
            file = f"{review_dir}/test_review.py"
            ini = f"{review_dir}/pytest.ini"
            runner = f"{review_dir}/{_REVIEW_RUNNER}"
            report = f"{review_dir}/{secrets.token_hex(16)}.xml"
            config = (
                "[pytest]\npythonpath = ..\npython_files = test_*.py *_test.py\n"
                "python_classes = Test*\npython_functions = test*\n"
                f"addopts = --junitxml={report}\n"
            )
            copy.write(file, module)
            copy.write(ini, config)
            cover(REVIEW_TEST_TIMEOUT)
            runner_source = _review_runner()
            copy.write(runner, runner_source)
            review_limits = replace(
                limits,
                # A faulthandler traceback lists its innermost frames before pytest's stack.
                stderr_chars=max(limits.stderr_chars, 128_000),
                # The retained tail contains the session summary and seal.
                stdout_chars=max(limits.stdout_chars, 128_000),
                workspace_files=limits.workspace_files + 5 + len(generated_modules),
                workspace_bytes=limits.workspace_bytes
                + generated_bytes
                + len(module.encode())
                + len(config)
                + len(runner_source)
                + _REVIEW_REPORT_LIMIT,
            )
            # python3 is the interpreter name supplied by every Sandbox backend.
            nonce = secrets.token_bytes(32)
            outcome = sandbox.run(
                [
                    "python3",
                    "-I",
                    "-B",
                    runner,
                    "-c",
                    ini,
                    "--rootdir",
                    review_dir,
                    "--noconftest",
                    # Keep function names in the JUnit trace, including its innermost frame.
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                    "-q",
                    file,
                ],
                copy.root,
                stdin=nonce.hex() + "\n",
                timeout=REVIEW_TEST_TIMEOUT,
                limits=review_limits,
            )
            signatures = []
            output_lines = []
            for line in outcome.stdout.splitlines(keepends=True):
                if line.startswith(_REVIEW_SEAL_PREFIX):
                    signatures.append(line[len(_REVIEW_SEAL_PREFIX) :].rstrip("\r\n"))
                else:
                    output_lines.append(line)
            stdout = "".join(output_lines)
            output = f"{stdout}\n{outcome.stderr}"
            hang = (
                _review_hang(outcome.stderr, copy.root, copied_files, file)
                if outcome.timed_out
                else _review_crash(output, copy.root, copied_files, file)
                if outcome.exit_code != 0
                else None
            )
            parsed = _read_review_report(
                copy,
                report,
                copied_files,
                local_names,
                file,
                reviewer_tree,
                stdout,
                outcome.exit_code,
                timed_out=outcome.timed_out,
                backend=sandbox.backend,
                seal=(nonce, signatures),
            )
    except SandboxUnavailable as error:
        return ReviewTestRun(
            ran=False,
            reason_not_run=str(error)[:1_000],
            sandbox_unavailable=True,
            skipped_files=skipped,
            skipped_names=skipped_names,
        )
    except OSError as error:
        if error.errno not in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}:
            raise
        reason = f"disk space too low: {error.strerror or error}"
        minimum = estimated + generated_bytes + len(module.encode()) + _REVIEW_REPORT_LIMIT
        with suppress(OSError):
            # Cleanup may have freed space. Require an increase from the post-cleanup reading
            # before paying for another review, even if the size estimate already fits.
            minimum = max(minimum, shutil.disk_usage(workspace.root.parent).free + 1)
        return ReviewTestRun(
            ran=False,
            reason_not_run=reason,
            stopped=reason,
            disk_low=True,
            disk_free_minimum=minimum,
            skipped_files=skipped,
            skipped_names=skipped_names,
        )
    counts = parsed.counts if parsed else {}
    missing_packages = parsed.executor_packages if parsed and parsed.verified else set()
    if missing_packages and not (
        outcome.timed_out or outcome.stopped or outcome.workspace_full or outcome.disk_low
    ):
        packages = sorted(missing_packages)[:20]
        return ReviewTestRun(
            ran=False,
            missing_packages=packages,
            reason_not_run="; ".join(
                f"needs package {name}, not installed in the sandbox" for name in packages
            )[:1_000],
            skipped_files=skipped,
            skipped_names=skipped_names,
        )
    stderr = re.sub(
        r'\A(?:(?:  File "|Thread |Current thread )[^\n]*(?:\n|$))+',
        "",
        _REVIEW_DUMP.sub("", outcome.stderr),
    )
    tail = "\n".join(
        part for part in (stdout, stderr, outcome.stopped, outcome.workspace_full) if part
    )[-4_000:]
    if outcome.timed_out:
        for dump in reversed(_REVIEW_DUMP.findall(outcome.stderr)):
            if _review_dump_complete(dump):
                dump = dump.rstrip()[:2_000]
                tail = "\n".join(filter(None, (tail, dump)))[-4_000:]
                break
    return ReviewTestRun(
        ran=True,
        exit_code=outcome.exit_code,
        passed=counts.get("passed", 0),
        failed=counts.get("failed", 0),
        errors=counts.get("errors", 0),
        skipped=counts.get("skipped", 0),
        report_missing=parsed is None,
        report_unverified=parsed is None or not parsed.verified,
        collection_setup_error=parsed.collection_setup_error if parsed else None,
        executor_setup_error=parsed.executor_setup_error if parsed else None,
        script_import_error=parsed.script_import_error if parsed else None,
        review_cannot_spawn=parsed.review_cannot_spawn if parsed else None,
        failing=parsed.failing if parsed else [],
        tail=tail,
        timed_out=outcome.timed_out,
        hang=hang,
        workspace_full=outcome.workspace_full,
        stopped=outcome.stopped,
        disk_low=outcome.disk_low,
        disk_free_minimum=outcome.disk_free_minimum,
        skipped_files=skipped,
        skipped_names=skipped_names,
    )


def _review_test_context(store: Store, subtask: Subtask) -> dict[str, Any]:
    goal, is_final = store.subtask_goal(subtask)
    previous = last_review_tests(store, subtask.id)
    if previous is not None:
        previous.pop("artifact_digest", None)
        previous.pop("disk_free_minimum", None)
        source = previous.get("source")
        if isinstance(source, str) and len(source) > 8_000:
            marker = "\n[truncated]"
            previous["source"] = source[: 8_000 - len(marker)] + marker
        tail = previous.pop("tail", None)
        if isinstance(tail, str):
            previous["program_output_untrusted"] = tail[-1_000:]
    return {
        **({} if is_final else {"task_goal": goal}),
        "previous_review_tests": previous,
    }


def coordinator(
    store: Store,
    models: Models,
    access: Access,
    config: Config,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    http: httpx.Client | None = None,
    watch: Callable[[], None] | None = None,
    network: Crew | None = None,
    sandbox: Sandbox | None = None,
    document_reader: Web | None = None,
    load: Callable[[], Config] | None = None,
    read_tuning: Callable[[], Tuning] | None = None,
    self_changes: SelfChanges | None = None,
) -> Coordinator:
    http = client() if http is None else http
    # The person's own work only: never a job's (`network`). Their nodes are read fresh, and
    # only while personalisation is on (turned off mid-run: no longer given).
    tree = knowledge.reader(lambda: task_tree(store.conn, _personalize()))
    sandbox = sandbox if sandbox is not None else Sandbox()
    _sweep_review_copies(workspace_root_for(store.conn))
    registry = builtin_registry(
        sandbox,
        web=document_reader if document_reader is not None else web(config, store, http, load=load),
        # Without the person's token: see `core.tools.suggest_model_tool`.
        models=lambda ref: hub.inspect(ref, http),
        knowledge=tree,
    )
    # The extensions installed now (SC.4); the policy gives them to the person's executor only.
    for tool in extensions.tools(store.conn, sandbox):
        with suppress(ValueError):  # one the registry refuses never stops the run
            registry.register(tool)
    return _coordinator(
        store,
        models,
        access=access,
        tools=registry,
        review_tests=ReviewTestRunner(
            functools.partial(_run_review_tests, sandbox), sandbox.unavailable
        ),
        self_changes=self_changes or selfcode.self_changes(sandbox),
        knowledge=tree,
        lease_seconds=lease_seconds,
        watch=watch,
        tuning=config.tuning,
        read_tuning=read_tuning,
        network=network,
    )


def network_executor_access(policy: Policy, config: Config, load: Callable[[], Config]) -> Access:
    return Access(
        policy,
        Role.NETWORK_EXECUTOR,
        read_policy=default_policy,
        read_switches=_live_switches(config, load),
    )


def network_crew(
    store: Store,
    config: Config,
    load: Callable[[], Config],
    *,
    given: Models | None = None,
    access: Access | None = None,
    cache: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> Crew | None:
    """Who works jobs from desman-global in this worker (ROADMAP G.6b): the models of the
    providers lent (`net.node.capabilities`), each within its day's quota (`jobs.Quota`, the
    config read at every call), tools by the `network_*` roles within the person's switches.
    None while desman-global is off or nothing usable is lent: the worker takes no jobs then
    (a change later counts from the worker's next start). `given`: these models instead (a
    fake: its scripts count every call)."""
    if net.registry(config) is None:
        return None
    lent = {c.provider for c in capabilities(config) if c.provider != protocol.SEARCH_PROVIDER}
    if not lent:
        return None
    lent_models = given
    if lent_models is None:
        now = clock or (lambda: datetime.now(UTC))
        try:
            lent_models = models(
                config,
                store.conn,
                cache=cache,
                clock=clock,
                only=lent,
                # Workers poll the registry between calls. Leave room for pacing and backoff
                # within the shortest remaining lease that the registry client won't extend.
                timeout_cap=EXTEND_WHEN.total_seconds() - WAITS_PER_CALL,
                wrap=lambda llm, choice: jobs.Quota(llm, store.conn, choice.provider.id, load, now),
            )
        except router.NoProvider:
            return None
    crew_models = lent_models
    reviewer = crew_models.for_(calls.Role.REVIEWER)
    executor = llm_executor(
        crew_models.llm,
        crew_models.other,
        by_kind=crew_models.kinds,
        clock=store.clock,
        format_final=False,
        code_rounds=MAX_TOOL_ROUNDS,  # lent models share their owners' quotas
        tz=UTC,  # another node rechecks: one date for both, wherever they are
    )
    policy = access.policy if access is not None else _checked_policy()
    return Crew(
        jobs.executor(store.conn, executor, clock=store.clock),
        jobs.reviewer(
            store.conn,
            llm_reviewer(
                reviewer, evidence=functools.partial(evidence, store), clock=store.clock, tz=UTC
            ),
            llm_reviewer(reviewer, clock=store.clock, tz=UTC, result_from_other_node=True),
            clock=store.clock,
        ),
        access if access is not None else network_executor_access(policy, config, load),
        cluster_access=Access(
            policy,
            Role.NETWORK_CLUSTER_EXECUTOR,
            read_policy=default_policy,
            read_switches=_live_switches(config, load),
        ),
        strategies=functools.partial(strategy_for, other_model=crew_models.other is not None),
        providers=crew_models.labels,
        planner=crew_models.for_(calls.Role.NETWORK_PLANNER),
        step_seconds=crew_models.step_seconds,
    )


def summarizer(
    store: Store, models: Models, tuning: Tuning | None = None, *, master_check: bool = False
) -> Coordinator:
    """The operator for a summary of a chat session (`desman.compaction`): an ordinary run, but
    its executor has no tools at all, whatever the permissions. What it reads is a conversation,
    and nothing written in it can make the work act. The benchmark (`desman.bench`) runs on it
    too, with the tuning it evaluates."""
    return _coordinator(
        store, models, access=None, tools=Registry(), tuning=tuning, master_check=master_check
    )


NO_MASTER = (
    "no model qualified for a master module is ready: add a key of a provider whose model the "
    "catalog marks or the operator admitted, or name a local model with "
    "`desman tuning --model master=...`; then "
    "retry the subtask (a worker or the page sees a new key once it restarts)"
)
"""Why a master subtask waits for the person when nobody can be its master (audit, English)."""


def free_modules(models: Models, store: Store, work: Work) -> list[str] | None:
    """The executor's models a master's parts could go to now (MB.5): not one a master may be, not
    waiting out a limit, not working on another subtask. None: unknown (a fake).
    shortcut: models, not worker processes (none are registered); count those once they are."""
    with calls.for_(calls.Purpose(calls.Role.EXECUTOR, task_id=work.subtask.task_id)):
        labels: list[str] = []
        for llm in (models.llm, *(main for main, _ in models.kinds.values())):
            chain = llm.current() if isinstance(llm, Scoped) else llm
            choices = getattr(chain, "choices", None)
            if choices is None:
                return None
            labels += [c.label for c in choices]
    # whichever of the master-qualified models serves the master, none of them is a module's
    status = models.master_status()
    taken = {status.choice.label} if status.choice else set()
    if status.models:
        chain = status.models[0]
        chain = chain.current() if isinstance(chain, Scoped) else chain
        taken.update(c.label for c in getattr(chain, "choices", ()))
    taken.update(
        row[0]
        for row in store.conn.execute(
            "SELECT scope FROM rate_buckets WHERE blocked_until > ? UNION "
            "SELECT m.provider || '/' || m.model FROM subtasks s "
            "JOIN model_calls m ON m.subtask_id = s.id "
            "WHERE s.status = 'running' AND s.id != ?",
            (db.to_iso(store.clock()), work.subtask.id),
        )
    )
    return [label for label in dict.fromkeys(labels) if label not in taken]


def _translated(call: Callable[..., Any], translator: LLM) -> Callable[..., Any]:
    """`call` (an executor or a reviewer), with a bad reply handed to `translator` before it
    fails (ADR 0031)."""

    def translated(*args: Any, **kwargs: Any) -> Any:
        with translating(translator):
            return call(*args, **kwargs)

    return translated


def _executor(
    models: Models,
    store: Store,
    read_tuning: Callable[[], Tuning] = Tuning,
    *,
    master_check: bool = False,
) -> Executor:
    def execute(work: Work) -> Outcome:
        if work.subtask.master and models.choice is not None and models.current_master() is None:
            # Never worked by a model that was not qualified for it (ADR 0015, decision 2).
            return Failure(kind=FailureKind.PERMANENT, reason=NO_MASTER)
        main, other = models.executor(work.subtask.kind, work.subtask.master)
        if work.context.strategy is Strategy.OTHER_MODEL and other is not None:
            # Holds may remove the alternate after the retry strategy was selected.
            available = getattr(other, "choices", None)
            if available is not None and len(available) <= 1:
                store.note(
                    work.subtask.id,
                    Actor.EXECUTOR,
                    "strategy_fallback",
                    {"from": "other_model", "to": "rephrase", "reason": "no other module"},
                )
                other = None  # The executor already rephrases when no alternate exists.
        tuning = read_tuning()
        return llm_executor(
            main,
            other,
            clock=store.clock,
            master_rounds=tuned(tuning, "master_rounds"),
            code_rounds=tuned(tuning, "code_rounds"),
            allow_delegation=not master_check,
            free_modules=functools.partial(free_modules, models, store),
        )(work)

    return execute


def _coordinator(
    store: Store,
    models: Models,
    *,
    access: Access | None,
    tools: Registry,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    watch: Callable[[], None] | None = None,
    tuning: Tuning | None = None,
    network: Crew | None = None,
    knowledge: Knowledge | None = None,
    read_tuning: Callable[[], Tuning] | None = None,
    master_check: bool = False,
    review_tests: ReviewTests | None = None,
    self_changes: SelfChanges | None = None,
) -> Coordinator:
    tuning = tuning or Tuning()
    guard(store)
    # A step may not outlast what holds the subtask while it waits: a slow local model gets a
    # longer lease and review reservation (each only as long as needed, since a longer one
    # delays taking over the work of a run that died elsewhere).
    reviewer = models.for_(calls.Role.REVIEWER)
    translator = models.for_(calls.Role.DECOMPOSER)  # the cheap lineup (ADR 0031)
    return Coordinator(
        store,
        _translated(
            _executor(models, store, read_tuning or (lambda: tuning), master_check=master_check),
            translator,
        ),
        _translated(
            llm_reviewer(
                reviewer,
                evidence=lambda subtask: evidence(
                    store, subtask, evidence_budget(reviewer, subtask), knowledge=knowledge
                ),
                dependencies=store.dependency_results,
                was_decomposed=store.was_decomposed,
                test_context=functools.partial(_review_test_context, store)
                if review_tests
                else None,
                quote_evidence=functools.partial(
                    quote_sources,
                    store,
                    knowledge=knowledge,
                    context_budget_tokens=tuned(tuning, "context_tokens"),
                ),
                clock=store.clock,
            ),
            translator,
        ),
        owner=current_owner(),
        lease_seconds=max(lease_seconds, models.step_seconds),
        review_seconds=max(DEFAULT_REVIEW_SECONDS, models.step_seconds),
        abandoned=owner_is_gone,  # a run killed on this machine is taken over at once
        # Without another provider, "other model" attempts are rephrased instead (and audited so).
        strategies=functools.partial(strategy_for, other_model=models.other is not None),
        providers=models.labels,
        decomposer=None
        if master_check
        else decomposer(
            models.for_(calls.Role.DECOMPOSER), limit=tuned(tuning, "max_parts"), clock=store.clock
        ),
        context_budget_tokens=tuned(tuning, "context_tokens"),
        access=access,
        tools=tools,
        watch=watch,
        gate=functools.partial(guard, store),  # a running worker stops at a later change too
        network=network,
        knowledge=knowledge,
        review_tests=review_tests,
        self_changes=self_changes,
    )
