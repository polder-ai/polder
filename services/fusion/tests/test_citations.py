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
    strip_invalid,
    validate,
)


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
