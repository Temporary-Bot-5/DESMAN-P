"""Output and prompts shared by every command, with a swappable Front.

Output goes through rich. Prompts use arrow-key menus (questionary) in a real terminal and
fall back to numbered prompts otherwise, so scripts, pipes and tests can still drive them by
typing numbers. A cancelled prompt (Ctrl+C, Esc) raises `Cancelled`.
"""

from __future__ import annotations

import io
import math
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Annotated, Any, Literal, Protocol, TypeVar, cast

import click
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.segment import Segment
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from desman import i18n
from desman.i18n import t, tn
from desman.settings_actions import Setting
from desman.thread_output import Routed, redirect_stderr, redirect_stdout

T = TypeVar("T")

ACCENT = "#00EEFF"
GOOD = "#00FF99"
BAD = "#FF4D4D"
WARN = "#FFB000"
MUTED = "#888888"

THEME = Theme(
    {
        "accent": ACCENT,
        "good": GOOD,
        "bad": BAD,
        "warn": WARN,
        "muted": MUTED,
        "key": "bold " + ACCENT,
        # Rich cannot parse a theme name inside a style string ("bold accent" would be lost,
        # silently), so the bold forms used across the code are names of their own.
        "bold accent": "bold " + ACCENT,
        "bold warn": "bold " + WARN,
        "bold bad": "bold " + BAD,
    }
)


class Cancelled(Exception):
    """The user left a prompt (Ctrl+C or Esc)."""


def console(stderr: bool = False) -> Console:
    """A console on the current stdout/stderr (CliRunner swaps them per test)."""
    stream = sys.stderr if stderr else sys.stdout
    terminal = stream.isatty()
    width = None if terminal else int(os.environ.get("COLUMNS", "100"))
    return Console(
        file=stream,
        theme=THEME,
        highlight=False,
        width=width,
        force_terminal=None if terminal else False,
        soft_wrap=not terminal,  # piped output: one message, one line (for grep and scripts)
    )


def _terminal_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _terminal_out(*items: RenderableType | str) -> None:
    console().print(*items)


def _terminal_header(title: str, subtitle: str = "") -> None:
    body = Text(title, style="bold accent")
    if subtitle:
        body.append("\n" + subtitle, style="muted")
    out(Panel(body, border_style="accent", padding=(0, 2), expand=False))


def _terminal_section(title: str) -> None:
    out("")
    out(Text(f"── {title} ", style="bold accent") + Text("─" * max(0, 50 - len(title)), "muted"))


def _terminal_note(text: str) -> None:
    out(Text(text, style="muted"))


def _terminal_ok(text: str) -> None:
    out(Text("✓ ", style="good") + Text(text))


def _terminal_warn(text: str, *, stderr: bool = False) -> None:
    """`stderr` keeps stdout clean for machine output (`--json`)."""
    console(stderr).print(Text("! ", style="bold warn") + Text(text, style="warn"))


def _terminal_error(text: str) -> None:
    console(stderr=True).print(Text("✗ ", style="bold bad") + Text(text, style="bad"))


def table(*columns: str, title: str | None = None) -> Table:
    t = Table(
        *columns,
        title=title,
        title_justify="left",
        title_style="bold accent",
        header_style="muted",
        border_style="muted",
        box=None,
        pad_edge=False,
        padding=(0, 2, 0, 0),
    )
    return t


# ── Prompts ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Choice:
    label: str
    value: Any
    hint: str = ""


@dataclass(frozen=True)
class Heading:
    """A section title between choices; it cannot be picked and takes no number."""

    title: str


def _terminal_select(question: str, items: Sequence[Choice | Heading], default: Any = None) -> Any:
    """One of the choices among `items` by value."""
    choices = [c for c in items if isinstance(c, Choice)]
    if not choices:
        raise ValueError("nothing to choose from")
    width = max(cell_len(c.label) for c in choices)  # hints line up in a column
    if interactive():
        import questionary

        q_items: list[Any] = []
        for item in items:
            if isinstance(item, Heading):
                q_items.append(questionary.Separator(f"── {item.title}"))
                continue
            q_items.append(
                questionary.Choice(
                    title=[("", _pad(item.label, width))]
                    + ([("class:hint", f"  {item.hint}")] if item.hint else []),
                    value=sum(
                        isinstance(q, questionary.Choice)
                        and not isinstance(q, questionary.Separator)
                        for q in q_items
                    ),
                )
            )
        start = next((i for i, c in enumerate(choices) if c.value == default), 0)
        answer = questionary.select(
            question,
            choices=q_items,
            default=next(q for q in q_items if getattr(q, "value", None) == start),
            qmark="›",
            instruction=t("(↑/↓, Enter)"),
            style=_style(),
        ).ask()
        if answer is None:
            raise Cancelled
        return choices[answer].value

    out(Text(question, style="bold"))
    number = 0
    for item in items:
        if isinstance(item, Heading):
            out(Text(f"  ── {item.title}", style="muted"))
            continue
        number += 1
        line = Text(f"  {number:>2}  ", style="key") + Text(_pad(item.label, width))
        if item.hint:
            line += Text(f"  {item.hint}", style="muted")
        out(line)
    start = next((i for i, c in enumerate(choices, 1) if c.value == default), 1)
    while True:
        raw = click.prompt("  ›", default=str(start), show_default=False).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            return choices[int(raw) - 1].value
        error(t("enter a number from 1 to {n}", n=len(choices)))


