"""Tests for polder_sdk.structure_chunks: heading paths and tables in chunks (#297)."""

from __future__ import annotations

import time

import pytest

from polder_sdk.diagram_chunks import chunk_text
from polder_sdk.structure_chunks import (
    CHUNK_CONTEXT_FIELD,
    MAX_PATH_CHARS,
    StructuredChunk,
    chunk_with_paths,
    context_lines,
    keyword_text,
    split_header,
)

GRAINS = "Prices \u203a Grains"


def _paths(text: str, extension: str, max_chars: int = 400, **kwargs: int) -> list[tuple[str, str]]:
    return [(c.body, c.path) for c in chunk_with_paths(text, extension, max_chars, **kwargs)]


# --- headings ------------------------------------------------------------------------------------


def test_a_heading_joins_the_text_after_it_and_names_all_text_below_it() -> None:
    text = "Before.\n\n# Prices\n\nIntro.\n\n## Grains\n\nFirst.\n\nSecond.\n\n# Terms\n\nLast."

    assert _paths(text, "docx") == [
        ("Before.", ""),
        ("# Prices\n\nIntro.", "Prices"),
        ("## Grains\n\nFirst.", GRAINS),
        ("Second.", GRAINS),
        ("# Terms\n\nLast.", "Terms"),
    ]


def test_headings_without_text_between_them_stay_together() -> None:
    assert _paths("# Prices\n\n## Grains\n\nText.\n\n## Oils", "md") == [
        ("# Prices\n\n## Grains\n\nText.", GRAINS),
        ("## Oils", "Prices \u203a Oils"),
    ]


def test_a_list_of_headings_is_not_held_back_for_the_text_after_it() -> None:
    headings = [f"# Chapter {n} about something" for n in range(40)]
    chunks = chunk_with_paths("\n\n".join([*headings, "Text."]), "docx", 400)

    assert len(chunks) > 5
    assert max(len(chunk.body) for chunk in chunks) <= 400
    assert chunks[-1].path == "Chapter 39 about something"


def test_heading_lines_inside_a_pdf_page_cut_it_and_repeat_the_page_marker() -> None:
    text = "[page 1]\n# Prices\nIntro.\n## Grains\nWheat.\n\n[page 2]\nBarley.\n## Oils\nOlive."

    assert chunk_with_paths(text, "pdf", 400) == [
        StructuredChunk("[page 1]\n# Prices\nIntro.", "Prices", 0),
        StructuredChunk("[page 1]\n## Grains\nWheat.", GRAINS, 9),
        StructuredChunk("[page 2]\nBarley.", GRAINS, 0),
        StructuredChunk("[page 2]\n## Oils\nOlive.", "Prices \u203a Oils", 9),
    ]


def test_a_packed_page_reads_as_the_page_did_and_has_the_shared_path() -> None:
    text = "[page 1]\n# Prices\nIntro.\n## Grains\nWheat.\n## Oils\nOlive."

    assert chunk_with_paths(text, "pdf", 400, pack_chars=300) == [
        StructuredChunk(text, "Prices", 0)
    ]


def test_packing_never_loses_a_heading_that_is_not_in_the_text() -> None:
    long = "Wheat. " * 40
    text = f"# Prices\n\n## Grains\n\n{long}\n\nBarley.\n\n## Oils\n\nOlive.\n\n# Terms\n\nNet."

    assert _paths(text, "md", pack_chars=250) == [
        (f"# Prices\n\n## Grains\n\n{long.strip()}", GRAINS),
        ("Barley.", GRAINS),  # with "Oils" it would be under "Prices" alone
        ("## Oils\n\nOlive.", "Prices \u203a Oils"),
        ("# Terms\n\nNet.", "Terms"),
    ]
    small = "# Prices\n\nIntro.\n\n## Grains\n\nWheat.\n\n# Terms\n\nNet."
    assert _paths(small, "md", pack_chars=250) == [(small, "")]


def test_html_and_sheet_markers_are_headings_of_their_file_types_only() -> None:
    assert _paths("[h1] Prices\nIntro.\n\n[h2] Grains\nWheat.", "html") == [
        ("[h1] Prices\nIntro.", "Prices"),
        ("[h2] Grains\nWheat.", GRAINS),
    ]
    assert _paths("[sheet: Grains]\na | 1\n\n[sheet: Oils]\nb | 2", "xlsx") == [
        ("[sheet: Grains]\na | 1", "Grains"),
        ("[sheet: Oils]\nb | 2", "Oils"),
    ]
    for text, extension in (("[h1] A\n\nb", "docx"), ("# A\n\nb", "xlsx"), ("# A\n\nb", "txt")):
        assert {path for _, path in _paths(text, extension)} == {""}


