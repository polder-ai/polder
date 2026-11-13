"""Tests for ``polder_fusion.citations``: parsing, validation, and stripping."""

from __future__ import annotations

import time

import pytest

from polder_fusion.citations import (
    MAX_CITATION_ID_LENGTH,
    AnswerFilter,
    is_citation_id,
    is_title_slug,
    normalize_answer,
    parse_citations,
    repair_answer,
    slugify,
    strip_invalid,
    validate,
)
from polder_fusion.schema import Snippet


def test_parse_citations_collects_positions_per_id() -> None:
    answer = "Foo [wiki-1] bar [issues-2] baz [wiki-1]."
    parsed = parse_citations(answer)
    by_id = {c.snippetId: c.positions for c in parsed}
    assert set(by_id) == {"wiki-1", "issues-2"}
    assert len(by_id["wiki-1"]) == 2
    assert len(by_id["issues-2"]) == 1
    # Positions point at the opening bracket of each marker.
    for pos in by_id["wiki-1"]:
        assert answer[pos] == "["


@pytest.mark.parametrize(
    "snippet_id",
    [
        "wiki-1",  # <agent>-<index>
        "filesystem-2-19",  # <agent>-<index>-<chunk>
        "issues-ABC-385-0",  # <agent>-<key segments>-<seq>
        "mail-archive-7",  # agent id with a hyphen
        "s3-docs-12",  # agent id with a digit
        "x-0",  # shortest agent id
    ],
)
def test_any_lowercase_agent_prefix_is_a_citation(snippet_id: str) -> None:
    assert is_citation_id(snippet_id)
    parsed = parse_citations(f"Text [{snippet_id}] more.")
    assert [c.snippetId for c in parsed] == [snippet_id]


@pytest.mark.parametrize(
    "token",
    [
        "note",  # no numeric tail
        "TODO",
        "1",  # bare number: the agent id is missing
        "Wiki-1",  # agent ids are lowercase
        "wiki-",  # empty tail
        "wiki-setup",  # prose with a hyphen
        "wiki-1a",  # tail must be numeric
        "wiki 1",  # whitespace
        "-wiki-1",  # must start with a letter
    ],
)
def test_bracketed_prose_is_not_a_citation(token: str) -> None:
    assert not is_citation_id(token)
    assert parse_citations(f"See [{token}] here.") == []


def test_parse_ignores_non_citation_brackets_among_real_ones() -> None:
    answer = "See [note], [TODO], [wiki-setup] but cite [wiki-1] and [filesystem-1-2]."
    parsed = parse_citations(answer)
    assert [c.snippetId for c in parsed] == ["wiki-1", "filesystem-1-2"]


def test_validate_splits_retrieved_and_unretrieved_ids() -> None:
    answer = "X [wiki-1] Y [issues-99] Z [files-3] W [new-agent-1]."
    parsed = parse_citations(answer)
    valid, invalid = validate(parsed, ["wiki-1", "files-3"])
    assert {c.snippetId for c in valid} == {"wiki-1", "files-3"}
    # Ids of an agent that returned nothing are just as invalid as unknown ids of a known one.
    assert invalid == ["issues-99", "new-agent-1"]


def test_validate_requires_an_exact_id_match() -> None:
    """A prefix or a near miss of a retrieved id is not that id."""
    parsed = parse_citations("[wiki-1-0] [wiki-10] [wiki-1]")
    valid, invalid = validate(parsed, ["wiki-1"])
    assert [c.snippetId for c in valid] == ["wiki-1"]
    assert invalid == ["wiki-1-0", "wiki-10"]


def test_strip_invalid_removes_only_unknown_markers() -> None:
    answer = "X [wiki-1] Y [issues-99] Z."
    cleaned = strip_invalid(answer, ["issues-99"])
    assert "[issues-99]" not in cleaned
    assert "[wiki-1]" in cleaned


def test_strip_invalid_noop_when_no_invalid_ids() -> None:
    answer = "X [wiki-1] Y."
    assert strip_invalid(answer, []) == answer