def _pad(text: str, width: int) -> str:
    """`text` padded to `width` terminal cells (CJK characters take two)."""
    return text + " " * max(0, width - cell_len(text))


def _terminal_checkbox(question: str, choices: Sequence[Choice], checked: set[Any]) -> set[Any]:
    """The values the user ticks. Without a terminal: a yes/no question per choice."""
    if interactive():
        import questionary

        answer = questionary.checkbox(
            question,
            choices=[
                questionary.Choice(c.label, value=i, checked=c.value in checked)
                for i, c in enumerate(choices)
            ],
            qmark="›",
            instruction=t("(Space toggles, Enter confirms)"),
            style=_style(),
            erase_when_done=True,
        ).ask()
        if answer is None:
            raise Cancelled
        summary = (
            t(
                "{question}: {choices}",
                question=question,
                choices=", ".join(choices[i].label for i in answer),
            )
            if answer
            else t("{question}: none selected", question=question)
        )
        out(Text(summary))
        return {choices[i].value for i in answer}

    out(Text(question, style="bold"))
    return {c.value for c in choices if confirm(f"  {c.label}", default=c.value in checked)}


def _terminal_confirm(question: str, default: bool | None = False) -> bool:
    if default is not None and interactive():
        import questionary

        answer = questionary.confirm(
            question, default=default, qmark="›", instruction=t("(Y/N)") + " ", style=_style()
        ).ask()
        if answer is None:
            raise Cancelled
        return bool(answer)
    instruction = t("(Y/N, Enter = later)") if default is None else t("(Y/N)")
    while True:
        raw = click.prompt(f"{question} {instruction}", default="", show_default=False)
        raw = _fold(raw.strip())
        if not raw:
            if default is None:
                raise Cancelled
            return default
        if raw in _answers("y", "yes", t("yes")) or raw in _every_language("yes"):
            return True
        if raw in _answers("n", "no", t("no")) or raw in _every_language("no"):
            return False
        error(t("enter y or n"))


def _every_language(word: str) -> set[str]:
    """The whole word in every catalog: a person may answer in the language they write in,
    not the interface's ("да" while the interface is English). First letters only count for
    the interface's own language (`_answers`), so no letter can mean yes in one and no in
    another."""
    forms = (catalog.messages.get(word) for catalog in i18n.CATALOGS.values())
    return {_fold(form) for form in forms if isinstance(form, str)}


def _answers(*words: str) -> set[str]:
    """Each word and its first letter, folded: y, yes, and the language's own (ja, j)."""
    return {form for word in words for form in (_fold(word), _fold(word)[:1]) if form}


def _fold(text: str) -> str:
    """Case-insensitive, and blind to the dot on Turkish i: HAYIR lowers to "hayir", while
    the catalog writes "hayır"."""
    return text.casefold().replace("i\u0307", "i").replace("ı", "i")


def _terminal_text(question: str, default: str = "") -> str:
    if interactive():
        import questionary

        answer = questionary.text(question, default=default, qmark="›", style=_style()).ask()
        if answer is None:
            raise Cancelled
        return str(answer).strip()
    return str(click.prompt(question, default=default, show_default=bool(default))).strip()


def _terminal_line(commands: Mapping[str, str] | None = None) -> str | None:
    """A line typed in the chat; None when the person leaves (Ctrl+D, Ctrl+C, end of input).

    In a terminal the line is edited with prompt_toolkit (questionary's own base): ↑ for earlier
    lines, and `commands` (name → what it does) as suggestions: typing `/` lists them under
    the line, Tab completes the name. Otherwise a line is read from stdin and no prompt is
    printed: the chat then runs line by line, in pipes and in tests.
    """
    if interactive():
        try:
            return str(_chat_prompt().prompt(completer=_completer(commands or {})))
        except (EOFError, KeyboardInterrupt):
            out("")
            return None
    raw = sys.stdin.readline()
    return raw.rstrip("\r\n") if raw else None


_prompt: Any = None
"""The chat's prompt, made once so that ↑ reaches the lines typed earlier in this run."""


def chat_user_marker() -> str:
    return t("You") + " › "


