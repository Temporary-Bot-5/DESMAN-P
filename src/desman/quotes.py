"""Check quoted fragments against the text they were copied from."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator

QUOTE_DELIMITERS = (
    ("«", "»"),
    ("“", "”"),
    ("„", "“"),
    ("‘", "’"),
    ("‚", "‘’'"),
    ("‹", "›"),
    ("»", "«"),
    ('"', '"'),
    ("'", "'"),
)
_SINGLE_OPENERS = "‘‚'"
_QUOTE_LIMIT = 2_000
_ELISION = r"(?:[0-9]{2}s\b|(?i:em|tis|twas|twere|cause|til|bout|n)\b|(?-i:round)\b)"


def _quote_pattern(opening: str, closings: str) -> str:
    start = re.escape(opening)
    end = f"[{re.escape(closings)}]"
    if opening in _SINGLE_OPENERS:
        # Keep internal apostrophes, but stop at a new opening mark or line.
        excluded = re.escape(opening + closings + ("‚" if opening == "‘" else ""))
        apostrophe = re.escape("".join(mark for mark in closings if mark in "'’"))
        internal = rf"(?<=\w)[{apostrophe}](?=\w)"
        # A plural possessive can occur inside the quote. Prefer a later closer on the
        # same line when no opening mark intervenes.
        plural = (
            rf"(?<=[sS])[{apostrophe}](?=[ \t]+\w[^{excluded}\r\n]"
            rf"{{0,{_QUOTE_LIMIT}}}{end}(?!\w))"
        )
        body = rf"(?:{plural}|{internal}|[^{excluded}\r\n]){{1,{_QUOTE_LIMIT}}}"
        boundary = r"(?<![^\s(\[{])" if opening == "'" else r"(?<!\w)"
        group = "?P<single>" if opening == "'" else ""
        lead = r"(?=\S)" if opening == "'" else ""
        return rf"{boundary}{start}(?!{_ELISION}){lead}({group}{body}){end}(?!\w)"
    if opening == '"':
        return rf'(?<![^\s(\[{{]){start}(?=\S)(?P<double>[^"\r\n]+){end}'
    return rf"{start}((?:(?!\r?\n[^\S\r\n]*\r?\n)[^{re.escape(opening + closings)}])*){end}"


_QUOTE = re.compile("|".join(_quote_pattern(*pair) for pair in QUOTE_DELIMITERS))
_CODE_START = re.compile(r"[`{\[]")
_JSON = json.JSONDecoder()
_TRANSLATION = str.maketrans({"ё": "е", "\u0301": None, **dict.fromkeys('«»“”„"‘’‚‹›')})


def string_values(value: object) -> Iterator[str]:
    """Yield the text of each JSON string value without JSON delimiters or escapes."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from string_values(item)


def quotes(text: str) -> list[str]:
    """Return quoted fragments of at least twelve characters, in text order."""
    # Hide delimiters inside code, keeping offsets for prose quotes containing inline code.
    pieces: list[str] = []
    end = 0
    for start, stop in _code_spans(text):
        pieces.extend((text[end:start], re.sub(r"[^\r\n]", "x", text[start:stop])))
        end = stop
    pieces.append(text[end:])
    fragments = []
    for match in _QUOTE.finditer("".join(pieces)):
        if (
            match.lastgroup in {"double", "single"}
            and match.end() < len(text)
            and not _edge(text[match.end()])
        ):
            continue
        assert match.lastindex is not None
        start, stop = match.span(match.lastindex)
        fragment = text[start:stop].strip()
        if len(fragment) >= 12:
            fragments.append(fragment)
    return fragments


def _code_spans(text: str) -> Iterator[tuple[int, int]]:
    end = 0
    for match in _CODE_START.finditer(text):
        start = match.start()
        if start < end:
            continue
        if match[0] == "`":
            fence = "```" if text.startswith("```", start) else "`"
            close = text.find(fence, start + len(fence))
            if close < 0:
                continue
            end = close + len(fence)
        else:
            try:
                _, end = _JSON.raw_decode(text, start)
            except (ValueError, RecursionError):
                continue
        yield start, end


def normalize(s: str) -> str:
    text = s.casefold().translate(_TRANSLATION)
    text = " ".join(re.sub(r"[—–‑-]+", "-", text).split())
    text = re.sub(r" ?- ?", "-", text)  # "30 -- 40" and "30–40" are one way of writing it
    start, end = 0, len(text)
    while start < end and _edge(text[start]):
        start += 1
    while end > start and _edge(text[end - 1]):
        end -= 1
    return text[start:end]


def _edge(char: str) -> bool:
    return char.isspace() or unicodedata.category(char).startswith("P")


def _script(text: str) -> str | None:
    """The writing system most of the letters of `text` belong to (LATIN, CYRILLIC, ...)."""
    scripts = Counter(
        unicodedata.name(char, "?").split(" ")[0] for char in text[:20_000] if char.isalpha()
    )
    return scripts.most_common(1)[0][0] if scripts else None


TITLE_WORDS = 4
"""A fragment in another script this short is a title or term; a longer one is a translated
quote, which is never word for word (L.2 live run: notes quoted Chekhov in English)."""


def missing(
    result_quotes: Iterable[str], sources: Iterable[str], *, titles: bool = True
) -> list[str]:
    texts = list(sources)
    normalized = [normalize(source) for source in texts]
    script = _script("".join(texts))
    absent = []
    for quote in result_quotes:
        if (
            titles
            and script is not None
            and _script(quote) not in (script, None)
            and len(re.findall(r"\w+", quote)) <= TITLE_WORDS
        ):
            continue  # a title or term given in another language, not a quote from the text
        pieces = [normalize(piece) for piece in re.split(r"…|\.{3,}", quote)]
        substantial = [piece for piece in pieces if len(piece) >= 8]
        if not substantial or any(
            not any(piece in source or _dialogue(piece, source) for source in normalized)
            for piece in substantial
        ):
            absent.append(quote)
    return absent


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
DIALOGUE_GAP = 150
"""Most characters between two sentences of one quote: the author's words between replies."""


def _dialogue(piece: str, source: str) -> bool:
    """A quote of replies with the author's words between them left out, as quotes of dialogue
    are usually written: every sentence word for word, in order, each close to the one before."""
    sentences = [normalize(s) for s in _SENTENCE_END.split(piece)]
    sentences = [s for s in sentences if s]
    if len(sentences) < 2:
        return False
    start = source.find(sentences[0])
    while start >= 0:
        end = start + len(sentences[0])
        for sentence in sentences[1:]:
            found = source.find(sentence, end)
            if found < 0 or found - end > DIALOGUE_GAP:
                break
            end = found + len(sentence)
        else:
            return True
        start = source.find(sentences[0], start + 1)
    return False


def nearest(quote: str, sources: Iterable[str], *, extra: int = 40) -> str | None:
    """Where the text has the passage a quote that is not word for word seems to copy: found by
    its first words (any spacing, punctuation and case between them), so the model can see
    what the text really says ("по нем", not "по нему")."""
    words = re.findall(r"\w+", quote)
    sources = list(sources)
    for count in (5, 4, 3):
        if len(words) < count:
            continue
        phrase = r"\W+".join(map(re.escape, words[:count]))
        pattern = re.compile(rf"(?=\b{phrase}\b)", re.IGNORECASE)
        passage = None
        for source in sources:
            for found in pattern.finditer(source):
                if passage is not None:
                    return None
                passage = source[found.start() : found.start() + len(quote) + extra]
        if passage is not None:
            return " ".join(passage.split())
    return None
