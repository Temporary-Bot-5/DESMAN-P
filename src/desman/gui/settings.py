"""Read-only settings data and translation of human fields into existing command bodies."""

from __future__ import annotations

import sqlite3
import time
from threading import Lock
from typing import Any

import click
import httpx

from desman import (
    commands,
    config_cli,
    global_cli,
    i18n,
    protected_cli,
    providers,
    runs,
    tuning_cli,
    uninstall_cli,
    wizard,
)
from desman.config import TUNING_BOUNDS, Config, Tuning
from desman.core import protected
from desman.core.nodes import PersonalNodes
from desman.core.profile import Profile
from desman.gui.front import WebFront
from desman.i18n import t
from desman.llm.openai_compat import key_id
from desman.net.operator import has_key as has_operator_key
from desman.settings_actions import (
    Behaviour,
    Diagnostics,
    General,
    InterfaceChoice,
    Keys,
    Limits,
    Models,
    Network,
    Node,
    Operator,
    Permission,
    Personalize,
    Protected,
    Roles,
    Setting,
    Uninstall,
    Wizard,
)


def data(conn: sqlite3.Connection | None, config: Config, front: WebFront) -> dict[str, Any]:
    """Only explicit public fields leave the server; never serialize Config or APIKey."""
    provider_rows = []
    for p in providers.PROVIDERS + providers.SERVICES:
        provider_rows.append(
            {
                "id": p.id,
                "name": p.name,
                "url": p.url,
                "terms_url": p.terms.url if p.terms else None,
                "lending_text": providers.verdict_text(p.terms.lending) if p.terms else None,
                "ready": p.is_ready(config),
                "keyed": p.key_env is not None,
                "keys": [
                    {
                        "fingerprint": key_id(k.value),
                        "label": providers.label(k.label),
                        "mask": providers.mask(k.value),
                    }
                    for k in config.keys(p.key_env or "")
                ],
                "settings": [
                    {
                        "name": s.env,
                        "label": wizard.provider_setting_label(s),
                        "value": p.setting(config, s.env),
                    }
                    for s in p.settings
                ],
                "lendable": providers.can_donate(p, lend_cloud=config.network.lend_cloud),
                "lending_label": (
                    t("{name} (not lent: cloud lending off)", name=p.name)
                    if not config.network.lend_cloud
                    and not providers.can_donate(p)
                    and providers.can_donate(p, lend_cloud=True)
                    and p.id in config.network.donated
                    else p.name
                ),
            }
        )
    with front.condition:
        outcome = dict(front.settings_outcome) if front.settings_outcome else None
    # changes() can record an initial release approval; HTTP snapshots must never do that.
    try:
        changes = protected._state(conn, protected.here())[1] if conn is not None else []
        protection = {"blocked": bool(changes), "lines": protected_cli.change_lines(changes)}
    except protected.ProtectedError as e:
        protection = {
            "blocked": True,
            "lines": [t("Cannot check the protected files: {error}", error=e)],
        }
    network = global_cli.status(config, conn=conn)
    app = uninstall_cli.installed_app()
    return {
        "uninstall": {
            "available": app is not None,
            "lines": uninstall_cli.plan(app, False, docker_unavailable=False)
            if app is not None
            else [],
            "purge_lines": uninstall_cli.plan(app, True, docker_unavailable=False)
            if app is not None
            else [],
        },
        "general": {
            "language": config.language,
            "interface": config.interface,
            "interfaces": [
                {"value": mode, "label": label}
                for mode, label in config_cli.interface_labels().items()
            ],
            "languages": [
                {"value": code, "label": cat.name} for code, cat in i18n.CATALOGS.items()
            ],
        },
        "providers": provider_rows,
        "roles": tuning_cli.role_rows(config),
        "permissions": [
            {"name": n, "label": label, "on": getattr(config.permissions, n)}
            for n, label in wizard.permission_labels().items()
        ],
        "diagnostics": config.diagnostics,
        "personalize": {
            "on": config.personalize,
            "consent": wizard.personalize_consent(),
            "notes": [{"id": n.id, "text": n.text} for n in Profile(conn).notes()]
            if conn is not None and config.personalize
            else [],
            # The person's own nodes (K.4): shown whatever the setting, they are the person's.
            "nodes": [
                {"path": n.path, "about": n.about, "untrusted": n.untrusted}
                for n in PersonalNodes(conn).nodes()
            ]
            if conn is not None
            else [],
        },
        "behaviour": {
            "values": config.behaviour.model_dump(),
            "labels": wizard.behaviour_labels(),
            "choices": {
                part: [{"value": v or "auto", "label": label} for v, label in opts.items()]
                for part, opts in wizard.behaviour_values().items()
            },
        },
        "limits": [
            {
                "name": n,
                "label": tuning_cli.labels()[n],
                "value": getattr(config.tuning, n),
                "min": bounds[0],
                "max": bounds[1],
                "default": runs.tuned(Tuning(), n),
            }
            for n, bounds in TUNING_BOUNDS.items()
        ],
        "operator_key": has_operator_key(),
        "network": {
            **network.as_json(),
            "lead_label": t("Lead clusters"),
            "cloud_label": t("Lend my free cloud keys to desman-global"),
            "cloud_warnings": global_cli.cloud_warnings(),
            "terms_word": t("Terms"),
            "lending_word": t("Lending"),
            "cluster_text": global_cli.cluster_text(network.cluster),
            "default_quota": global_cli.DEFAULT_DONATION.model_dump(),
        },
        "protected": protection,
        "result": outcome,
    }