def chat_reply(text: str) -> Text:
    return Text("\n") + Text("DESMAN ›", style="key") + Text("\n" + text + "\n")


def _chat_prompt() -> Any:
    global _prompt
    from prompt_toolkit.layout.containers import FloatContainer
    from prompt_toolkit.layout.menus import CompletionsMenu

    if _prompt is None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.styles import Style

        class RedactedHistory(InMemoryHistory):
            def append_string(self, string: str) -> None:
                from desman.config import ConfigError, open_config
                from desman.providers import redact_keys

                try:
                    config = open_config().load()
                except ConfigError:
                    config = None
                super().append_string(redact_keys(string, config)[0])

        bindings = KeyBindings()

        @bindings.add("tab")
        def next_completion(event: Any) -> None:
            buffer = event.current_buffer
            if buffer.complete_state is None:
                buffer.start_completion(select_first=True)
            else:
                state = buffer.complete_state
                if state.completions:
                    index = state.complete_index
                    buffer.go_to_completion(
                        0 if index is None else (index + 1) % len(state.completions)
                    )

        @bindings.add("s-tab")
        def previous_completion(event: Any) -> None:
            buffer = event.current_buffer
            if buffer.complete_state is None:
                buffer.start_completion(select_last=True)
            else:
                state = buffer.complete_state
                if state.completions:
                    index = state.complete_index
                    buffer.go_to_completion(
                        (len(state.completions) - 1)
                        if index is None
                        else (index - 1) % len(state.completions)
                    )

        @bindings.add("escape")
        def close_completion(event: Any) -> None:
            # Keep the inserted completion when dismissing the list.
            event.current_buffer.complete_state = None

        _prompt = PromptSession(
            lambda: [("class:mark", chat_user_marker())],
            history=RedactedHistory(),
            key_bindings=bindings,
            complete_while_typing=True,
            reserve_space_for_menu=6,
            style=Style.from_dict(
                {
                    "mark": f"fg:{ACCENT} bold",
                    "completion-menu": "bg:default",
                    "completion-menu.completion": f"fg:{ACCENT} bg:default",
                    "completion-menu.completion.current": f"fg:#000000 bg:{ACCENT} bold",
                    "completion-menu.meta.completion": f"fg:{MUTED} bg:default",
                    "completion-menu.meta.completion.current": f"fg:#000000 bg:{ACCENT}",
                }
            ),
        )

    for container in _prompt.layout.walk():
        if isinstance(container, FloatContainer):
            for floating in container.floats:
                if isinstance(floating.content, CompletionsMenu):
                    # The menu pads each entry with one leading cell.
                    floating.xcursor = False
                    floating.left = cell_len(chat_user_marker()) - 1
    return _prompt


def slash_matches(typed: str, commands: Mapping[str, str]) -> list[tuple[str, str]]:
    """Match slash names and explicit CLI paths; only ! paths may cross spaces."""
    if not typed.startswith(("/", "!")):
        return []
    return [
        (name, what)
        for name, what in sorted(commands.items(), key=lambda item: (" " in item[0], item[0]))
        if name.startswith(typed.lower())
    ]


def _completer(commands: Mapping[str, str]) -> Any:
    from prompt_toolkit.completion import Completer, Completion

    class Slash(Completer):
        def get_completions(self, document: Any, event: Any) -> Iterator[Completion]:
            typed = document.text_before_cursor
            for name, what in slash_matches(typed, commands):
                yield Completion(name, -len(typed), display_meta=what)

    return Slash()


def _terminal_secret(question: str) -> str:
    """Hidden input; never echoed."""
    if interactive():
        import questionary

        answer = questionary.password(question, qmark="›", style=_style()).ask()
        if answer is None:
            raise Cancelled
        return str(answer).strip()
    return str(click.prompt(question, default="", show_default=False, hide_input=True)).strip()


def _style() -> Any:
    import questionary  # imports prompt_toolkit: only when a terminal prompt is shown

    return questionary.Style(
        [
            ("qmark", f"fg:{ACCENT} bold"),
            ("question", "bold"),
            ("pointer", f"fg:{ACCENT} bold"),
            ("highlighted", f"fg:{ACCENT} bold"),
            ("selected", f"fg:{GOOD}"),
            ("answer", f"fg:{GOOD} bold"),
            ("instruction", f"fg:{MUTED}"),
            ("hint", f"fg:{MUTED}"),
        ]
    )


def confirmation_text(text: str, *, multiline: bool = False) -> str:
    """Make control and invisible format characters in confirmation data visible."""
    return "".join(
        "\ufffd"
        if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        and not (multiline and char in "\n\t")
        else char
        for char in text
    )


