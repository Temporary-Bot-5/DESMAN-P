"""What every LLM provider looks like to the rest of DESMAN: one call, typed errors.

Providers are unreliable by assumption (free tiers), so failure is part of the interface. A call
either returns a `Completion` or raises a `ProviderError` whose `kind` says what the retry
policy should do with it (ROADMAP 1.1):

- `ProviderRejected` (400/401/403…): PERMANENT, the request will never work as is;
- `RateLimited`, `QuotaExhausted` (429, daily quota): LIMIT, pause without spending an attempt;
- `ProviderTimeout`, `ProviderUnavailable` (5xx, connection reset): TRANSIENT.

A reply that arrives but is unusable (not JSON, wrong schema) is not a provider error: it is
the model's answer, and judging it is the caller's job (a QUALITY failure).

The coordinator maps a `ProviderError` escaping an executor or reviewer to its kind, so agents
can simply let these propagate. Real HTTP clients (2.2) raise the same classes.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import ClassVar, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from desman.core.retry import FailureKind

_lease_guard: ContextVar[Callable[[float], None] | None] = ContextVar("model_lease", default=None)
_call_budget: ContextVar[Callable[[], float] | None] = ContextVar("model_budget", default=None)


@contextmanager
def guard_model_calls(guard: Callable[[float], None]) -> Iterator[None]:
    token = _lease_guard.set(guard)
    try:
        yield
    finally:
        _lease_guard.reset(token)


@contextmanager
def limit_model_calls(remaining: Callable[[], float]) -> Iterator[None]:
    token = _call_budget.set(remaining)
    try:
        yield
    finally:
        _call_budget.reset(token)


def time_for_call(provider: str, timeout: float = float("inf")) -> float:
    remaining = _call_budget.get()
    if remaining is None:
        return timeout
    left = remaining()
    if left <= 0:
        raise BudgetExhausted(provider)
    return min(timeout, left)


def before_model_call(provider: str, timeout: float) -> float:
    timeout = time_for_call(provider, timeout)
    guard = _lease_guard.get()
    if guard is not None:
        guard(timeout)
    return time_for_call(provider, timeout)


class Message(BaseModel):
    model_config = ConfigDict(frozen=True)

    role: Literal["system", "user", "assistant"]
    content: str


def sendable(message: Message) -> Message:
    """`message` as UTF-8 can carry it: a lone surrogate (a cut-off emoji escape in a model's
    arguments, echoed by a call note, a stub or an error) would make the request fail."""
    text = message.content.encode("utf-8", "replace").decode()
    return message if text == message.content else message.model_copy(update={"content": text})


class Request(BaseModel):
    model_config = ConfigDict(frozen=True)

    messages: list[Message] = Field(min_length=1)
    model: str | None = None
    """None: the provider's default model."""
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    avoid: frozenset[str] = frozenset()
    """Models found unfit for the task (`provider/model` labels, `among`): a lineup of several
    models does not ask them. Never sent to a provider, not part of a cached request."""

    @property
    def prompt(self) -> str:
        """The last user message: what most routing and assertions look at."""
        return next((m.content for m in reversed(self.messages) if m.role == "user"), "")