def test_underlined_markdown_headings_and_their_markup() -> None:
    text = (
        "Our *Prices*\n============\n\nIntro.\n\n[Grains](https://example.com/x) \\& **more**\n"
        "------\n\nWheat.\n\n### Deep \\_one\\_ ###\n\nEnd."
    )

    assert [path for _, path in _paths(text, "md")] == [
        "Our Prices",
        "Our Prices \u203a Grains & more",
        "Our Prices \u203a Grains & more \u203a Deep _one_",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "First line\nsecond line\n---\n\nAfter.",  # more than one line: a rule, not a heading
        "- an item\n---\n\nAfter.",
        "---\ntitle: Notes\n# comment: x\n---\n\nAfter.",  # front matter
        "```sh\n# a comment\n\n# another\n```\n\nAfter.",
        "```sh\n# a comment\n\n# no closing fence",
        "#hashtag\n\n#1 priority",
    ],
)
def test_what_is_no_markdown_heading(text: str) -> None:
    assert _paths(text, "md") == [(body, "") for body in chunk_text(text, 400)]


def test_a_fence_without_an_end_hides_no_headings_of_a_word_file() -> None:
    assert _paths("```\n\n# Prices\n\nText.", "docx")[-1] == ("# Prices\n\nText.", "Prices")


def test_a_column_named_with_a_hash_is_no_heading() -> None:
    table = "# | Name | Price\n1 | Grain | 14\n2 | Oil | 9"

    assert _paths(table, "docx") == [(table, "")]


def test_images_after_the_text_are_not_part_of_the_last_section() -> None:
    text = "# Prices\n\nText.\n\n[image: a.png \u2014 chart]\n\n[image: b.png]"

    assert _paths(text, "docx", pack_chars=300) == [
        ("# Prices\n\nText.", "Prices"),
        ("[image: a.png \u2014 chart]\n\n[image: b.png]", ""),
    ]
    # In a page that was converted to Markdown an image stands where it belongs.
    assert _paths(text, "md", pack_chars=300) == [(text, "Prices")]


def test_an_image_marker_in_a_heading_stays_out_of_the_path() -> None:
    assert _paths("## Prices [image: a.png \u2014 x]\n\nText.", "md")[0][1] == "Prices"


def test_a_long_path_keeps_its_deepest_levels_on_one_line() -> None:
    levels = [f"{'#' * n} Level {n} {'x' * 40}" for n in range(1, 6)]
    ((_, path),) = _paths("\n\n".join([*levels, "Text."]), "md", 4000)

    assert len(path) <= MAX_PATH_CHARS
    assert path.startswith("\u2026 \u203a Level ")
    assert path.endswith(f"Level 5 {'x' * 40}")
    ((_, path),) = _paths(f"# {'y' * 300}\n\nText.", "md", 4000)
    assert len(path) == MAX_PATH_CHARS


def test_a_diagram_stays_whole_under_its_heading() -> None:
    diagram = "```mermaid\nerDiagram\n  A ||--o{ B : has\n\n  B ||--|| C : is\n```"
    text = f"# Schema\n\n{diagram}\n\nAfter."

    assert _paths(text, "md", 40, diagram_max_chars=6000) == [
        (f"# Schema\n\n{diagram}", "Schema"),
        ("After.", "Schema"),
    ]


# --- tables --------------------------------------------------------------------------------------


def _table(rows: int) -> list[str]:
    return [f"Grain {n:03d} |  | {n}.50" for n in range(rows)]


@pytest.mark.parametrize("extension", ["docx", "md", "pdf"])
@pytest.mark.parametrize("gap", ["\n", "\n\n"])
def test_a_very_long_heading_stays_out_of_the_table_below_it(extension: str, gap: str) -> None:
    rows = [f"item{n} | {n}.00" for n in range(300)]
    text = f"[page 1]\n# {'word ' * 2000}{gap}" + "\n".join(rows)

    chunks = chunk_with_paths(text, extension, 2000, 200, 1200, 6000)

    assert max(len(chunk.body) for chunk in chunks) <= 2000
    assert all(chunk.path.startswith("word word") for chunk in chunks[1:])
    joined = "\n".join(chunk.body for chunk in chunks)
    assert [row for row in rows if row not in joined] == []