def clean(text: str) -> str:
    """Treat even a compromised registry's output as plain terminal text."""
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])", "", text)
    return "".join(
        "�"
        if (unicodedata.category(c) == "Cc" and c not in "\n\t")
        or "\u202a" <= c <= "\u202e"
        or "\u2066" <= c <= "\u2069"
        or c in "\u200e\u200f\u061c"
        else c
        for c in text
    )


class Action(BaseModel):
    """A panel action answered by the person, consumed only by the chat thread."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class SessionAction(Action):
    type: Literal["open_session", "pin", "unpin", "delete_session"]
    id: str = Field(min_length=1, max_length=128)


class TaskControlAction(Action):
    type: Literal["task_control"]
    operation: Literal["pin", "unpin", "resume", "pause", "hide", "remove"]
    id: str = Field(min_length=1, max_length=128)


class NewSessionAction(Action):
    type: Literal["new_session"]
    temporary: bool


class SimpleAction(Action):
    type: Literal[
        "delete_all",
        "messenger",
        "terminal",
        "report_problem",
        "hide_finished",
        "pause_tasks",
    ]


class DecideAction(Action):
    type: Literal["decide"]
    ref: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=0)
    decision: Literal["retry", "accept", "fail"]
    note: str = Field(max_length=20000)


class SettingsAction(Action):
    type: Literal["settings"]
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$", min_length=1, max_length=80)
    change: Setting


# Config-independent for the registry; tested against core.choices.ROLES_BY_SCOPE.
MODULE_ROLES_BY_SCOPE: dict[str, tuple[str, ...]] = {
    "task": ("reviewer", "decomposer", "text", "code", "analysis"),
    "session": ("interlocutor",),
}


class ModuleHoldAction(Action):
    type: Literal["module_hold"]
    operation: Literal["stop", "continue", "remove", "restore"]
    source: str = Field(pattern=r"^(?:[0-9a-f]{12}|ollama|llamacpp)$")
    model: str = Field(pattern=r"^[a-z0-9_-]+/\S+$", max_length=200)
    scope: Literal["all", "task", "session", "network"]
    scope_id: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def valid_scope(self) -> ModuleHoldAction:
        if bool(self.scope_id) != (self.scope in {"task", "session"}):
            raise ValueError("invalid hold scope id")
        return self


class ModuleAction(Action):
    type: Literal["module"]
    role: Literal["planner", "reviewer", "decomposer", "text", "code", "analysis", "interlocutor"]
    scope: Literal["task", "session", "role"]
    scope_id: str | None = Field(min_length=1, max_length=128)
    model: str | None = Field(pattern=r"^[a-z0-9_-]+/\S+$", max_length=200)
    """`provider/model` (config.ModelLabel's shape: ui imports no config, the registry uses ui)."""
    key: str | None = Field(pattern=r"^[0-9a-f]{12}$")

    @model_validator(mode="after")
    def valid_scope(self) -> ModuleAction:
        if (self.scope == "role" and self.scope_id is not None) or (
            self.scope == "task" and self.scope_id is None
        ):
            raise ValueError("task requires a scope id; role cannot have one")
        if self.scope != "role" and self.role not in MODULE_ROLES_BY_SCOPE[self.scope]:
            raise ValueError("role does not read choices in this scope")
        return self


ACTIONS = TypeAdapter(
    Annotated[
        SessionAction
        | TaskControlAction
        | NewSessionAction
        | SimpleAction
        | DecideAction
        | ModuleAction
        | ModuleHoldAction
        | SettingsAction,
        Field(discriminator="type"),
    ]
)


class Front(Protocol):
    """Define shared UI operations so chat and commands can use either front."""

    def banner(self, value: str) -> str: ...
    def reset(self) -> None: ...
    def clear_screen(self) -> None: ...
    def greeting(self) -> AbstractContextManager[None]: ...
    def session(self, id: str | None, temporary: bool) -> None: ...
    def terminal_seen(self, seq: int) -> None: ...
    def pending_module(self, choice: dict[str, str | None] | None) -> None: ...
    def panel_output(self, quiet: bool) -> AbstractContextManager[None]: ...
    def transcript_limit(self) -> int: ...
    def interactive(self) -> bool: ...
    def out(self, *items: RenderableType | str) -> None: ...
    def header(self, title: str, subtitle: str = "") -> None: ...
    def section(self, title: str) -> None: ...
    def note(self, text: str) -> None: ...
    def ok(self, text: str) -> None: ...
    def warn(self, text: str, *, stderr: bool = False) -> None: ...
    def error(self, text: str) -> None: ...
    def select(
        self, question: str, items: Sequence[Choice | Heading], default: Any = None
    ) -> Any: ...
    def checkbox(self, question: str, choices: Sequence[Choice], checked: set[Any]) -> set[Any]: ...
    def confirm(self, question: str, default: bool | None = False) -> bool: ...
    def text(self, question: str, default: str = "") -> str: ...
    def line(self, commands: Mapping[str, str] | None = None) -> str | Action | None: ...
    def secret(self, question: str) -> str: ...
    def live_start(self, terminal: bool | None = None) -> bool: ...
    def live_update(self, renderable: RenderableType) -> None: ...
    def live_stop(self) -> None: ...


class TerminalFront:
    """Keep terminal rendering and prompts behind the shared front contract."""

    def __init__(self) -> None:
        self._live: Live | None = None

    def banner(self, value: str) -> str:
        return value

    def reset(self) -> None:
        pass

    def clear_screen(self) -> None:
        click.clear()

    @contextmanager
    def greeting(self) -> Iterator[None]:
        yield

    def session(self, id: str | None, temporary: bool) -> None:
        pass

    def pending_module(self, choice: dict[str, str | None] | None) -> None:
        pass

    @contextmanager
    def panel_output(self, quiet: bool) -> Iterator[None]:
        yield

    def terminal_seen(self, seq: int) -> None:
        pass

    def transcript_limit(self) -> int:
        return 6

    def interactive(self) -> bool:
        return _terminal_interactive()

    def out(self, *items: RenderableType | str) -> None:
        return _terminal_out(*items)

    def header(self, title: str, subtitle: str = "") -> None:
        return _terminal_header(title, subtitle)

    def section(self, title: str) -> None:
        return _terminal_section(title)

    def note(self, text: str) -> None:
        return _terminal_note(text)

    def ok(self, text: str) -> None:
        return _terminal_ok(text)

    def warn(self, text: str, *, stderr: bool = False) -> None:
        if self._live is not None and not stderr:
            self._live.console.print(Text("! ", style="bold warn") + Text(text, style="warn"))
            return
        return _terminal_warn(text, stderr=stderr)

    def error(self, text: str) -> None:
        return _terminal_error(text)

    def select(self, question: str, items: Sequence[Choice | Heading], default: Any = None) -> Any:
        return _terminal_select(question, items, default)

    def checkbox(self, question: str, choices: Sequence[Choice], checked: set[Any]) -> set[Any]:
        return _terminal_checkbox(question, choices, checked)

    def confirm(self, question: str, default: bool | None = False) -> bool:
        return _terminal_confirm(question, default)

    def text(self, question: str, default: str = "") -> str:
        return _terminal_text(question, default)

    def line(self, commands: Mapping[str, str] | None = None) -> str | None:
        return _terminal_line(commands)

    def secret(self, question: str) -> str:
        return _terminal_secret(question)

    def live_start(self, terminal: bool | None = None) -> bool:
        enabled = console().is_terminal if terminal is None else terminal
        if enabled:
            self._live = Live(console=console(), auto_refresh=False, transient=True)
            self._live.start()
        return enabled

    def live_update(self, renderable: RenderableType) -> None:
        if self._live is not None:
            self._live.update(renderable, refresh=True)

    def live_stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None


_terminal_front = TerminalFront()
_active_front: ContextVar[Front] = ContextVar("front", default=_terminal_front)


class _FrontProxy:
    def __getattr__(self, name: str) -> Any:
        return getattr(_active_front.get(), name)


_front = cast(Front, _FrontProxy())


@contextmanager
def use(front: Front) -> Iterator[None]:
    """Select this thread's front, restoring it after cancellation."""
    token = _active_front.set(front)
    try:
        yield
    finally:
        _active_front.reset(token)


@contextmanager
def _ui_writes() -> Iterator[None]:
    stdout = sys.stdout.target if isinstance(sys.stdout, Routed) else sys.stdout
    stdout = stdout.target if isinstance(stdout, _Tee) else stdout
    stderr = sys.stderr.target if isinstance(sys.stderr, Routed) else sys.stderr
    stderr = stderr.target if isinstance(stderr, _Tee) else stderr
    token = _ui_depth.set(_ui_depth.get() + 1)
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            yield
    finally:
        _ui_depth.reset(token)


_ui_depth: ContextVar[int] = ContextVar("ui_depth", default=0)


@dataclass
class Recording:
    buffer: io.StringIO
    redact: Callable[[str], str]
    warnings: list[str] = field(default_factory=list)

    @property
    def styled(self) -> str:
        return self.buffer.getvalue()

    @property
    def text(self) -> str:
        return Text.from_ansi(self.buffer.getvalue()).plain


_recordings: ContextVar[tuple[Recording, ...]] = ContextVar("recordings", default=())


def _record(*items: RenderableType | str) -> None:
    if _ui_depth.get():
        return
    for recording in _recordings.get():
        _RecordingConsole(recording).print(*items)


class _RecordingConsole(Console):
    """Redact Rich text before layout can wrap a key across lines or table borders."""

    def __init__(self, recording: Recording) -> None:
        super().__init__(
            file=recording.buffer,
            width=100,
            color_system="truecolor",
            force_terminal=True,
            no_color=False,
            theme=THEME,
        )
        self.recording = recording

    def render(
        self, renderable: RenderableType, options: ConsoleOptions | None = None
    ) -> Iterable[Segment]:
        if isinstance(renderable, str):
            renderable = Text.from_markup(renderable)
        if isinstance(renderable, Text):
            redacted = self.recording.redact(renderable.plain)
            if redacted != renderable.plain:
                renderable = Text(redacted, style=renderable.style)
        yield from super().render(renderable, options)


class _Tee(io.TextIOBase):
    def __init__(self, target: Any, recording: Recording) -> None:
        self.target = target.target if isinstance(target, Routed) else target
        self.recording = recording

    encoding = "utf-8"

    def isatty(self) -> bool:
        return bool(self.target.isatty())

    def fileno(self) -> int:
        return int(self.target.fileno())

    def writable(self) -> bool:
        return True

    def write(self, value: str) -> int:
        self.recording.buffer.write(value)
        return int(self.target.write(value))

    def flush(self) -> None:
        self.target.flush()


class _QuietOutput:
    """Keep code-built prompts on the active front while recording panel output silently."""

    def __init__(self, front: Front) -> None:
        self.front = front

    def __getattr__(self, name: str) -> Any:
        if name in {"out", "header", "section", "note", "ok", "warn", "error"}:
            return lambda *args, **kwargs: None
        return getattr(self.front, name)


@contextmanager
def recording(
    *, show: bool = True, redact: Callable[[str], str] | None = None, keep_inputs: bool = False
) -> Iterator[Recording]:
    """Record redacted ANSI output with a plain-text view, optionally hiding notices."""
    rec = Recording(io.StringIO(), redact or (lambda value: value))
    token = _recordings.set((*_recordings.get(), rec))
    previous = _active_front.get()
    try:
        if not show:
            # A quiet terminal front still uses the same UI rendering paths.
            with (
                redirect_stdout(_Tee(io.StringIO(), rec)),
                redirect_stderr(_Tee(io.StringIO(), rec)),
                use(cast(Front, _QuietOutput(previous)) if keep_inputs else TerminalFront()),
            ):
                yield rec
        else:
            with redirect_stdout(_Tee(sys.stdout, rec)), redirect_stderr(_Tee(sys.stderr, rec)):
                yield rec
    finally:
        _recordings.reset(token)
        assert _active_front.get() is previous


def live_start(terminal: bool | None = None) -> bool:
    return _front.live_start(terminal)


def live_update(renderable: RenderableType) -> None:
    _front.live_update(renderable)


def live_stop() -> None:
    _front.live_stop()


def is_terminal_front() -> bool:
    return isinstance(_active_front.get(), TerminalFront)


def interactive() -> bool:
    return _front.interactive()


class ContextText(Text):
    """An exact request, displayed as a scrollable monospace block by the page."""


class ReplyText(Text):
    """A model's chat reply: the page shows its Markdown formatted (`gui.markdown`)."""


_chat_output: ContextVar[bool] = ContextVar("chat_output", default=False)


@cache
def _command_hint_pattern() -> re.Pattern[str]:
    from desman.commands import CATALOG

    names = {name for entry in CATALOG for name in (entry.name, *entry.aliases)}
    names.add("gui shortcut")
    paths = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    # Outside backticks, ordinary prose ends a hint. Keep command syntax in the span,
    # including optional-argument notation, so the parser can reject it when appropriate.
    word = (
        r"""(?:"(?:[^"\\\n]|\\.)*"|'[^'\n]*'"""
        r"|--?[\w-]+(?:=[^\s`]+)?|[\w.-]+=[^\s`]+"
        r"|\[(?:--|[A-Z])[^\n\]]*\]"
        r"|[A-Z][A-Z0-9_]*(?:/[A-Z][A-Z0-9_]*)?"
        r"|[a-f0-9]{8,}(?:/\d+)?|\d+(?:/\d+)?)"
    )
    return re.compile(
        r"(?<!`)(?P<ticks>`+)(?!`)(?P<quoted>.*?)"
        r"(?<!`)(?P=ticks)(?!`)|(?<![\w/.-])(?P<bare>desman +(?:"
        + paths
        + r")(?![\w/|-])(?:[ \t]+"
        + word
        + r")*)(?![\w/|-])"
    )


def in_chat_output() -> bool:
    return _chat_output.get()


@contextmanager
def chat_output(enabled: bool = True) -> Iterator[None]:
    """Use chat command syntax on this front and in its recordings."""
    token = _chat_output.set(enabled)
    try:
        yield
    finally:
        _chat_output.reset(token)


def _command_hints(text: str) -> Iterator[tuple[int, int]]:
    if not _chat_output.get() or "desman " not in text:
        return
    from desman.commands import BadArgs, parse_line

    fence: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r"(?: {0,3}>[ \t]?)* {0,3}(`{3,}|~{3,})(.*)", line)
        if marker:
            run, tail = marker.groups()
            if fence is None:
                fence = run
            elif run.startswith(fence) and not tail.strip():
                fence = None
        elif fence is None:
            for match in _command_hint_pattern().finditer(line):
                group = match.lastgroup
                assert group is not None
                hint = match[group]
                prefix = re.match(r"desman +", hint)
                if prefix is None:
                    continue
                command = hint[prefix.end() :].strip()
                if command.split()[:1] == ["worker"]:
                    continue
                try:
                    parsed = parse_line(command, None, dry_run=True)
                except (BadArgs, click.ClickException, click.exceptions.Exit):
                    continue
                if parsed is not None:
                    start = offset + match.start(group)
                    yield start, start + prefix.end()
        offset += len(line)