def test_strip_invalid_removes_compound_ids() -> None:
    answer = "X [filesystem-9-99] Y [issues-FAKE-1-0] Z [filesystem-2-19]."
    cleaned = strip_invalid(answer, ["filesystem-9-99", "issues-FAKE-1-0"])
    assert "[filesystem-9-99]" not in cleaned
    assert "[issues-FAKE-1-0]" not in cleaned
    assert "[filesystem-2-19]" in cleaned


def test_strip_invalid_leaves_prose_brackets_alone() -> None:
    answer = "Step [note] and [wiki-setup] [wiki-1]."
    assert strip_invalid(answer, ["note", "wiki-setup"]) == answer


def test_id_shaped_prose_is_treated_as_a_citation() -> None:
    """Documented trade-off: ``[stage-1]`` has the shape of a snippet id. When it was not
    retrieved it is reported and stripped, the safe side for an unverifiable citation."""
    answer = "First [stage-1], then cite [wiki-7]."
    parsed = parse_citations(answer)
    _, invalid = validate(parsed, ["wiki-7"])
    assert invalid == ["stage-1"]
    assert strip_invalid(answer, invalid) == "First , then cite [wiki-7]."


def test_overlong_tokens_are_not_citations() -> None:
    token = "wiki-" + "1" * MAX_CITATION_ID_LENGTH
    assert not is_citation_id(token)
    assert parse_citations(f"[{token}]") == []


def test_adversarial_input_is_parsed_in_linear_time() -> None:
    """Model output is shaped by retrieved text; a crafted bracket must not stall the loop."""
    answer = "[a" + "-1" * 50_000 + "x] [wiki-1]"
    started = time.perf_counter()
    parsed = parse_citations(answer)
    strip_invalid(answer, ["wiki-2"])
    assert time.perf_counter() - started < 1.0
    assert [c.snippetId for c in parsed] == ["wiki-1"]


# --- Repairs before parsing (issue #2: parenthesized ids; issue #3: title slugs) ----------------

RETRIEVED = ["fs-2-0", "wiki-1", "issues-ABC-385-0"]


def test_parenthesized_retrieved_id_becomes_a_citation() -> None:
    raw = "Backups run nightly (fs-2-0)."
    normalized = normalize_answer(raw, RETRIEVED)
    assert normalized == "Backups run nightly [fs-2-0]."
    parsed = parse_citations(normalized)
    # Same length, so the position is the offset of the original opening parenthesis.
    assert [(c.snippetId, c.positions) for c in parsed] == [("fs-2-0", [raw.index("(")])]


def test_parenthesized_id_with_uppercase_segments_is_recognized() -> None:
    assert normalize_answer("See (issues-ABC-385-0).", RETRIEVED) == "See [issues-ABC-385-0]."


@pytest.mark.parametrize(
    "text",
    [
        "Backups run nightly (fs-9-9).",  # id-shaped, but not retrieved
        "Two sources (fs-2-0, wiki-1) agree.",  # not exactly one id
        "As noted (see appendix) earlier.",
        "In 2024 (q3) the plan changed.",
        "Ratio (1-2-3) and (wiki-1 ) stay.",
        "Unclosed (fs-2-0 at the end",
    ],
)
def test_other_parenthesized_text_is_untouched(text: str) -> None:
    assert normalize_answer(text, RETRIEVED) == text


@pytest.mark.parametrize(
    "token",
    [
        "dijkzicht-conserven-bv-back-upschema",
        "acme-backup-schedule",
        "q3-sales-report",
        "a-b-c",
    ],
)
def test_title_slugs_are_recognized(token: str) -> None:
    assert is_title_slug(token)


