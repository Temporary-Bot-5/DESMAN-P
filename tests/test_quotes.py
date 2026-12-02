"""Quote extraction and matching for document review."""

import pytest

from desman.quotes import missing, nearest, normalize, quotes


def test_extracts_all_four_styles_in_order() -> None:
    assert quotes(
        '« a long quotation » „third quotation“ “another quotation” "last quotation" «short»'
    ) == [
        "a long quotation",
        "third quotation",
        "another quotation",
        "last quotation",
    ]


@pytest.mark.parametrize("blank_line", ["\n\n", "\n \t\n", "\r\n\r\n"])
def test_breadcrumb_does_not_open_quote_across_blank_line(blank_line: str) -> None:
    text = "Настройки » Конфиденциальность" + blank_line + "Then «the real quote»"
    assert quotes(text) == ["the real quote"]


def test_normalizes_spelling_and_typography() -> None:
    assert normalize(" «ЁЖ —–‑- идёт\n к е́ли!» ") == "еж-идет к ели"


@pytest.mark.parametrize(
    ("quote", "sources", "found"),
    [
        ("а на деле выходим — волки", ["а на деле выходим -- волки"], True),
        ("жестки на ощупь", ['"жестка на ощупь"'], False),
        ("На берегу стоял… Вдали был лес", ["На берегу стоял дом.", "Вдали был лес."], True),
        ("На берегу стоял... Вдали был лес", ["На берегу стоял дом."], False),
        (
            "Томск — город удивительный, не сибирский, а европейский",
            ["В Томске грязно. А на деле выходим -- волки."],
            False,
        ),
    ],
)
def test_matches_verbatim_fragments(quote: str, sources: list[str], found: bool) -> None:
    assert missing([quote], sources) == ([] if found else [quote])


def test_a_title_in_another_language_is_not_a_quote_to_check() -> None:
    source = ["Из Сибири. Отчего у вас в Сибири так холодно? -- Богу так угодно!"]
    assert missing(["From Siberia, travel notes"], source) == []
    assert missing(["Отчего у вас в Сибири так жарко"], source) == [
        "Отчего у вас в Сибири так жарко"
    ]


def test_replies_quoted_without_the_authors_words_between_them() -> None:
    # Found live (L.2, Chekhov): models quote dialogue the usual way, leaving out "-- he says --".
    source = [
        "Хлеб испекся.\n\xa0\xa0 -- Парня ненадежного послали! -- вздыхает хозяин, покачивая "
        "головой. -- Неповоротливый, как баба, должно, ветра испугался и не едет. Ишь ведь какой "
        "ветер!\n\xa0\xa0 -- Бе-ба! -- кричит в сенях дурачок. -- Ме-ма!"
    ]
    joined = (
        "Парня ненадежного послали! Неповоротливый, как баба, должно, ветра испугался и не едет."
    )
    assert missing([joined, "Бе-ба! Ме-ма! Хлеб испекся."], source) == [
        "Бе-ба! Ме-ма! Хлеб испекся."
    ]
    assert missing([joined], [source[0].replace("покачивая", "покачивая " + "очень " * 40)]) == [
        joined
    ]
    changed = "Парня ненадежного послали! Неповоротливый, как баба, ветра испугался."
    assert missing([changed], source) == [changed]


@pytest.mark.parametrize(
    "text",
    [
        'A 12" board goes next to a 14" board.',
        '{"description": "a lengthy JSON string", "other": 1}',
        '`print( "a lengthy code string" )`',
        '"a quote with\na line break"',
        'word"no opening boundary"',
        '"no closing boundary"word',
        '" leading whitespace"',
        "Don't assume it's a phrase from the dogs' owners.",
        "`print( 'a lengthy code string' )`",
    ],
)
def test_ascii_non_quotes_are_ignored(text: str) -> None:
    assert quotes(text) == []


def test_ascii_prose_quote_with_boundaries() -> None:
    assert quotes('He said ("a real quoted phrase"), then left.') == ["a real quoted phrase"]


def test_nearest_shows_what_the_text_really_says() -> None:
    # Found live (L.2): models kept writing "по нему" for Chekhov's "по нем" five times running.
    text = "Мутные валы со злобой хлещут по нем и тотчас же отскакивают назад, точно им гадко."
    quote = "Мутные валы со злобой хлещут по нему и тотчас же отскакивают назад"
    assert missing([quote], [text]) == [quote]
    found = nearest(quote, [text])
    assert found is not None and found.startswith("Мутные валы со злобой хлещут по нем и")
    assert nearest("Совсем другие слова здесь стоят", [text]) is None