def chat_hint(text: str) -> str:
    for start, end in reversed(list(_command_hints(text))):
        text = text[:start] + "/" + text[end:]
    return text


def _chat_renderable(item: RenderableType | str) -> RenderableType | str:
    if isinstance(item, str):
        return chat_hint(item)
    if type(item) is Text:
        for start, end in reversed(list(_command_hints(item.plain))):
            item = (
                item[:start]
                + Text("/", style=item.get_style_at_offset(console(), start))
                + item[end:]
            )
    return item


def out(*items: RenderableType | str) -> None:
    items = tuple(_chat_renderable(item) for item in items)
    _record(*items)
    with _ui_writes():
        _front.out(*items)


def header(title: str, subtitle: str = "") -> None:
    _record(
        Panel(Text(title + ("\n" + subtitle if subtitle else "")), padding=(0, 2), expand=False)
    )
    with _ui_writes():
        _front.header(title, subtitle)


def section(title: str) -> None:
    _record(Text(f"── {title} " + "─" * max(0, 50 - len(title))))
    with _ui_writes():
        _front.section(title)


def notice_text(level: str, text: str) -> Text:
    """Build the notice shared by the page and its durable recording."""
    if level == "ok":
        return Text("✓ ", style="good") + Text(text)
    if level == "note":
        return Text(text, style="muted")
    if level == "warn":
        return Text("! " + text, style="warn")
    return Text("✗ " + text, style="bad")


