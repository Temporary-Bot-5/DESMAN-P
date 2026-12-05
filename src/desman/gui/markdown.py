"""A chat reply's Markdown as HTML for the page.

Models often answer in Markdown. The page shows it formatted, but the text stays untrusted:
raw HTML in it is escaped, never passed through; images are not loaded; a link is shown as its
text followed by its address in plain text, so the page's own linkifier (the one every other
line goes through) decides what becomes clickable and the address is always visible.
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
    md.disable("image")
    rules = md.add_render_rule

    def link_open(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
        return ""

    def link_close(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
        start = idx
        while start > 0 and tokens[start].type != "link_open":
            start -= 1
        href = str(tokens[start].attrGet("href") or "")
        shown = "".join(t.content for t in tokens[start + 1 : idx])
        return "" if not href or href == shown else f" ({escape(href)})"

    rules("link_open", link_open)
    rules("link_close", link_close)
    return md


def to_html(text: str) -> str:
    """`text` (a model's Markdown) as escaped HTML for the transcript."""
    html: str = _parser().render(text)
    return '<div class="md">' + html + "</div>"