def command(change: Setting, config: Config) -> tuple[commands.Entry, commands.Args]:
    """Resolve fingerprints against current config, so stale indexes cannot remove another key."""
    name: str
    args: dict[str, Any]
    if isinstance(change, General):
        name, args = "language", {"code": change.language}
    elif isinstance(change, InterfaceChoice):
        name, args = "interface", {"mode": change.mode}
    elif isinstance(change, Uninstall):
        name, args = "uninstall", {"purge": change.purge}
    elif isinstance(change, Wizard):
        name, args = "config", {}
    elif isinstance(change, Keys):
        name, args = f"keys {change.operation}", {"provider": change.provider}
        if change.operation == "add":
            args["label"] = change.label
        elif change.operation == "remove":
            p = providers.find(change.provider)
            number = next(
                (
                    i
                    for i, k in enumerate(config.keys(p.key_env or ""), 1)
                    if key_id(k.value) == change.key
                ),
                None,
            )
            if number is None:
                raise click.ClickException(t("Please check your answer and try again."))
            args["number"] = number
    elif isinstance(change, Permission):
        name, args = "permissions", {"grant" if change.on else "revoke": [change.name]}
    elif isinstance(change, Diagnostics):
        name, args = "diagnostics", {"action": "on" if change.on else "off"}
    elif isinstance(change, Personalize):
        name, args = "personalize", {"on": change.on}
    elif isinstance(change, Behaviour):
        name, args = "behaviour", change.model_dump(exclude={"section"})
    elif isinstance(change, Node):
        name, args = f"nodes {change.operation}", {"path": change.path}
        if change.operation == "add":
            args.update(about=change.about, text=change.text)
    elif isinstance(change, Limits):
        name, args = "tuning", {change.name: change.value}
    elif isinstance(change, Models):
        name, args = f"models {change.operation}", {"model": change.model}
        if change.operation == "add":
            args["server"] = change.server
    elif isinstance(change, Network):
        name, args = f"global {change.operation}", {}
        if change.operation in ("lead", "cloud"):
            args["state"] = change.state
        if change.operation == "join":
            args["registry"] = change.registry
        if change.provider:
            args["provider"] = change.provider
        if change.operation in ("donate", "quota"):
            args.update(calls=change.calls, tokens=change.tokens)
    elif isinstance(change, Operator):
        name, args = f"operator {change.operation}", change.args
    elif isinstance(change, Protected):
        name, args = f"protected {change.operation}", {}
        if change.operation == "show":
            args["diff"] = True
    else:
        raise ValueError("not a catalog field")
    entry = commands.find(name)
    assert entry is not None
    return entry, commands.parse(entry, args, config)


def role_change(change: Roles, config: Config) -> tuning_cli.TuningChange:
    """Keep page key identities separate from label-sensitive CLI selectors."""
    fingerprints: dict[str, str | None]
    row = next(r for r in tuning_cli.role_rows(config) if r["role"] == change.role)
    if (
        change.model is not None
        and change.model
        not in [
            *row["candidate_models"],
            row["model"],
        ]
        and not listed_choice(config, change.model, change.key)
    ):
        raise click.ClickException(t("Invalid module choice."))
    if change.key is not None and change.key == row["key_fingerprint"]:
        # Like a CLI model edit, retain the independent saved key.
        fingerprints = {}
    else:
        fingerprints = {
            change.role: tuning_cli.resolved_key(config, change.role, change.model, change.key)
        }
    return tuning_cli.TuningChange(
        models={change.role: change.model or "auto"}, fingerprints=fingerprints
    )