def note(text: str) -> None:
    text = chat_hint(text)
    _record(notice_text("note", text))
    with _ui_writes():
        _front.note(text)


def ok(text: str) -> None:
    text = chat_hint(text)
    _record(notice_text("ok", text))
    with _ui_writes():
        _front.ok(text)


def warn(text: str, *, stderr: bool = False) -> None:
    from desman.core import diag

    text = chat_hint(text)
    diag.event("warning_shown", message=text)
    for rec in _recordings.get():
        rec.warnings.append(rec.redact(text))
    _record(notice_text("warn", text))
    with _ui_writes():
        _front.warn(text, stderr=stderr)


def error(text: str) -> None:
    from desman.core import diag

    text = chat_hint(text)
    diag.event("error_shown", message=text)
    _record(notice_text("error", text))
    with _ui_writes():
        _front.error(text)


def select(question: str, items: Sequence[Choice | Heading], default: Any = None) -> Any:
    return _front.select(chat_hint(question), items, default)


def checkbox(question: str, choices: Sequence[Choice], checked: set[Any]) -> set[Any]:
    return _front.checkbox(chat_hint(question), choices, checked)


def confirm(question: str, default: bool | None = False) -> bool:
    return _front.confirm(chat_hint(question), default)


def text(question: str, default: str = "") -> str:
    return _front.text(chat_hint(question), default)