def test_a_very_long_heading_stays_out_of_the_diagram_below_it() -> None:
    diagram = "```mermaid\ngraph TD\n  A-->B\n```"

    chunks = chunk_with_paths(f"# {'word ' * 2000}\n\n{diagram}", "md", 2000, 200, 0, 6000)

    assert max(len(chunk.body) for chunk in chunks) <= 2000
    assert chunks[-1].body == diagram


def test_a_long_table_is_cut_between_rows_and_repeats_its_header_row() -> None:
    header, rows = "Item | Code | Price", _table(60)
    text = "\n".join(["[sheet: Grains]", "Price list 2026", header, *rows])

    chunks = chunk_with_paths(text, "xlsx", 400, 50)

    assert chunks[0].body.startswith(f"[sheet: Grains]\nPrice list 2026\n{header}\n{rows[0]}\n")
    assert len(chunks) > 3
    for chunk in chunks[1:]:
        assert chunk.body.startswith(f"{header}\nGrain ")
        assert chunk.repeated == len(header) + 1
    assert all(len(chunk.body) <= 400 and chunk.path == "Grains" for chunk in chunks)
    assert "\n".join(chunk.body[chunk.repeated :] for chunk in chunks) == text


def test_a_markdown_header_row_is_repeated_with_its_rule() -> None:
    header = "| Item | 2025 | 2026 |\n| --- | --- | --- |"
    rows = [f"| Grain {n:03d} | {n} | {n} |" for n in range(40)]

    chunks = chunk_with_paths("\n".join(["Our prices:", header, *rows]), "md", 400)

    assert len(chunks) > 2
    assert all(chunk.body.startswith(f"{header}\n| Grain ") for chunk in chunks[1:])


def test_a_first_row_with_figures_is_data_and_is_not_repeated() -> None:
    rows = [f"Grain {n:03d} | EUR {n}.50 | 14 kg" for n in range(60)]
    text = "\n".join(rows)

    chunks = chunk_with_paths(text, "docx", 400)

    assert "\n".join(chunk.body for chunk in chunks) == text
    assert not any(chunk.repeated for chunk in chunks)


def test_a_line_that_did_not_fit_the_table_stays_between_its_rows() -> None:
    rows = _table(40)
    rows[20] = "Grain 020 100020 14.00"
    text = "\n".join(["Item | Code | Price", *rows])

    chunks = chunk_with_paths(text, "pdf", 400)

    assert "\n".join(chunk.body[chunk.repeated :] for chunk in chunks) == text


def test_a_row_longer_than_a_chunk_is_cut_and_nothing_is_lost() -> None:
    long_row = "Note | " + " ".join(f"word{n}" for n in range(200))
    text = "\n".join(["Item | Remark", "Grain | fine", long_row, "Oil | fine"])

    chunks = chunk_with_paths(text, "docx", 400)

    assert all(len(chunk.body) <= 400 for chunk in chunks)
    joined = " ".join(chunk.body[chunk.repeated :] for chunk in chunks)
    assert joined.split() == text.split()


def test_two_parts_of_a_table_that_fit_one_chunk_have_one_header_row() -> None:
    text = "\n".join(["Item | Code | Price", *_table(30)])

    (chunk,) = chunk_with_paths(text, "docx", 400, pack_chars=5000)

    assert chunk.body == text


# --- a text without structure ---------------------------------------------------------------------


PLAIN = [
    "One.\n\nTwo.\n\n\n\n  Three.  \n\n   \n\nFour\n  \nstill four.",
    "Para. " * 200 + "\n\n" + "Another one. " * 100 + "\n\nShort.",
    "[page 1]\nSome text.\n\n[page 2]\nMore text.\n[image: a.png \u2014 words]\n\n[page 3]",
    "a | b\n1 | 2\n\nText after a short table.",
    "Intro\n\n```mermaid\nerDiagram\n\n  A ||--|| B : is\n```\n\nOutro",
    "",
]


