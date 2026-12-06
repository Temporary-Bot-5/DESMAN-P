"""A chat reply's Markdown as HTML for the page.

Models often answer in Markdown. The page shows it formatted, but the text stays untrusted:
raw HTML in it is escaped, never passed through; images are not loaded; a link is shown as its
text followed by its address in plain text, so the page's own linkifier (the one every other
line goes through) decides what becomes clickable and the address is always visible.

Replies talk about files and paths more than about italics, so an underscore is never emphasis
(`src/desman/__init__.py` stays as written) and a backslash is never an escape
(`C:\\Users\\me\\*.txt` keeps its backslashes), nor is `&lt;` an entity; `*` and `**` still
format.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from html import escape
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token


@cache
def _parser() -> MarkdownIt:
    md = MarkdownIt(
        "commonmark", {"html": False, "linkify": False, "typographer": False, "breaks": True}
    )
    md.enable(["table", "strikethrough"])
    md.disable(["image", "escape", "entity"])
    rules = md.add_render_rule

    def link_open(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
        return ""

    def link_close(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
        start = idx
        while start > 0 and tokens[start].type != "link_open":
            start -= 1
        # As written, not percent-encoded: "https://a.b/ä" is shown once, not twice.
        href = _restore(md.normalizeLinkText(str(tokens[start].attrGet("href") or "")))
        shown = _restore("".join(t.content for t in tokens[start + 1 : idx]))
        return "" if not href or href == shown else f" ({escape(href)})"

    rules("link_open", link_open)
    rules("link_close", link_close)
    return md


_UNDERSCORE = "\ue000"
"""Stands for "_" while parsing (a private-use character: never emphasis)."""


def _restore(text: str) -> str:
    return text.replace(_UNDERSCORE, "_")


def to_html(text: str) -> str:
    """`text` (a model's Markdown) as escaped HTML for the transcript."""
    html: str = _parser().render(text.replace(_UNDERSCORE, "").replace("_", _UNDERSCORE))
    return '<div class="md">' + _restore(html) + "</div>"