def line(commands: Mapping[str, str] | None = None) -> str | Action | None:
    return _front.line(commands)


def secret(question: str) -> str:
    return _front.secret(chat_hint(question))


def banner(value: str) -> str:
    return _front.banner(value)


def reset() -> None:
    _front.reset()


@contextmanager
def greeting() -> Iterator[None]:
    with _front.greeting():
        yield


def session(id: str | None, temporary: bool) -> None:
    _front.session(id, temporary)


def transcript_limit() -> int:
    return _front.transcript_limit()


def terminal_seen(seq: int) -> None:
    _front.terminal_seen(seq)


def settings_result(id: str, ok: bool, message: str) -> None:
    """Publish a settings receipt when the front supports the settings window."""
    hook = getattr(_front, "settings_result", None)
    if hook is not None:
        hook(id, ok, message)


def pending_module(choice: dict[str, str | None] | None) -> None:
    _front.pending_module(choice)


def panel_output(quiet: bool) -> AbstractContextManager[None]:
    return _front.panel_output(quiet)


def clear_screen() -> None:
    with _ui_writes():
        _front.clear_screen()


_thinking_wait: ContextVar[Callable[[float], None] | None] = ContextVar(
    "thinking_wait", default=None
)


_doing: ContextVar[Callable[[str | None, str | None], None] | None] = ContextVar(
    "doing", default=None
)