def local_search(config: Config, query: str, *, search: bool = True) -> dict[str, Any]:
    """Read-only local/HF choices. External failures are ordinary translated status notes."""
    import httpx

    from desman import local_models
    from desman.llm import hub

    tags, reachable = local_models.installed(config)
    selected = providers.find("ollama").model(config)
    rows: list[dict[str, Any]] = [
        {
            "value": m.name,
            "label": m.name,
            "group": t("Downloaded"),
            "hint": hub.size_text(m.size),
            "downloaded": True,
            "selected": m.name == selected,
        }
        for m in tags
    ]
    notes = [] if reachable else [t("Ollama cannot be reached right now.")]
    if not search:
        return {
            "options": rows,
            "notes": notes,
            "reachable": reachable,
            "host": providers.find("ollama").setting(config, "OLLAMA_HOST"),
            "selected": selected,
        }
    try:
        with httpx.Client() as client:
            found = hub.search(
                providers.redact_keys(query, config)[0], client, local_models.token(config)
            )
        machine = hub.memory()
        for model in found:
            known = model.gguf()
            params = model.metadata.total if model.metadata else None
            if params:
                known = hub.Gguf(
                    hub.Ref(model.id, hub.DEFAULT_QUANT),
                    (),
                    int(params * 0.6),
                    False,
                    (hub.DEFAULT_QUANT,),
                )
            size = (
                f"{params / 1e9:.1f}B · "
                + t("Approximately {size} (Q4_K_M)", size=hub.size_text(known.size))
                if params and known
                else hub.size_text(known.size)
                if known
                else t("Size unknown")
            )
            fits = hub.fits(known, machine) if known else None
            hint = size + (
                " · " + (t("Fits in memory") if fits else t("Does not fit in memory"))
                if fits is not None
                else ""
            )
            if model.downloads is not None:
                hint += " · " + t("Downloads: {count}", count=model.downloads)
            rows.append(
                {
                    "value": model.id,
                    "label": model.id,
                    "group": "Hugging Face",
                    "hint": hint,
                    "downloaded": False,
                }
            )
    except (httpx.HTTPError, ValueError):
        notes.append(t("Hugging Face cannot be reached right now."))
    return {
        "options": rows,
        "notes": notes,
        "reachable": reachable,
        "host": providers.find("ollama").setting(config, "OLLAMA_HOST"),
        "selected": selected,
    }


_MODEL_CACHE: dict[tuple[str, str, str], tuple[float, tuple[str, ...], bool]] = {}
_MODEL_LOCK = Lock()


def source_models(
    config: Config, provider_id: str, fingerprint: str, *, client: httpx.Client | None = None
) -> dict[str, Any]:
    """Lazy read-only discovery. Cache public identifiers only, never a key or error body."""
    from desman.llm import catalog, check

    provider = providers.find(provider_id)
    if provider not in providers.CLOUD:
        raise ValueError("unknown source")
    key = next(
        (k.value for k in config.keys(provider.key_env or "") if key_id(k.value) == fingerprint),
        None,
    )
    if key is None or not provider.is_ready(config):
        raise ValueError("unknown source")
    identity = (provider.id, fingerprint, provider.endpoint(config))
    now = time.monotonic()
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(identity)
    failed = False
    if cached is not None and now - cached[0] < 600:
        ids, failed = cached[1], cached[2]
    else:
        try:
            if client is None:
                with httpx.Client() as connection:
                    response = check.models_response(config, provider, key, connection)
            else:
                response = check.models_response(config, provider, key, client)
            ids = check.chat_models(provider, check.listed_models(response))
        except (httpx.HTTPError, ValueError):
            ids = tuple(m.id for m in catalog.models_of(provider))
            failed = True
        with _MODEL_LOCK:
            if len(_MODEL_CACHE) >= 128:
                _MODEL_CACHE.clear()
            _MODEL_CACHE[identity] = (now, ids, failed)
    known = {m.id for m in catalog.models_of(provider)}
    return {
        "models": [{"value": f"{provider.id}/{m}", "label": m, "known": m in known} for m in ids],
        "note": t("Model listing unavailable; showing known models.") if failed else "",
    }


def listed_choice(config: Config, model: str, fingerprint: str | None) -> bool:
    """Accept a newly discovered cloud model only from its configured, recently listed key."""
    provider_id, _, name = model.partition("/")
    provider = next((p for p in providers.CLOUD if p.id == provider_id), None)
    if provider is None or fingerprint is None or not provider.is_ready(config):
        return False
    if not any(key_id(k.value) == fingerprint for k in config.keys(provider.key_env or "")):
        return False
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get((provider.id, fingerprint, provider.endpoint(config)))
    return (
        cached is not None
        and time.monotonic() - cached[0] < 600
        and not cached[2]
        and name in cached[1]
    )