class Usage(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class Completion(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    provider: str
    model: str
    usage: Usage
    finish_reason: str = "stop"
    """"length" when the reply was cut off by max_tokens."""


def among(label: str, labels: Collection[str]) -> bool:
    """`label` (`provider/model`, or a provider's name) is one of `labels`, or its provider is:
    entries written before models were told apart (ROADMAP 4.5) name a provider only."""
    return label in labels or label.split("/", 1)[0] in labels


_unfit_sink: ContextVar[Callable[[str], None] | None] = ContextVar("unfit_sink", default=None)


@contextmanager
def noticing_unfit(sink: Callable[[str], None]) -> Iterator[None]:
    """Inside, `sink` hears of every model a lineup moved past as unable to answer
    (`ProviderError.unfit_model`): the coordinator keeps it in the task's history."""
    token = _unfit_sink.set(sink)
    try:
        yield
    finally:
        _unfit_sink.reset(token)


def unfit_seen(label: str) -> None:
    """Tell whoever listens (`noticing_unfit`) that the model `label` proved unfit."""
    sink = _unfit_sink.get()
    if sink is not None:
        sink(label)


class LLM(Protocol):
    name: str

    def complete(self, request: Request) -> Completion: ...


class ProviderError(Exception):
    kind: ClassVar[FailureKind]
    unfit_model: ClassVar[bool] = False
    """The model cannot produce what was asked (not this request's fault): the task's next
    attempts go to another model, if there is one."""

    def __init__(self, provider: str, message: str) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.model: str | None = None
        """The model the refused request was for, when the client knows it."""
        self.slow = False
        """The call that failed took long (`router.Backoff` says so): a lineup does not hand
        the request on, since nobody renews the subtask's lease meanwhile."""

    @property
    def label(self) -> str:
        """`provider/model` (like `router.Choice.label`), or the provider alone."""
        return self.provider if self.model is None else f"{self.provider}/{self.model}"

    def paused_until(self, now: datetime) -> datetime | None:
        """For LIMIT errors: when to try again; None lets the store use its default pause."""
        return None


class BudgetExhausted(ProviderError):
    """The job's remaining lease budget cannot accommodate another call."""

    kind = FailureKind.TRANSIENT

    def __init__(self, provider: str) -> None:
        super().__init__(provider, "model call budget exhausted")


class ProviderRejected(ProviderError):
    kind = FailureKind.PERMANENT

    def __init__(self, provider: str, status: int, message: str = "") -> None:
        super().__init__(provider, f"rejected with {status}" + (f": {message}" if message else ""))
        self.status = status
        self.message = message


class GenerationFailed(ProviderError):
    """The provider refused the model's own reply (Groq's `tool_use_failed`: the model called
    a tool natively instead of writing text). The request was fine: another attempt, worded
    differently or on another model, may well succeed, so it is a quality failure."""

    kind = FailureKind.QUALITY
    unfit_model = True  # gpt-oss on Groq does it every time tools are described

    def __init__(self, provider: str, message: str = "") -> None:
        super().__init__(
            provider,
            "the provider rejected the model's reply because it called a tool natively instead "
            "of answering in text (a quirk of this model, not a refusal of the work; write the "
            "JSON object as the reply)" + (f": {message}" if message else ""),
        )


class RateLimited(ProviderError):
    kind = FailureKind.LIMIT
    automatic_wait: ClassVar[bool] = True
    """Human holds override this: their own queue decides when to ask again."""

    def __init__(self, provider: str, retry_after: float | None = None) -> None:
        hint = f", retry after {retry_after:g}s" if retry_after is not None else ""
        super().__init__(provider, f"rate limited{hint}")
        self.retry_after = retry_after

    def paused_until(self, now: datetime) -> datetime | None:
        return None if self.retry_after is None else now + timedelta(seconds=self.retry_after)


class QuotaExhausted(ProviderError):
    kind = FailureKind.LIMIT

    def __init__(self, provider: str, resets_at: datetime | None = None) -> None:
        if resets_at is not None and resets_at.tzinfo is None:
            raise ValueError("resets_at must be timezone-aware")
        hint = f", resets at {resets_at.isoformat()}" if resets_at is not None else ""
        super().__init__(provider, f"quota exhausted{hint}")
        self.resets_at = resets_at

    def paused_until(self, now: datetime) -> datetime | None:
        return self.resets_at


class ProviderTimeout(ProviderError):
    kind = FailureKind.TRANSIENT

    def __init__(self, provider: str, after: float) -> None:
        super().__init__(provider, f"no reply within {after:g}s")
        self.after = after


class ProviderUnavailable(ProviderError):
    kind = FailureKind.TRANSIENT

    def __init__(self, provider: str, status: int | None = None, message: str = "") -> None:
        what = f"server error {status}" if status is not None else "unreachable"
        super().__init__(provider, what + (f": {message}" if message else ""))
        self.status = status


class RequestTooLarge(ProviderRejected):
    """The request exceeds a provider's token ceiling; another model may take it. When no other
    model can take it, this counts against the attempt budget. The router remembers the
    refused size for each model so smaller requests can still use it."""

    kind = FailureKind.QUALITY