def doing(step: str) -> None:
    """Say what DESMAN does now (reading its notes, writing the answer) on the model-activity
    line, while one is shown; nothing otherwise."""
    hook = _doing.get()
    if hook is not None:
        hook(step, None)


def model_in_use(label: str) -> None:
    """Name the model the current call went to on the model-activity line, while one is shown."""
    hook = _doing.get()
    if hook is not None:
        hook(None, label)


def activity_text(step: str | None, model: str | None) -> str:
    """The model-activity line's words, without the seconds."""
    if step and model:
        return t("{step} ({model})", step=step, model=model)
    if step:
        return step
    if model:
        return t("Asking {model}", model=model)
    return t("DESMAN is thinking")


@contextmanager
def thinking(clock: Callable[[], datetime]) -> Iterator[None]:
    """Show model activity on the current front until that call returns."""
    front = _active_front.get()
    hook = getattr(front, "set_thinking", None)
    if hook is not None:
        if getattr(front, "thinking_since", None) is not None:
            yield
            return
        hook(clock().timestamp())
        setter = getattr(front, "set_activity", None)
        page_token = _doing.set(setter)
        try:
            yield
        finally:
            _doing.reset(page_token)
            hook(None)
        return
    if not isinstance(front, TerminalFront) or front._live is not None:
        yield
        return
    output = console()
    if not output.is_terminal or _thinking_wait.get() is not None:
        yield
        return
    started = clock()
    waiting_until = started.timestamp()
    spinner = Spinner("dots", style="accent")
    now_doing: list[str | None] = [None, None]

    def wait(seconds: float) -> None:
        nonlocal waiting_until
        waiting_until = clock().timestamp() + seconds

    def set_activity(step: str | None, model: str | None) -> None:
        if step is not None:
            now_doing[0] = step
        if model is not None:
            now_doing[1] = model

    def render() -> Spinner:
        now = clock()
        remaining = math.ceil(waiting_until - now.timestamp())
        seconds = int((now - started).total_seconds())
        message = (
            t("Waiting {seconds} s for a provider limit…", seconds=remaining)
            if remaining > 0
            else t(
                "{activity}… {seconds} s",
                activity=clean(activity_text(now_doing[0], now_doing[1])),
                seconds=seconds,
            )
        )
        spinner.update(text=Text(message))
        return spinner

    token = _thinking_wait.set(wait)
    doing_token = _doing.set(set_activity)
    try:
        with Live(console=output, get_renderable=render, transient=True):
            yield
    finally:
        _doing.reset(doing_token)
        _thinking_wait.reset(token)


def provider_wait(seconds: float, as_json: bool = False) -> None:
    """Announce a provider pause through the current front (including live progress)."""
    waiting = _thinking_wait.get()
    if waiting is not None and not as_json:
        waiting(seconds)
    else:
        warn(
            t("Waiting {seconds} s for a provider limit…", seconds=math.ceil(seconds)),
            stderr=as_json,
        )


def display_task_reason(reason: str) -> str:
    match = re.fullmatch(r"(.*?) for ([0-9]+) minutes?: (.*)", reason, re.DOTALL)
    if match is not None:
        cause, minutes, detail = match.groups()
        if cause == "the sandbox has been unavailable":
            return tn(
                int(minutes),
                "the sandbox has been unavailable for {n} minute: {reason}",
                "the sandbox has been unavailable for {n} minutes: {reason}",
                reason=detail,
            )
        if cause == "disk space has been too low":
            return tn(
                int(minutes),
                "disk space has been too low for {n} minute: {reason}",
                "disk space has been too low for {n} minutes: {reason}",
                reason=detail,
            )
    return reason


def sandbox_wait(seconds: float, reason: str, as_json: bool = False) -> None:
    warn(
        t(
            "Waiting {seconds} s for the sandbox. {reason}",
            seconds=math.ceil(seconds),
            reason=reason,
        ),
        stderr=as_json,
    )


def when(moment: str) -> str:
    """A stored timestamp in local time, to the minute."""
    return datetime.fromisoformat(moment).astimezone().strftime("%Y-%m-%d %H:%M")


def provider_limit(until: datetime | None, *, as_json: bool = False) -> None:
    """Report the final limit once, after the caller gives up waiting."""
    if until is not None:
        warn(t("Provider limit until {until}.", until=when(until.isoformat())), stderr=as_json)