@pytest.mark.parametrize("extension", ["md", "docx", "pdf", "html", "xlsx", "txt", "", ".PDF"])
@pytest.mark.parametrize("text", PLAIN)
def test_the_chunks_are_those_of_chunk_text(text: str, extension: str) -> None:
    for sizes in ((400, 50, 0, 6000), (400, 50, 300, 6000), (0, 0, 0, 0), (100, 0, 60, 0)):
        chunks = chunk_with_paths(text, extension, *sizes)
        assert [chunk.body for chunk in chunks] == chunk_text(text, *sizes)
        assert not any(chunk.path or chunk.repeated for chunk in chunks)


@pytest.mark.parametrize(
    "text",
    [
        "```a b\n" * 30_000,
        "[" * 200_000,
        "# " + " " * 200_000 + "x",
        "a | b\n" + "-" * 200_000 + "x\n" + "c | d\n" * 100,
        "9" * 200_000 + " | 1\n" + "1 | 2\n" * 100,
        "# " + "[*_`" * 50_000,
    ],
)
@pytest.mark.parametrize("extension", ["md", "docx"])
def test_a_hostile_text_takes_no_long_time(text: str, extension: str) -> None:
    started = time.monotonic()
    chunk_with_paths(text, extension, 2000, 200, 1200)
    assert time.monotonic() - started < 5


# --- the header of a chunk ------------------------------------------------------------------------


@pytest.mark.parametrize(("extension", "path"), [("docx", "Terms"), ("txt", "")])
def test_a_packed_chunk_fits_together_with_its_header(extension: str, path: str) -> None:
    """The header is embedded too; past the input window the end of the text is lost."""
    text = "# Terms\n\n" + "\n\n".join(f"Line {n} of the list." for n in range(200))

    def header(at: str) -> str:
        return f"### {'a long name ' * 10}\n{at}\n\n"

    chunks = chunk_with_paths(
        text, extension, 2000, 0, 600, header_chars=lambda at: len(header(at))
    )

    assert {chunk.path for chunk in chunks} == {path}
    sizes = [len(header(chunk.path) + chunk.body) for chunk in chunks]
    assert max(sizes) <= 600
    assert min(sizes[:-1]) > 550


def test_a_header_leaves_at_least_half_of_the_packed_size_for_the_text() -> None:
    text = "\n\n".join(f"Line {n:03} of the list." for n in range(100))

    chunks = chunk_with_paths(text, "docx", 2000, 0, 600, header_chars=lambda _path: 5000)

    assert 250 < max(len(chunk.body) for chunk in chunks) <= 300


def test_the_header_is_told_from_the_text() -> None:
    context = context_lines(GRAINS, "2026-03-01")
    assert context == f"Section: {GRAINS}\nDate: 2026-03-01"
    header = f"### list.pdf\n{context}\n\n"
    record = {"title": "list.pdf", "chunk": f"{header}Wheat.", CHUNK_CONTEXT_FIELD: context}

    assert split_header(record) == (header, "Wheat.")
    assert split_header({"title": "", "chunk": "Wheat."}) == ("", "Wheat.")
    # A record from before the field, whose text happens to look like a header line.
    old = {"title": "list.pdf", "chunk": "### list.pdf\n\nDate: 2026-03-01\n\nWheat."}
    assert split_header(old) == ("### list.pdf\n\n", "Date: 2026-03-01\n\nWheat.")


def test_keyword_search_does_not_see_the_date_line() -> None:
    def text(title: str, path: str, date: str, body: str = "Date: 2026-03-01\n\nWheat.") -> str:
        context = context_lines(path, date)
        header = "\n".join(line for line in (f"### {title}" if title else "", context) if line)
        chunk = f"{header}\n\n{body}" if header else body
        return keyword_text({"title": title, "chunk": chunk, CHUNK_CONTEXT_FIELD: context})

    body = "Date: 2026-03-01\n\nWheat."  # the text's own date stays
    assert text("a.pdf", GRAINS, "2026-03-01") == f"### a.pdf\nSection: {GRAINS}\n\n{body}"
    assert text("a.pdf", "", "2026-03-01") == f"### a.pdf\n\n{body}"
    assert text("", GRAINS, "") == f"Section: {GRAINS}\n\n{body}"
    assert text("", "", "2026-03-01") == body
    old = {"title": "a.pdf", "chunk": f"### a.pdf\n\n{body}"}
    assert keyword_text(old) == old["chunk"]
    # Confluence keeps a document's labels in ``context``: another field, left alone.
    assert keyword_text({**old, "context": {"labels": ["prices"]}}) == old["chunk"]