@pytest.mark.parametrize(
    "token",
    [
        "see appendix",  # spaces
        "1",
        "TODO",
        "wiki-setup",  # two parts
        "Acme-Backup-Schedule",  # not lowercase
        "2024-03-15",  # a date: no letter
        "acme--backup-schedule",  # empty part
        "-acme-backup-schedule",
        "backup-plan-2024",  # citation-shaped: validated as a citation instead
        "a" * MAX_CITATION_ID_LENGTH + "-b-c",  # too long
    ],
)
def test_non_slugs_are_not_title_slugs(token: str) -> None:
    assert not is_title_slug(token)


def test_title_slug_is_stripped_with_the_space_before_it() -> None:
    raw = "The schedule runs nightly [dijkzicht-conserven-bv-back-upschema]. Done [wiki-1]."
    assert normalize_answer(raw, RETRIEVED) == "The schedule runs nightly. Done [wiki-1]."


def test_title_slug_between_words_keeps_one_space() -> None:
    assert normalize_answer("Runs [acme-backup-schedule] nightly.", RETRIEVED) == "Runs nightly."


def test_title_slug_on_its_own_line_keeps_the_line_break() -> None:
    raw = "First line.\n[acme-backup-schedule]\nSecond line."
    assert normalize_answer(raw, RETRIEVED) == "First line.\n\nSecond line."


@pytest.mark.parametrize(
    "text",
    [
        "See [see appendix] and [1] and [TODO].",
        "A [wiki-setup] note and a date [2024-03-15].",
        "Read [the-install-guide](https://docs.example.com/install) first.",
        "Use [the-install-guide][ref] here.",
        "[the-install-guide]: https://docs.example.com/install",
        "Upper [Acme-Backup-Schedule] stays.",
    ],
)
def test_bracketed_prose_and_link_labels_are_left_alone(text: str) -> None:
    assert normalize_answer(text, RETRIEVED) == text


def test_slug_shaped_retrieved_id_is_kept() -> None:
    """A retrieved id is never stripped, whatever its shape."""
    assert normalize_answer("Text [acme-backup-schedule].", ["acme-backup-schedule"]) == (
        "Text [acme-backup-schedule]."
    )


def test_citation_shaped_unknown_id_is_left_for_validation() -> None:
    raw = "Text [fs-9-9]."
    assert normalize_answer(raw, RETRIEVED) == raw
    _, invalid = validate(parse_citations(raw), RETRIEVED)
    assert invalid == ["fs-9-9"]


def test_repairs_run_in_linear_time() -> None:
    n = 50_000
    answers = [
        "(" + "a" * n,  # unclosed parenthesis
        "(" * n + "fs-2-0)",
        "[" + "a-" * n + "b",  # unclosed slug
        "[a-b-c]" * n,  # many slugs
        " " * n + "[a-b-c]",
        "[a" + "-1" * n + "x]",
    ]
    started = time.perf_counter()
    for answer in answers:
        normalize_answer(answer, RETRIEVED)
    assert time.perf_counter() - started < 2.0


STREAM_SAMPLES = [
    "Backups run nightly (fs-2-0). The plan is [acme-backup-schedule].",
    "Runs [acme-backup-schedule] nightly (wiki-1) and (fs-9-9) [see appendix] [1].",
    "Read [the-install-guide](https://docs.example.com/x) and [a-b-c][ref] [d-e-f]: x",
    "First.\n[acme-backup-schedule]\n(issues-ABC-385-0) end [wiki-1]",
    "Trailing slug [acme-backup-schedule]",
    "Unclosed (fs-2-0 and [acme-backup",
    "Tabs\t[acme-backup-schedule]\t(fs-2-0)",
]


@pytest.mark.parametrize("text", STREAM_SAMPLES)
def test_answer_filter_matches_normalize_answer_for_every_split(text: str) -> None:
    expected = normalize_answer(text, RETRIEVED)
    # One character per piece.
    stream = AnswerFilter(RETRIEVED)
    out = "".join(stream.feed(ch) for ch in text) + stream.flush()
    assert out == expected
    # Every two-piece split.
    for cut in range(len(text) + 1):
        stream = AnswerFilter(RETRIEVED)
        out = stream.feed(text[:cut]) + stream.feed(text[cut:]) + stream.flush()
        assert out == expected, cut