def test_a_translated_quote_is_not_skipped_as_a_title() -> None:
    # Found live (L.2): notes quoted Chekhov in English and the check let them through.
    source = ["Спрос на художество здесь большой, но бог не дает художников."]
    translated = "The demand for art here is great, but God gives no artists"
    assert missing([translated], source) == [translated]
    assert missing(["From Siberia"], source) == []


def test_nearest_requires_unique_whole_words() -> None:
    quote = "a long morning in the mountains"
    assert nearest(quote, ["It was a long morning in theatre."]) == "a long morning in theatre."
    assert nearest(quote, ["The media long morning in the valley."]) is None
    assert nearest(quote, ["A long morning in the valley. A long morning in the city."]) is None
    assert (
        nearest(quote, iter(["A long morning in the valley.", "A long morning in the city."]))
        is None
    )
    assert nearest("morning in the", ["Good morning in theatre."]) is None


def test_spaces_around_a_dash_do_not_matter() -> None:
    # Found live (L.2): Chekhov's "30 -- 40 градусов" quoted as "30–40 градусов".
    source = ["протопят печи так, что в комнатах делается 30 -- 40 градусов тепла"]
    assert missing(["в комнатах делается 30–40 градусов тепла"], source) == []
    assert missing(["в комнатах делается 30 — 40 градусов тепла"], source) == []


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("‘", "’"),
        ("‚", "‘"),
        ("‚", "’"),
        ("‹", "›"),
        ("»", "«"),
        ("'", "'"),
    ],
)
def test_additional_quote_marks(left: str, right: str) -> None:
    assert quotes(f"He said ({left}this isn't a short quote{right}).") == [
        "this isn't a short quote"
    ]


@pytest.mark.parametrize("phrase", ["a quote with {braces}", "a quote with `backticks`"])
def test_ascii_quote_with_code_characters(phrase: str) -> None:
    assert quotes(f'She said "{phrase}".') == [phrase]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("In the ‘90s sales rose. He said it’s ‘the best year ever’.", "the best year ever"),
        ("the '90s and the band's 'greatest hits album' sold", "greatest hits album"),
        ("'em and 'tis before 'another long phrase'", "another long phrase"),
        ("He wrote '2025 marked a turning point'.", "2025 marked a turning point"),
        ("He wrote ‘ 2025 marked a turning point ’.", "2025 marked a turning point"),
        ("He said ‘the dogs’ owners walked home’.", "the dogs’ owners walked home"),
        ("He said 'the dogs' owners walked home'.", "the dogs' owners walked home"),
        ("‘stray opening mark\nstray closer’ then ‘over here is a quote’", "over here is a quote"),
        ("‚stray opening mark\nstray closer‘ then ‚over here is a quote’", "over here is a quote"),
    ],
)
def test_single_quote_context_and_line_boundaries(text: str, expected: str) -> None:
    assert quotes(text) == [expected]


@pytest.mark.parametrize(("left", "right"), [("‘", "’"), ("‚", "‘"), ("'", "'")])
def test_single_quote_span_is_bounded(left: str, right: str) -> None:
    assert quotes(left + "x" * 10_000 + right) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "He wrote 'Round numbers are easier to remember, he said' here",
            "Round numbers are easier to remember, he said",
        ),
        (
            "He wrote '20 years ago the city was founded here' x",
            "20 years ago the city was founded here",
        ),
        ("the '90s and the band's 'greatest hits album' sold", "greatest hits album"),
    ],
)
def test_apostrophe_elisions_do_not_hide_quotes(text: str, expected: str) -> None:
    assert quotes(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "'Cause the dogs' owners left early, the park was quiet",
        "They walked 'round the park until nightfall' then went home",
    ],
)
def test_elisions_are_not_quotes(text: str) -> None:
    assert quotes(text) == []


@pytest.mark.parametrize(
    ("left", "right"), [("«", "»"), ("“", "”"), ("„", "“"), ("‹", "›"), ("»", "«")]
)
def test_long_bracket_quotes_keep_their_own_boundaries(left: str, right: str) -> None:
    long = "слово " * 400
    short = "короткая цитата из текста"
    assert quotes(f"{left}{long}{right} и затем автор пишет, {left}{short}{right}") == [
        long.strip(),
        short,
    ]


def test_unclosed_bracket_quotes() -> None:
    assert quotes("«" * 200_000) == []
