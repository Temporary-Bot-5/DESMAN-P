"""Config-independent contracts for human settings fields (also imported by registry UI)."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from desman.tuning_limits import LOCAL_TUNING_BOUNDS, PAGE_TUNING_BOUNDS, TUNING_BOUNDS


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


Provider = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$", min_length=1, max_length=40)]
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
Role = Literal[
    "planner", "reviewer", "decomposer", "text", "code", "analysis", "master", "interlocutor"
]


class InterfaceChoice(Fields):
    section: Literal["interface"]
    mode: Literal["terminal", "gui"]


class Uninstall(Fields):
    section: Literal["uninstall"]
    purge: bool


class General(Fields):
    section: Literal["general"]
    language: Literal["en", "ru", "zh", "es", "pt", "de", "fr", "ja", "ko", "pl", "tr", "uk", "hi"]


class Wizard(Fields):
    section: Literal["wizard"]


class Keys(Fields):
    section: Literal["keys"]
    operation: Literal["add", "remove", "check"]
    provider: Provider
    key: Fingerprint | None = None
    label: str = Field(default="", max_length=60)

    @model_validator(mode="after")
    def removal_key(self) -> "Keys":
        if (self.operation == "remove") != (self.key is not None):
            raise ValueError("only removal requires a fingerprint")
        return self


class ProviderSetting(Fields):
    section: Literal["provider"]
    provider: Provider
    setting: str = Field(pattern=r"^[A-Z0-9_]+$", max_length=80)
    value: str = Field(max_length=1000)


class Roles(Fields):
    section: Literal["roles"]
    role: Role
    model: str | None = Field(pattern=r"^[a-z0-9_-]+/\S+$", max_length=200)
    key: Fingerprint | None


class Permission(Fields):
    section: Literal["permissions"]
    name: Literal[
        "admin_rights", "fs_outside_access", "network_access", "shell_execution", "extensions"
    ]
    on: bool


class Diagnostics(Fields):
    section: Literal["diagnostics"]
    on: bool


class Personalize(Fields):
    section: Literal["personalize"]
    on: bool


class Forget(Fields):
    section: Literal["forget"]
    note: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=200)
    """The note's text as the page showed it: its number is its line, which may have moved."""


class Node(Fields):
    """One of the person's nodes of the knowledge tree (K.4), added or removed on the page."""

    section: Literal["node"]
    operation: Literal["add", "remove"]
    path: str = Field(min_length=1, max_length=200)
    about: str = Field(default="", max_length=100)
    text: str = Field(default="", max_length=6000)

    @model_validator(mode="after")
    def complete(self) -> "Node":
        if self.operation == "add" and not (self.about.strip() and self.text.strip()):
            raise ValueError("a new node needs a description and a text")
        return self


class Behaviour(Fields):
    section: Literal["behaviour"]
    length: Literal["auto", "short", "detailed"] = "auto"
    tone: Literal["auto", "formal", "informal"] = "auto"
    style: Literal["auto", "simple", "technical"] = "auto"
    custom: str = Field(default="", max_length=500)
    reset: bool = False


class Limits(Fields):
    section: Literal["limits"]
    name: Literal[
        "chat_turns",
        "workers",
        "max_subtasks",
        "max_parts",
        "context_tokens",
        "max_attempts",
        "max_transient",
        "master_rounds",
        "code_rounds",
    ]
    value: int | Literal["auto"]

    @model_validator(mode="after")
    def bounds(self) -> "Limits":
        low, high = {**PAGE_TUNING_BOUNDS, **TUNING_BOUNDS, **LOCAL_TUNING_BOUNDS}[self.name]
        if self.value != "auto" and not low <= self.value <= high:
            raise ValueError("outside tuning bounds")
        return self


class Models(Fields):
    section: Literal["models"]
    operation: Literal["show", "add", "use", "remove"]
    model: str = Field(min_length=1, max_length=200)
    server: Literal["ollama", "llamacpp"] = "ollama"


class Network(Fields):
    section: Literal["network"]
    operation: Literal["join", "leave", "donate", "undonate", "quota", "lead", "cloud"]
    state: Literal["on", "off"] = "on"
    provider: Provider | None = None
    registry: str | None = Field(default=None, max_length=200)
    calls: int | None = Field(default=None, ge=1, le=100000)
    tokens: int | None = Field(default=None, ge=1000, le=100000000)

    @model_validator(mode="after")
    def needs_provider(self) -> "Network":
        if (self.operation in ("donate", "undonate", "quota")) != (self.provider is not None):
            raise ValueError("provider required for lending")
        return self


class Protected(Fields):
    section: Literal["protected"]
    operation: Literal["show", "approve"]


class Operator(Fields):
    section: Literal["operator"]
    operation: Literal[
        "key import",
        "key create",
        "key remove",
        "job add",
        "job settle",
        "cluster add",
        "cluster settle",
        "complaint dismiss",
        "suspend",
        "lift",
        "owner",
    ]
    args: dict[str, JsonValue] = Field(default_factory=dict)


Setting = Annotated[
    General
    | InterfaceChoice
    | Uninstall
    | Wizard
    | Keys
    | ProviderSetting
    | Roles
    | Permission
    | Diagnostics
    | Personalize
    | Forget
    | Node
    | Behaviour
    | Limits
    | Models
    | Network
    | Protected
    | Operator,
    Field(discriminator="section"),
]