def test_answer_filter_passes_plain_text_on_at_once() -> None:
    stream = AnswerFilter(RETRIEVED)
    assert stream.feed("Plain") == "Plain"
    assert stream.feed(" text [wiki-1]") == " text [wiki-1]"
    assert stream.feed(" and (fs-2-0)") == " and [fs-2-0]"
    assert stream.flush() == ""


def test_answer_filter_holds_a_possible_marker_back() -> None:
    stream = AnswerFilter(RETRIEVED)
    assert stream.feed("Plan [acme-") == "Plan"
    assert stream.feed("backup-schedule]") == ""
    assert stream.feed(".") == "."
    assert stream.flush() == ""


def test_answer_filter_hold_is_bounded() -> None:
    """Text that can no longer become a marker is passed on, however long it gets."""
    stream = AnswerFilter(RETRIEVED)
    long_token = "[" + "a" * (MAX_CITATION_ID_LENGTH + 5)
    assert stream.feed(long_token) == long_token


# --- Mapping a title slug to the snippet it names (issue #20) ----------------------------------

HTML_TITLE = (
    "Dijkzicht Conserven B.V. (fictief voorbeeldbedrijf) — afdeling Financiën —"
    " Reiskostenvergoeding per kilometer"
)
TRUNCATED = "dijkzicht-conserven-b-v-fictief-voorbeeldbedrijf-afdeling-financien-…-per-kilometer"


def _snippet(
    sid: str,
    title: str,
    *,
    text: str = "",
    url: str = "",
    metadata: dict[str, str | int | float | None] | None = None,
) -> Snippet:
    return Snippet(
        id=sid,
        source="filesystem",
        title=title,
        url=url,
        score=0.5,
        text=text or "Body text.",
        metadata=metadata or {},
    )


BACKUP = _snippet("fs-0-0", "back-upschema.html")
TRAVEL = _snippet(
    "fs-1-0",
    "reiskosten.html",
    text=f"### reiskosten.html\n\n[titel] {HTML_TITLE}\nDe vergoeding is € 0,23.",
)


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("back-upschema.html", "back-upschema-html"),
        (HTML_TITLE, TRUNCATED.replace("-…-", "-reiskostenvergoeding-")),
        ("  Ærø Straße — Q3 ", "r-stra-e-q3"),  # no ASCII base letter: a separator
        ("Café_Menu (v2).pdf", "cafe-menu-v2-pdf"),
    ],
)
def test_slugify(text: str, slug: str) -> None:
    assert slugify(text) == slug


@pytest.mark.parametrize(
    "token",
    [
        TRUNCATED,
        TRUNCATED.replace("…", "..."),
        "acme-finance-team-…",  # truncated at the end
        "acme-…-back-upschema",
        "acme-backup...schedule",
    ],
)
def test_truncated_title_slugs_are_recognized(token: str) -> None:
    assert is_title_slug(token)


@pytest.mark.parametrize(
    "token",
    [
        "acme-…-x",  # two parts in all
        "a…b",
        "…-acme-backup-schedule",  # nothing before the mark
        "acme-…-backup-…-schedule",  # two marks
        "2024-…-03-15",  # no letter
        "acme-backup..schedule",  # not a truncation mark
    ],
)
def test_malformed_truncated_slugs_are_not_title_slugs(token: str) -> None:
    assert not is_title_slug(token)


def test_issue_20_slug_of_org_and_file_name_maps_to_the_snippet() -> None:
    raw = "Backups run nightly [dijkzicht-conserven-bv-back-upschema]."
    repaired = repair_answer(raw, [BACKUP])
    assert repaired.text == "Backups run nightly [fs-0-0]."
    assert repaired.stripped == []
    assert repaired.mapped == 1
    assert [(c.snippetId, c.positions) for c in parse_citations(repaired.text)] == [
        ("fs-0-0", [repaired.text.index("[fs-0-0]")])
    ]


@pytest.mark.parametrize("mark", ["…", "..."])
def test_issue_20_truncated_slug_of_the_html_title_maps_to_the_snippet(mark: str) -> None:
    raw = f"De vergoeding is € 0,23 [{TRUNCATED.replace('…', mark)}]."
    repaired = repair_answer(raw, [BACKUP, TRAVEL])
    assert repaired.text == "De vergoeding is € 0,23 [fs-1-0]."
    assert repaired.stripped == []


@pytest.mark.parametrize(
    ("slug", "snippet"),
    [
        ("back-upschema-html", BACKUP),  # exactly the title
        ("acme-corp-back-upschema", BACKUP),  # a prefix before the file stem
        ("acme-…-back-upschema", BACKUP),  # the prefix is what was elided
        ("dijkzicht-conserven-b-v-fictief…", TRAVEL),  # truncated at the end
        ("dijkzicht-conserven-b-v-fict…kilometer", TRAVEL),  # cut inside words
        (
            "acme-back-up-schema",
            _snippet("fs-0-0", "x", url="https://files.example.test/it/Back-up%20schema.pdf"),
        ),
        (
            "finance-travel-per-kilometer",
            _snippet("fs-0-0", "x", metadata={"relpath": "finance/travel/per-kilometer.html"}),
        ),
        (
            "acme-per-kilometer",
            _snippet("fs-0-0", "x", metadata={"path": "Docs\\finance\\per-kilometer.html"}),
        ),
        ("acme-backup-procedure", _snippet("fs-0-0", "x", text="# Intro\n## Backup procedure\n")),
    ],
)
def test_slug_maps_to_the_one_snippet_with_a_matching_name(slug: str, snippet: Snippet) -> None:
    other = _snippet("wiki-1", "Onboarding checklist", text="## Laptop setup")
    assert normalize_answer(f"Text [{slug}].", [other, snippet]) == f"Text [{snippet.id}]."


@pytest.mark.parametrize(
    "slug",
    [
        "acme-travel-policy",  # names nothing
        "dijkzicht-conserven-bvback-upschema",  # ends with the stem, but not after a hyphen
        "back-upschema-overview",  # starts with a name, does not end with one
        "acme-team-budget",  # "budget" is too short a name
        "acme-corp-…-upschema",  # "upschema" is one part
        "dijkzicht-…-per-kilometer-tarief",  # no name ends with the tail
        "a-b-c…",  # too little before the mark, though "a-b-cdefgh" starts with it
    ],
)
def test_slug_without_a_specific_match_is_stripped_and_reported(slug: str) -> None:
    budget = _snippet("fs-2-0", "Budget")
    short_start = _snippet("fs-3-0", "A-B-Cdefgh")
    repaired = repair_answer(f"Text [{slug}] here.", [BACKUP, TRAVEL, budget, short_start])
    assert repaired.text == "Text here."
    assert repaired.stripped == [slug]
    assert repaired.mapped == 0


def test_slug_naming_two_snippets_is_stripped() -> None:
    chunk_a = _snippet("fs-0-0", "back-upschema.html")
    chunk_b = _snippet("fs-1-4", "back-upschema.html")
    repaired = repair_answer("Nightly [acme-back-upschema].", [chunk_a, chunk_b])
    assert repaired.text == "Nightly."
    assert repaired.stripped == ["acme-back-upschema"]


def test_slug_matching_names_of_two_snippets_is_stripped() -> None:
    """Every name the slug ends with counts, not only the longest."""
    short = _snippet("fs-0-0", "back-upschema.html")
    long = _snippet("fs-1-0", "Corp back-upschema")
    assert normalize_answer("Nightly [corp-back-upschema].", [short, long]) == "Nightly."


def test_truncated_slug_matching_two_snippets_is_stripped() -> None:
    sibling = _snippet("fs-2-0", f"{HTML_TITLE.rsplit('—', 1)[0]}— Declaraties")
    assert normalize_answer("Zie [dijkzicht-conserven-b-v-fictief…].", [TRAVEL, sibling]) == (
        "Zie."
    )


def test_bare_ids_give_no_names() -> None:
    assert normalize_answer("Text [acme-back-upschema-html].", ["fs-0-0"]) == "Text."


def test_stripped_slugs_are_reported_once_in_order() -> None:
    raw = "[b-c-d] one [a-b-c] two [b-c-d] three [dijkzicht-back-upschema]"
    repaired = repair_answer(raw, [BACKUP])
    assert repaired.text == " one two three [fs-0-0]"
    assert repaired.stripped == ["b-c-d", "a-b-c"]
    assert repaired.mapped == 1


@pytest.mark.parametrize(
    "text",
    [
        "See [see appendix] and [1] and [TODO] and [wiki-setup].",
        "Read [acme-back-upschema](https://docs.example.com/backup) first.",
        "Use [acme-back-upschema][ref] here.",
        "[acme-back-upschema]: https://docs.example.com/backup",
        "Upper [Acme-Back-Upschema] stays.",
        "A range [1...3] and a date [2024-03-15].",
    ],
)
def test_prose_and_link_labels_stay_when_snippets_have_names(text: str) -> None:
    repaired = repair_answer(text, [BACKUP, TRAVEL])
    assert repaired.text == text
    assert repaired.stripped == []


SNIPPETS = [BACKUP, TRAVEL, _snippet("wiki-1", "Onboarding checklist")]
MAPPING_SAMPLES = [
    "Backups run nightly (fs-0-0) [dijkzicht-conserven-bv-back-upschema]. Travel [acme-x-y].",
    f"Pay [{TRUNCATED}] and [{TRUNCATED.replace('…', '...')}] [acme-onboarding-checklist]",
    "Ends [acme-back-upschema]",
    "Link [acme-back-upschema](https://docs.example.com/x) and [a-b-c][ref] [d-e-f]: x",
    "Dots [acme-backup.. and [acme-backup.x] and [acme-back...upschema]\t[zz-yy-xx]",
]


@pytest.mark.parametrize("text", MAPPING_SAMPLES)
def test_answer_filter_maps_like_repair_answer_for_every_split(text: str) -> None:
    expected = repair_answer(text, SNIPPETS)

    def run(pieces: list[str]) -> tuple[str, list[str], int]:
        stream = AnswerFilter(SNIPPETS)
        out = "".join(stream.feed(piece) for piece in pieces) + stream.flush()
        return out, stream.stripped, stream.mapped

    assert run(list(text)) == tuple(expected)
    for cut in range(len(text) + 1):
        assert run([text[:cut], text[cut:]]) == tuple(expected), cut


def test_answer_filter_holds_a_partial_truncation_mark_back() -> None:
    stream = AnswerFilter([BACKUP])
    assert stream.feed("Nightly [acme-..") == "Nightly"
    assert stream.feed(".-back-upschema]") == ""
    assert stream.feed(".") == " [fs-0-0]."
    assert stream.flush() == ""
    assert stream.mapped == 1


def test_slug_mapping_runs_in_linear_time() -> None:
    n = 20_000
    snippets = [
        _snippet(
            f"fs-{i}-0",
            f"document-number-{i}.html",
            text="\n".join(f"## Section heading {i} {j}" for j in range(20)),
        )
        for i in range(50)
    ]
    answers = [
        "".join(f"[acme-distinct-slug-{i}] " for i in range(n)),
        "".join(f"[abcd-efgh-{i}…ijkl-mnop] " for i in range(n)),
        "".join(f"[document-number-{i % 50}-…-html] " for i in range(n)),
        "[" + "ab-" * n + "…",  # unclosed truncated slug
        "[a-b-…-c]" * n,
    ]
    started = time.perf_counter()
    for answer in answers:
        repair_answer(answer, snippets)
        stream = AnswerFilter(snippets)
        for start in range(0, len(answer), 7):
            stream.feed(answer[start : start + 7])
        stream.flush()
    assert time.perf_counter() - started < 5.0
