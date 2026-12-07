"""Built-in .doc/.xls readers: happy paths, unsupported formats, hostile input, routing.

Every file is built in the test (tests/legacy_office_builders.py): no binary fixture, no
word processor. The hostile-input tests corrupt one field of a valid file at a time.
"""

import contextlib
import datetime as dt
import importlib.util
import logging
import pickle
import random
import struct
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    PARSER_METHODS,
    PROJECT_EXTENSIONS,
    ParserExtensionConfig,
    ParsersConfig,
    load_config,
)
from polder_agent_filesystem.processor import legacy_office, parser_registry
from polder_agent_filesystem.processor.legacy_office import LegacyCorrupt, LegacyUnsupported
from polder_agent_filesystem.processor.parser_registry import (
    EmptyContentError,
    OversizedError,
    ParseError,
    UnsupportedFormatError,
    extract_document,
    sniff_matches_extension,
)


def _load_builders():
    path = Path(__file__).with_name("legacy_office_builders.py")
    spec = importlib.util.spec_from_file_location("legacy_office_builders", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


b = _load_builders()

read_doc = legacy_office.read_doc_text
read_xls = legacy_office.read_xls_text


def _parsers(**methods: str) -> ParsersConfig:
    return ParsersConfig(
        extensions={
            "doc": ParserExtensionConfig(enabled=True, method=methods.get("doc", "native")),
            "xls": ParserExtensionConfig(
                enabled=True, method=methods.get("xls", "native"), max_rows_per_sheet=100
            ),
            "docx": ParserExtensionConfig(enabled=True),
            "xlsx": ParserExtensionConfig(enabled=True, max_rows_per_sheet=100),
        }
    )


def _with(streams: dict[str, bytes], name: str, offset: int, fmt: str, *values: int):
    """``streams`` with one packed field of stream ``name`` overwritten."""
    data = bytearray(streams[name])
    struct.pack_into(fmt, data, offset, *values)
    return {**streams, name: bytes(data)}


def _doc(tmp_path: Path, story="Hello", name="a.doc", **kw) -> Path:
    return b.build_doc(tmp_path / name, story, **kw)


# --- .doc: what the reader returns -------------------------------------------


def test_a_compressed_story_reads_as_blank_line_separated_paragraphs(tmp_path):
    path = _doc(tmp_path, "First paragraph\rSecond paragraph\r")
    assert read_doc(path) == "First paragraph\n\nSecond paragraph"


def test_cp1252_text_decodes_in_compressed_pieces(tmp_path):
    assert read_doc(_doc(tmp_path, "Price: €5, café")) == "Price: €5, café"


def test_a_story_outside_cp1252_is_written_and_read_as_utf16(tmp_path):
    text = "Grüße ✓ 日本"
    streams = b.doc_streams(text)
    # The builder picked UTF-16: the compressed flag is off in the one piece descriptor.
    clx = streams["1Table"]
    assert struct.unpack_from("<I", clx, 5 + 8 + 2)[0] & 0x40000000 == 0
    assert read_doc(b.build_cfb(tmp_path / "u.doc", streams)) == text


def test_compressed_and_unicode_pieces_read_in_order(tmp_path):
    story = [("Plain ", True), ("Uni ✓ ", False), ("plain again", True)]
    assert read_doc(_doc(tmp_path, story)) == "Plain Uni ✓ plain again"


def test_only_the_main_story_is_read(tmp_path):
    path = _doc(tmp_path, "Body text", footer="FOOTNOTE TEXT")
    assert read_doc(path) == "Body text"


def test_ccp_text_cuts_a_piece_in_the_middle(tmp_path):
    assert read_doc(_doc(tmp_path, "Hello world", ccp_text=5)) == "Hello"


def test_table_cells_and_rows(tmp_path):
    path = _doc(tmp_path, "Before\rName\x07Qty\x07\x07Apple\x073\x07\x07After\r")
    assert read_doc(path) == "Before\n\nName | Qty\nApple | 3\nAfter"


@pytest.mark.parametrize(
    ("story", "expected"),
    [
        ("Total: \x13 SUM(ABOVE) \x1442\x15 items", "Total: 42 items"),
        (
            'See \x13 HYPERLINK "https://example.com/" \x14\x13 REF x \x14Example\x15\x15 now',
            "See Example now",
        ),
        ("A\x13 PAGE \x15B", "AB"),
        ("A\x15B\x14C", "ABC"),
        ("\x13 IF \x13 NAME \x14hidden\x15 > 0 \x14shown\x15", "shown"),
    ],
)
def test_fields_keep_the_result_and_drop_the_instruction(tmp_path, story, expected):
    assert read_doc(_doc(tmp_path, story)) == expected


def test_control_characters(tmp_path):
    path = _doc(tmp_path, "a\x0bb\x0cc\xa0d\x1ee\x01f\x08g\x1fh")
    assert read_doc(path) == "a\nb\n\nc d-efgh"


def test_fields_nest_up_to_the_limit(tmp_path):
    depth = legacy_office.FIELD_DEPTH
    story = "\x13 x \x14" * depth + "deep" + "\x15" * depth
    assert read_doc(_doc(tmp_path, story)) == "deep"


# --- .doc: tracked deletions ---------------------------------------------------


def _span(story: str, part: str) -> tuple[int, int]:
    first = story.index(part)
    return first, first + len(part)


def _deleted(story: str, *parts: str, props: bytes = b.SPRM_DELETED) -> list:
    return [(*_span(story, part), props) for part in parts]


def test_text_that_word_tracks_as_deleted_is_not_read(tmp_path):
    story = "Keep this. Gone words. Keep that.\r"
    path = _doc(tmp_path, story, formatting=_deleted(story, "Gone words. "))
    assert read_doc(path) == "Keep this. Keep that."


def test_deleted_text_is_dropped_from_compressed_and_unicode_pieces(tmp_path):
    pieces = [("Alpha cut one. ", True), ("Beta ✓ cut two. ", False), ("Gamma end.\r", True)]
    story = "".join(text for text, _ in pieces)
    # One run runs from the first piece into the second, the other sits inside the second.
    formatting = [
        (6, 22, b.SPRM_DELETED),  # "cut one. Beta ✓ " (the check mark is a UTF-16 piece)
        *_deleted(story, "cut two. "),
    ]
    path = _doc(tmp_path, pieces, formatting=formatting)
    assert read_doc(path) == "Alpha Gamma end."


@pytest.mark.parametrize("second_compressed", [True, False])
def test_a_deletion_in_the_first_piece_leaves_the_next_piece_whole(tmp_path, second_compressed):
    """For the second piece, the lookup finds the deleted run of the first, which ends before
    the piece starts: its slice end came out negative and blanked the piece from the far end."""
    pieces = [
        ("Gone kept text one. ", True),
        ("Second piece keeps all of this visible text.", second_compressed),
    ]
    path = _doc(tmp_path, pieces, formatting=[(0, 5, b.SPRM_DELETED)])
    assert read_doc(path) == "kept text one. Second piece keeps all of this visible text."


def test_the_toggle_values_of_the_deletion_property(tmp_path):
    story = "a-on b-off c-style d-opposite e-end"
    parts = {"b-off ": 0x00, "c-style ": 0x80, "a-on ": 0x01, "d-opposite ": 0x81}
    formatting = [
        (*_span(story, part), struct.pack("<HB", 0x0800, value))
        for part, value in sorted(parts.items(), key=lambda item: story.index(item[0]))
    ]
    assert read_doc(_doc(tmp_path, story, formatting=formatting)) == "b-off c-style e-end"


def test_other_properties_around_the_deletion_are_stepped_over(tmp_path):
    story = "kept, deleted, kept"
    props = (
        struct.pack("<HB", 0x0835, 1)  # one-byte operand
        + struct.pack("<HH", 0x4A43, 24)  # two-byte operand
        + struct.pack("<HI", 0x6870, 0xFF0000)  # four-byte operand
        + struct.pack("<HB2s", 0xCA47, 2, b"ab")  # variable size
        + b.SPRM_DELETED
        + struct.pack("<HB", 0x0835, 0)
    )
    path = _doc(tmp_path, story, formatting=_deleted(story, ", deleted", props=props))
    assert read_doc(path) == "kept, kept"


def test_a_later_property_switches_the_deletion_off_again(tmp_path):
    story = "stays here"
    props = b.SPRM_DELETED + struct.pack("<HB", 0x0800, 0)
    assert read_doc(_doc(tmp_path, story, formatting=_deleted(story, "stays", props=props))) == (
        story
    )


def test_hidden_text_is_still_read_like_the_docx_parser_does(tmp_path):
    story = "visible hidden visible"
    path = _doc(
        tmp_path, story, formatting=_deleted(story, "hidden", props=struct.pack("<HB", 0x0802, 1))
    )
    assert read_doc(path) == story


def test_deleted_runs_across_several_formatting_pages(tmp_path):
    words = [f"w{i:02d}" for i in range(40)]
    story = " ".join(words) + "\r"
    formatting = [(*_span(story, w), b.SPRM_DELETED) for w in words[1::2]]  # every second word
    path = _doc(tmp_path, story, formatting=formatting, page_runs=7)
    assert read_doc(path) == "  ".join(words[0::2])


def test_paragraph_marks_inside_a_deleted_run_stay(tmp_path):
    story = "One\rdeleted\rTwo\r"
    path = _doc(tmp_path, story, formatting=_deleted(story, "deleted\r"))
    assert read_doc(path) == "One\n\nTwo"


def test_field_marks_inside_a_deleted_run_stay_so_fields_stay_balanced(tmp_path):
    """Were the separator blanked with the text, the field would never leave its instruction
    and its result would be lost with it."""
    story = "a  PAGE 2 b"
    path = _doc(tmp_path, story, formatting=_deleted(story, "PAGE 2"))
    assert read_doc(path) == "a  b"  # the instruction and the deleted result both go
    path = _doc(tmp_path, story, formatting=_deleted(story, ""))
    assert read_doc(path) == "a 2 b"


def _damaged_formatting(streams: dict[str, bytes], how: str) -> dict[str, bytes]:
    word, table = bytearray(streams["WordDocument"]), bytearray(streams["1Table"])
    page = len(word) - 512
    plc = struct.unpack_from("<I", word, b.OFF_FC_BTE_CHPX)[0]
    if how == "no-runs":
        word[page + 511] = 0
    elif how == "too-many-runs":
        word[page + 511] = 200
    elif how == "bad-table-size":
        struct.pack_into("<I", word, b.OFF_FC_BTE_CHPX + 4, 13)
    elif how == "table-outside":
        struct.pack_into("<I", word, b.OFF_FC_BTE_CHPX, len(table) + 1)
    elif how == "page-outside":
        struct.pack_into("<I", table, plc + 8, 0x3FFFFF)  # the page number
    elif how == "runs-go-back":
        struct.pack_into("<I", word, page + 4, 1)
    elif how == "properties-outside":
        word[page + 4 * 4 + 1] = 254  # the deleted run's offset to its properties
    elif how == "property-too-long":
        top = word[page + 4 * 4 + 1] * 2
        word[page + top] = 200
    return {"WordDocument": bytes(word), "1Table": bytes(table)}


@pytest.mark.parametrize(
    "how",
    [
        "no-runs",
        "too-many-runs",
        "bad-table-size",
        "table-outside",
        "page-outside",
        "runs-go-back",
        "properties-outside",
        "property-too-long",
    ],
)
def test_a_damaged_formatting_table_costs_the_deletions_not_the_document(tmp_path, caplog, how):
    story = "Keep this. Gone words. Keep that.\r"
    streams = b.doc_streams(story, formatting=_deleted(story, "Gone words. "))
    assert read_doc(_corrupt(tmp_path / "ok.doc", streams)) == "Keep this. Keep that."
    path = _corrupt(tmp_path / "bad.doc", _damaged_formatting(streams, how))
    with caplog.at_level(logging.DEBUG, logger="filesystem.legacy_office"):
        text = read_doc(path)
    assert text == "Keep this. Gone words. Keep that."
    messages = [r.getMessage() for r in caplog.records if r.name == "filesystem.legacy_office"]
    assert any("formatting unreadable" in m for m in messages)
    assert not any("Gone" in m for m in messages), "a log line names structure, never content"


def test_formatting_pages_above_the_limit_are_not_read(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_office, "DOC_MAX_CHPX_PAGES", 1)
    story = "One two three four\r"
    formatting = _deleted(story, "two ", "four")
    assert read_doc(_doc(tmp_path, story, formatting=formatting, page_runs=2)) == story.strip()


def test_a_huge_deleted_unicode_run_ends_in_bounded_time(tmp_path):
    story = "✓" * 300_000
    path = _doc(tmp_path, story, formatting=[(0, len(story), b.SPRM_DELETED)])
    started = time.perf_counter()
    assert read_doc(path) == ""
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("flags", [0x0000, 0x0200])
def test_both_table_streams_are_found(tmp_path, flags):
    streams = b.doc_streams("Via the table stream", flags=flags)
    assert ("1Table" in streams) == bool(flags)
    assert read_doc(b.build_cfb(tmp_path / "t.doc", streams)) == "Via the table stream"


def test_property_records_and_an_offset_in_the_clx_are_skipped(tmp_path):
    path = _doc(tmp_path, "Found it", prcs=[b"\x00" * 7, b"\x01" * 3], clx_offset=24)
    assert read_doc(path) == "Found it"


def test_a_story_in_regular_sectors_and_one_in_the_mini_stream_both_read(tmp_path):
    long = "word " * 3000  # WordDocument well past the 4096-byte mini stream cutoff
    assert read_doc(_doc(tmp_path, long, name="long.doc")) == long.strip()
    assert read_doc(_doc(tmp_path, "tiny", name="tiny.doc")) == "tiny"


def test_the_character_limit_cuts_the_story(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_office, "DOC_MAX_CHARS", 10)
    assert read_doc(_doc(tmp_path, "a" * 100)) == "a" * 10


# --- .doc: formats that are refused -------------------------------------------


def test_word_6_and_95_are_unsupported(tmp_path):
    path = _doc(tmp_path, "old", nfib=0x0065)
    with pytest.raises(LegacyUnsupported) as excinfo:
        read_doc(path)
    assert excinfo.value.reason == "word-6/95"


@pytest.mark.parametrize("flags", [0x0300, 0x8200])
def test_an_encrypted_or_obfuscated_doc_is_unsupported(tmp_path, flags):
    with pytest.raises(LegacyUnsupported) as excinfo:
        read_doc(_doc(tmp_path, "secret", flags=flags))
    assert excinfo.value.reason == "encrypted"


def test_the_registry_reports_unsupported_doc_files_with_their_reason(tmp_path):
    cases = {
        "word-6/95": _doc(tmp_path, "x", nfib=0x0065, name="w95.doc"),
        "encrypted": _doc(tmp_path, "x", flags=0x0300, name="enc.doc"),
    }
    for reason, path in cases.items():
        with pytest.raises(UnsupportedFormatError) as excinfo:
            extract_document(str(path), "doc", _parsers())
        assert excinfo.value.reason == reason
        assert str(excinfo.value).startswith("unsupported format: ")


def test_rtf_and_html_saved_as_doc_are_unsupported(tmp_path):
    rtf = tmp_path / "r.doc"
    rtf.write_bytes(b"{\\rtf1\\ansi Hello}")
    html = tmp_path / "h.doc"
    html.write_bytes(b"\xef\xbb\xbf  <HTML><body>Hello</body></HTML>")
    word2 = tmp_path / "w2.doc"
    word2.write_bytes(b"\xdb\xa5" + b"\x00" * 100)
    for path, reason in ((rtf, "rtf"), (html, "html"), (word2, "word-6/95")):
        with pytest.raises(UnsupportedFormatError) as excinfo:
            extract_document(str(path), "doc", _parsers())
        assert excinfo.value.reason == reason


def test_an_encrypted_ooxml_package_is_unsupported_under_every_extension(tmp_path):
    streams = {"EncryptionInfo": b"\x04\x00\x04\x00" * 8, "EncryptedPackage": b"\x01" * 64}
    for ext in ("docx", "xlsx", "doc", "xls"):
        path = b.build_cfb(tmp_path / f"enc.{ext}", streams)
        with pytest.raises(UnsupportedFormatError) as excinfo:
            extract_document(str(path), ext, _parsers())
        assert excinfo.value.reason == "encrypted"


def test_unsupported_errors_are_parse_errors_that_survive_a_process_pool(tmp_path):
    error = parser_registry._unsupported("encrypted")
    assert isinstance(error, ParseError)
    copy = pickle.loads(pickle.dumps(error))
    assert (str(copy), copy.reason) == (str(error), "encrypted")


# --- .doc: routing in the registry --------------------------------------------


def test_the_native_doc_reader_is_the_default_and_harvests_no_images(tmp_path, monkeypatch):
    def _no_soffice(*_a, **_k):
        raise AssertionError("LibreOffice must not run for method native")

    monkeypatch.setattr(parser_registry.subprocess, "run", _no_soffice)
    parsers = _parsers()
    parsers.libreoffice_path = str(Path(sys.executable))  # configured, but not asked for
    parsed = extract_document(str(_doc(tmp_path, "Gateway notes\r")), "doc", parsers)
    assert parsed.text == "Gateway notes"
    assert parsed.media == []


def test_a_docx_named_doc_goes_to_the_docx_parser(tmp_path):
    import docx

    document = docx.Document()
    document.add_paragraph("Really a docx")
    path = tmp_path / "really-docx.doc"
    document.save(str(path))
    assert extract_document(str(path), "doc", _parsers()).text == "Really a docx"


def test_an_xlsx_named_xls_goes_to_the_xlsx_parser(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["really", "xlsx"])
    path = tmp_path / "really-xlsx.xls"
    wb.save(str(path))
    assert "really | xlsx" in extract_document(str(path), "xls", _parsers()).text


def test_a_compound_file_without_a_word_stream_is_a_parse_error(tmp_path):
    path = b.build_xls(tmp_path / "sheet.doc", {"S": [["a"]]})
    with pytest.raises(ParseError, match="WordDocument") as excinfo:
        extract_document(str(path), "doc", _parsers())
    assert not isinstance(excinfo.value, UnsupportedFormatError)


def test_random_bytes_named_doc_are_a_parse_error(tmp_path):
    path = tmp_path / "noise.doc"
    path.write_bytes(bytes(range(256)) * 4)
    with pytest.raises(ParseError):
        extract_document(str(path), "doc", _parsers())


def test_an_empty_story_is_empty_content(tmp_path):
    with pytest.raises(EmptyContentError):
        extract_document(str(_doc(tmp_path, "\r\x07\x07 \r")), "doc", _parsers())


@pytest.mark.parametrize("ext", ["doc", "xls"])
def test_the_per_extension_size_cap_applies(tmp_path, ext):
    path = _doc(tmp_path, "x") if ext == "doc" else b.build_xls(tmp_path / "a.xls", {"S": [["x"]]})
    path.write_bytes(path.read_bytes() + b"\0" * 1_100_000)  # trailing bytes after the container
    parsers = _parsers()
    parsers.extensions[ext].max_bytes_mb = 1
    with pytest.raises(OversizedError):
        extract_document(str(path), ext, parsers)


# --- LibreOffice is opt-in ----------------------------------------------------


@pytest.fixture
def lo_warning_reset(monkeypatch):
    monkeypatch.setattr(parser_registry, "_LO_MISSING_LOGGED", False)


@pytest.mark.parametrize(
    ("path_value", "wording"), [("", "empty"), ("no-such-soffice", "not found")]
)
def test_libreoffice_without_a_usable_path_warns_once_and_uses_the_built_in_reader(
    tmp_path, caplog, lo_warning_reset, monkeypatch, path_value, wording
):
    def _no_soffice(*_a, **_k):
        raise AssertionError("no soffice to run")

    monkeypatch.setattr(parser_registry.subprocess, "run", _no_soffice)
    parsers = _parsers(doc="libreoffice", xls="libreoffice")
    parsers.libreoffice_path = path_value
    doc = _doc(tmp_path, "Built-in text")
    xls = b.build_xls(tmp_path / "a.xls", {"S": [["cell"]]})

    with caplog.at_level(logging.WARNING, logger="filesystem.parser"):
        assert extract_document(str(doc), "doc", parsers).text == "Built-in text"
        assert "cell" in extract_document(str(xls), "xls", parsers).text
        extract_document(str(doc), "doc", parsers)

    warnings = [r for r in caplog.records if "libreoffice" in r.getMessage().lower()]
    assert len(warnings) == 1
    assert wording in warnings[0].getMessage()
    assert str(tmp_path) not in warnings[0].getMessage()


def test_libreoffice_with_a_resolvable_path_still_converts(tmp_path, monkeypatch):
    called: list[list[str]] = []

    class _Proc:
        returncode = 1
        stdout = b""
        stderr = b"conversion refused"

    def _run(cmd, **_kw):
        called.append(cmd)
        return _Proc()

    monkeypatch.setattr(parser_registry.subprocess, "run", _run)
    fake = tmp_path / "fake-soffice"
    fake.write_bytes(b"")
    parsers = _parsers(doc="libreoffice")
    parsers.libreoffice_path = str(fake)
    with pytest.raises(ParseError, match="conversion refused"):
        extract_document(str(_doc(tmp_path, "x")), "doc", parsers)
    assert called
    assert called[0][0] == str(fake)


# --- configuration -----------------------------------------------------------

_DOMAINS = (
    'domains:\n  fallback_domain: "GENERAL"\n  known:\n    - key: "GENERAL"\n      name: "G"\n'
)


def _config(tmp_path: Path, extensions: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(_DOMAINS + "parsers:\n  extensions:\n" + extensions, encoding="utf-8")
    return path


def test_the_default_method_is_native():
    assert ParserExtensionConfig().method == "native"
    assert PARSER_METHODS == ("native", "libreoffice")


def test_the_example_config_reads_doc_and_xls_natively():
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    settings = load_config(example)
    assert settings.parsers.extensions["doc"].method == "native"
    assert settings.parsers.extensions["xls"].method == "native"
    # The same per-extension byte cap as the other text formats of the example.
    assert settings.parsers.extensions["doc"].max_bytes_mb == 20
    assert settings.parsers.extensions["xls"].max_bytes_mb == 20


@pytest.mark.parametrize("value", ["libreoffice", " LibreOffice ", "native"])
def test_a_valid_method_loads_and_is_normalized(tmp_path, value):
    settings = load_config(_config(tmp_path, f'    doc:\n      method: "{value}"\n'))
    assert settings.parsers.extensions["doc"].method == value.strip().lower()


@pytest.mark.parametrize("value", ["soffice", "", "Native2"])
def test_an_unknown_method_stops_the_load(tmp_path, value):
    with pytest.raises(ValueError, match=r"parsers\.extensions\.xls\.method.*native.*libreoffice"):
        load_config(_config(tmp_path, f'    xls:\n      method: "{value}"\n'))


def test_projects_may_hold_doc_and_xls(tmp_path):
    assert {"doc", "xls"} <= set(PROJECT_EXTENSIONS)
    path = tmp_path / "config.yaml"
    path.write_text(_DOMAINS + "projects:\n  allowed_extensions: [DOC, xls]\n", encoding="utf-8")
    assert load_config(path).projects.allowed_extensions == ["doc", "xls"]


# --- sniffing (upload and parse checks) ---------------------------------------


def test_the_type_sniff_tells_word_from_excel(tmp_path):
    doc = _doc(tmp_path, "w")
    xls = b.build_xls(tmp_path / "a.xls", {"S": [["x"]]})
    book = b.build_xls(tmp_path / "b.xls", {"S": [["x"]]}, stream_name="Book")
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"not a compound file at all" * 30)
    assert sniff_matches_extension(doc, "doc")
    assert not sniff_matches_extension(xls, "doc")
    assert sniff_matches_extension(xls, "xls")
    assert sniff_matches_extension(book, ".XLS")
    assert not sniff_matches_extension(doc, "xls")
    assert not sniff_matches_extension(junk, "doc")
    assert not sniff_matches_extension(junk, "xls")
    assert not sniff_matches_extension(tmp_path / "missing.doc", "doc")


# --- .xls: what the reader returns -------------------------------------------


def test_sheets_rows_and_empty_cells(tmp_path):
    path = b.build_xls(
        tmp_path / "a.xls",
        {
            "Prices": [["item", "  price  "], [None, None], ["apple", 3], ["", "pear"]],
            "Empty": [[None, ""]],
            "Notes": [["a note"]],
        },
    )
    assert read_xls(path) == (
        "[sheet: Prices]\nitem | price\napple | 3\npear\n\n[sheet: Notes]\na note"
    )


def test_the_book_stream_name_is_read_as_well(tmp_path):
    path = b.build_xls(tmp_path / "a.xls", {"S": [["old name"]]}, stream_name="Book")
    assert read_xls(path) == "[sheet: S]\nold name"


def test_the_row_cap_applies_per_sheet(tmp_path):
    path = b.build_xls(tmp_path / "a.xls", {"S": [[f"row{i}"] for i in range(10)]})
    assert read_xls(path, 3) == "[sheet: S]\nrow0\nrow1\nrow2"


def test_cells_render_like_the_xlsx_reader(tmp_path):
    """Numbers, booleans, errors and dates come out as _read_xlsx_text writes the same cells."""
    from openpyxl import Workbook

    rows = [
        ["text ", 1, 2.5, True, False, "", None, -3, 42.0, 1e20, 0.000001],
        [
            dt.date(2026, 1, 2),
            dt.time(13, 45),
            dt.datetime(2026, 3, 4, 5, 6, 7),
            b.XlsError(7),
            123456789.123,
            "é ü €",
        ],
    ]
    xls = b.build_xls(tmp_path / "a.xls", {"Sheet": rows, "Other": [["z"]]})
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet"
    for row in rows:
        ws.append([c if not isinstance(c, b.XlsError) else "#DIV/0!" for c in row])
    wb.create_sheet("Other").append(["z"])
    xlsx = tmp_path / "a.xlsx"
    wb.save(str(xlsx))

    expected = parser_registry._read_xlsx_text(
        xlsx, ParserExtensionConfig(max_rows_per_sheet=100), data_only=True
    )
    assert "2026-01-02 00:00:00 | 13:45:00 | 2026-03-04 05:06:07 | #DIV/0!" in expected
    assert read_xls(xls, 100) == expected


def test_the_1904_date_system(tmp_path):
    path = b.build_xls(tmp_path / "a.xls", {"S": [[dt.datetime(2026, 5, 6, 7, 8, 9)]]}, datemode=1)
    assert read_xls(path) == "[sheet: S]\n2026-05-06 07:08:09"


# Records for workbooks that use more of BIFF than the builders write by default.
_rec = b.biff_record
_TEXT_RESULT = bytes([0, 0, 0, 0, 0, 0, 0xFF, 0xFF])  # FORMULA result: text, in a STRING


def _result(kind: int, value: int = 0) -> bytes:
    """A FORMULA's non-number result: 1 boolean, 2 error code, 3 empty text."""
    return bytes([kind, 0, value, 0, 0, 0, 0xFF, 0xFF])


def _formula(row: int, col: int, result: bytes, xf: int = 15) -> bytes:
    tokens = bytes([0x1E, 1, 0])  # =1 (the formula itself is never read)
    return _rec(0x0006, struct.pack("<HHH8sHIH", row, col, xf, result, 0, 0, len(tokens)) + tokens)


def _labelsst(row: int, col: int, index: int) -> bytes:
    return _rec(0x00FD, struct.pack("<HHHI", row, col, 15, index))


def _sst(count: int, *parts: bytes) -> bytes:
    """An SST record holding ``parts[0]`` and a CONTINUE record for every further part."""
    first = _rec(0x00FC, struct.pack("<ii", count, count) + parts[0])
    return first + b"".join(_rec(0x003C, part) for part in parts[1:])


def _name(text: bytes, tokens: bytes) -> bytes:
    """A BIFF8 NAME record (a defined name) whose formula is ``tokens``."""
    header = struct.pack("<HBBHHH4B", 0, 0, len(text), len(tokens), 0, 0, 0, 0, 0, 0)
    return _rec(0x0018, header + b"\x00" + text + tokens)


def _raw_xlrd_text(stream: bytes) -> str:
    """What xlrd itself makes of ``stream``, with no record switched off."""
    return legacy_office._xls_text(stream, 2000, legacy_office._Deadline())


def _records_xlrd_reads(monkeypatch) -> list[int]:
    """The opcodes xlrd reads from here on (filled as it reads)."""
    import xlrd.book

    seen: list[int] = []
    original = xlrd.book.Book.get_record_parts

    def _spy(self):
        parts = original(self)
        seen.append(parts[0])
        return parts

    monkeypatch.setattr(xlrd.book.Book, "get_record_parts", _spy)
    return seen


def _rich_biff8_stream() -> bytes:
    """Every kind of cell xlrd reads, a split shared string table, and records that have no
    part in cell text (formatting, window, names, links, an embedded chart)."""
    sst = _sst(
        3,
        b"\x05\x00\x00alpha"  # plain
        + b"\x04\x00\x0c\x01\x00\x04\x00\x00\x00beta"  # one rich-text run, 4 phonetic bytes
        + b"\x00\x00\x00\x00rt..\x0a\x00\x00gamma",  # the run, the phonetic bytes; split:
        b"\x01" + "-✓ok!".encode("utf-16-le"),  # ... the string goes on, in UTF-16
    )
    custom_date = struct.pack("<HHB", 164, 16, 0) + b"yyyy-mm-dd hh:mm"
    font = struct.pack("<HHHHHBBBB", 200, 0, 0x7FFF, 400, 0, 0, 0, 0, 0) + b"\x05\x00Arial"
    globals_noise = (
        _rec(0x0031, font)
        + _rec(0x003C, b"\x00stray")  # a CONTINUE behind a record that reads none
        + _rec(0x0293, struct.pack("<HBB", 0x8000, 0, 0xFF))  # STYLE
        + _rec(0x0092, struct.pack("<H", 56) + b"\0" * 224)  # PALETTE
        + _rec(0x008C, struct.pack("<HH", 31, 31))  # COUNTRY
        + _rec(0x00FF, struct.pack("<H", 8) + b"\0" * 8)  # EXTSST
        + _rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0020, 0, 0, 0, 6))  # a stray BOF
        + _name(b"One", bytes([0x1E, 1, 0]))
        + _rec(0x0085, struct.pack("<IBB", 0, 0, 2) + b"\x05\x00Chart")  # a chart sheet
    )
    chart = (
        _rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0020, 0, 0, 0, 6))
        + _rec(0x1001, b"\0\0")  # a chart record
        + _rec(0x000A)
    )
    string = _rec(0x0207, struct.pack("<HB", 12, 0) + b"formula ")  # 8 of its 12 characters
    string += _rec(0x003C, b"\x01" + "text".encode("utf-16-le"))  # the other 4, in UTF-16
    rich = struct.pack("<HHH", 4, 0, 15) + b"\x09\x00\x00rich text" + b"\x01\x00\0\0\0\0"
    label = struct.pack("<HHH", 4, 1, 15) + b"\x07\x00\x01" + "label ü".encode("utf-16-le")
    rks = [(15, 0x3FF00000), (15, 0x40000000), (15, 0x40080000)]  # 1.0, 2.0, 3.0
    mulrk = struct.pack("<HH", 5, 0) + b"".join(struct.pack("<HI", *rk) for rk in rks) + b"\2\0"
    main = (
        _labelsst(1, 0, 0)
        + _labelsst(1, 1, 1)
        + _labelsst(1, 2, 2)
        + _formula(2, 0, struct.pack("<d", 2.5))
        + _formula(2, 1, _result(1, 1))
        + _formula(2, 2, _result(2, 7))
        + _formula(2, 3, _result(3))
        + _formula(3, 0, _TEXT_RESULT)
        + _rec(0x04BC, struct.pack("<HHBBxBH", 3, 3, 0, 0, 1, 0))  # SHRFMLA before the STRING
        + string
        + _rec(0x00D6, rich)  # RSTRING with one formatting run
        + _rec(0x0204, label)
        + _rec(0x00BD, mulrk)
        + _rec(0x0203, struct.pack("<HHHd", 6, 0, 19, 46024.5))  # a custom date format
        + _rec(0x0208, struct.pack("<HHHHHHI", 6, 0, 1, 255, 0, 0, 0x100))  # ROW
        + _rec(0x007D, struct.pack("<HHHHHH", 0, 3, 2048, 15, 0, 0))  # COLINFO
        + _rec(0x023E, struct.pack("<HHHHHHHHH", 0x06B6, 0, 0, 64, 0, 0, 0, 0, 0))  # WINDOW2
        + _rec(0x00A0, struct.pack("<HH", 1, 1))  # SCL
        + _hlink(3, 3)
        + _rec(0x0207, struct.pack("<HB", 2, 0) + b"no")  # a STRING that follows no formula
        + chart
    )
    return b.xls_stream(
        {"Main": [[1]], "Second": [[7, True]]},
        sst=sst,
        globals_extras=_rec(0x041E, custom_date)
        + _rec(0x00E0, struct.pack("<HHHBBBBIiH", 0, 164, 0, 0, 0, 0, 0, 0, 0, 0))  # XF 19
        + globals_noise,
        sheet_extras={"Main": main},
    )


_RICH_TEXT = (
    "[sheet: Main]\n1\nalpha | beta | gamma-✓ok!\n2.5 | True | #DIV/0!\nformula text\n"
    "rich text | label ü\n1 | 2 | 3\n2026-01-02 12:00:00\n\n[sheet: Second]\n7 | True"
)


def test_a_workbook_using_all_of_biff8_reads_as_xlrd_reads_it_unfiltered(tmp_path):
    """Switching records off changes no cell: formulas with cached text (behind a shared
    formula, continued in a CONTINUE record), a split shared string table with rich text and
    phonetic data, a custom date format, RSTRING, LABEL, MULRK, an embedded chart."""
    stream = _rich_biff8_stream()
    assert _raw_xlrd_text(stream) == _RICH_TEXT
    path = b.build_cfb(tmp_path / "a.xls", {"Workbook": stream})
    assert read_xls(path) == _RICH_TEXT


def test_only_the_records_cell_text_needs_reach_xlrd(tmp_path, monkeypatch):
    path = b.build_cfb(tmp_path / "a.xls", {"Workbook": _rich_biff8_stream()})
    seen = _records_xlrd_reads(monkeypatch)
    assert read_xls(path) == _RICH_TEXT
    follow_ups = {0x0207, 0x003C, *legacy_office._FORMULA_INTERLUDE}  # of a formula's text
    allowed = legacy_office._GLOBALS_KEPT | legacy_office._SHEET_KEPT | follow_ups | {0x0FFF}
    assert set(seen) <= allowed
    assert 0x0FFF in seen  # the rest was there, switched off
    assert seen.count(0x0207) == 1  # the STRING of the formula, not the stray one


def test_a_biff5_workbook_reads_as_xlrd_reads_it_unfiltered(tmp_path):
    date_format = struct.pack("<HB", 164, 8) + b"dd/mm/yy"
    string = _rec(0x0207, struct.pack("<H", 6) + b"result")
    extras = (
        _formula(1, 0, _TEXT_RESULT)
        + string
        + _rec(0x00D6, struct.pack("<HHHH", 1, 1, 15, 5) + b"rich\xe9" + b"\x01\x00\x00")
        + _rec(0x0203, struct.pack("<HHHd", 1, 2, 19, 46024.0))
        + _rec(0x023E, struct.pack("<HHHBBBB", 0x06B6, 0, 0, 0, 0, 0, 0))  # WINDOW2 (BIFF5)
    )
    stream = b.biff5_stream(
        {"Alt": [["text ä", 3, dt.date(2026, 1, 2)]], "More": [[True, None, 2.5]]},
        globals_extras=_rec(0x041E, date_format)
        + _rec(0x00E0, struct.pack("<HHHBBIi", 0, 164, 0, 0, 0, 0, 0)),  # XF 19
        sheet_extras={"Alt": extras},
    )
    expected = (
        "[sheet: Alt]\ntext ä | 3 | 2026-01-02 00:00:00\nresult | riché | 2026-01-02 00:00:00"
        "\n\n[sheet: More]\nTrue | 2.5"
    )
    assert _raw_xlrd_text(stream) == expected
    assert read_xls(b.build_cfb(tmp_path / "a.xls", {"Book": stream})) == expected


def test_the_xls_through_the_registry(tmp_path):
    path = b.build_xls(tmp_path / "a.xls", {"S": [["gateway", 7]]})
    parsed = extract_document(str(path), "xls", _parsers())
    assert parsed.text == "[sheet: S]\ngateway | 7"
    assert parsed.media == []


def test_the_workbook_is_released_even_when_reading_stops_early(tmp_path, monkeypatch):
    """An early stop must still call xlrd's release_resources (it frees the workbook bytes)."""
    import xlrd.book

    released: list[bool] = []
    original = xlrd.book.Book.release_resources

    def _count(self):
        released.append(True)
        original(self)

    monkeypatch.setattr(xlrd.book.Book, "release_resources", _count)
    path = b.build_xls(tmp_path / "a.xls", {"S": [["x"]]})
    monkeypatch.setattr(legacy_office, "DEADLINE_S", -1)  # expires after the workbook opened
    with pytest.raises(LegacyCorrupt, match="time limit"):
        read_xls(path)
    assert released == [True]
    path.unlink()  # not held open


# --- .xls: formats that are refused -------------------------------------------


def test_an_encrypted_xls_is_unsupported(tmp_path):
    path = b.build_xls(tmp_path / "a.xls", {"S": [["secret"]]}, encrypted=True)
    with pytest.raises(LegacyUnsupported) as excinfo:
        read_xls(path)
    assert excinfo.value.reason == "encrypted"


@pytest.mark.parametrize("version", [0x0200, 0x0400])
def test_an_old_biff_version_is_unsupported(tmp_path, version):
    path = b.build_xls(tmp_path / "a.xls", {"S": [["old"]]}, bof_version=version)
    with pytest.raises(LegacyUnsupported) as excinfo:
        read_xls(path)
    assert excinfo.value.reason == "biff-too-old"


def test_the_registry_reports_unsupported_xls_files_with_their_reason(tmp_path):
    raw_biff4 = tmp_path / "biff4.xls"  # Excel 4.0 wrote no compound container
    raw_biff4.write_bytes(struct.pack("<HHHHHH", 0x0409, 6, 0, 0x10, 0, 0) + b"\0" * 64)
    html = tmp_path / "table.xls"
    html.write_bytes(b"<html><table><tr><td>1</td></tr></table></html>")
    cases = {
        "encrypted": b.build_xls(tmp_path / "enc.xls", {"S": [["x"]]}, encrypted=True),
        "biff-too-old": raw_biff4,
        "html": html,
    }
    for reason, path in cases.items():
        with pytest.raises(UnsupportedFormatError) as excinfo:
            extract_document(str(path), "xls", _parsers())
        assert excinfo.value.reason == reason


# --- hostile input -----------------------------------------------------------


def _corrupt(path: Path, streams: dict[str, bytes]) -> Path:
    return b.build_cfb(path, streams)


def _story(pieces: int = 3) -> list[tuple[str, bool]]:
    return [(f"piece number {i} " * 40, True) for i in range(pieces)]


def test_a_piece_count_above_the_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_office, "DOC_MAX_PIECES", 2)
    with pytest.raises(LegacyCorrupt, match="pieces exceed"):
        read_doc(_doc(tmp_path, _story(3)))
    assert read_doc(_doc(tmp_path, _story(2), name="two.doc"))


def test_a_piece_table_claiming_more_than_the_clx_holds_is_refused(tmp_path):
    streams = b.doc_streams(_story())
    # Pcdt length field (right after the 0x02 marker) claims 4 GB.
    streams = _with(streams, "1Table", 1, "<I", 0xFFFFFFF0)
    with pytest.raises(LegacyCorrupt, match="runs past"):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


def test_a_clx_above_the_size_limit_is_refused(tmp_path):
    streams = b.doc_streams("x")
    streams = _with(streams, "WordDocument", b.OFF_FC_CLX + 4, "<I", 20 * 1024 * 1024)
    with pytest.raises(LegacyCorrupt, match="larger than 16 MB"):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


@pytest.mark.parametrize(
    ("fc", "lcb"), [(0xFFFFFFF0, 40), (0, 0), (2, 5)], ids=["outside", "absent", "garbage"]
)
def test_a_clx_that_is_outside_missing_or_garbage_is_refused(tmp_path, fc, lcb):
    streams = b.doc_streams("x")
    streams = _with(streams, "WordDocument", b.OFF_FC_CLX, "<II", fc, lcb)
    with pytest.raises(LegacyCorrupt):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


def test_a_story_longer_than_its_pieces_is_refused(tmp_path):
    streams = b.doc_streams("short")
    streams = _with(streams, "WordDocument", b.OFF_CCP_TEXT, "<I", 0xFFFFFFF0)
    with pytest.raises(LegacyCorrupt, match="fewer characters"):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


def test_a_piece_pointing_outside_the_stream_is_refused(tmp_path):
    streams = b.doc_streams("short text")
    # First PCD: its fc sits at 5 (Pcdt header) + 2 CPs of 4 bytes + 2 (flags).
    streams = _with(streams, "1Table", 5 + 8 + 2, "<I", 0x40000000 | (0x3FFFFFF0))
    with pytest.raises(LegacyCorrupt, match="outside the WordDocument"):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


def test_character_positions_must_increase(tmp_path):
    streams = b.doc_streams(_story(2))
    streams = _with(streams, "1Table", 5 + 4, "<I", 0)  # CP[1] = CP[0]
    with pytest.raises(LegacyCorrupt, match="strictly increasing"):
        read_doc(_corrupt(tmp_path / "a.doc", streams))


def test_overlapping_pieces_cannot_amplify_the_text(tmp_path):
    count, size = 10, 2000
    streams = b.doc_streams([("a" * size, True)] * count)
    first_fc = struct.unpack_from("<I", streams["1Table"], 5 + (count + 1) * 4 + 2)[0]
    for i in range(1, count):  # every piece reads the first piece's bytes
        streams = _with(streams, "1Table", 5 + (count + 1) * 4 + i * 8 + 2, "<I", first_fc)
    word = streams["WordDocument"][: b.FIB_SIZE + size]  # only one piece's worth of bytes exists
    with pytest.raises(LegacyCorrupt, match="overlap"):
        read_doc(_corrupt(tmp_path / "a.doc", {**streams, "WordDocument": word}))


def test_fields_nested_beyond_the_limit_are_refused(tmp_path):
    depth = legacy_office.FIELD_DEPTH + 1
    with pytest.raises(LegacyCorrupt, match="nested deeper"):
        read_doc(_doc(tmp_path, "\x13" * depth + "x" + "\x15" * depth))


def test_a_stream_declaring_more_bytes_than_the_file_holds_is_refused(tmp_path):
    streams = b.doc_streams("x" * 5000)  # WordDocument in regular sectors
    data, layout = b.cfb_layout(streams)
    mutated = bytearray(data)
    struct.pack_into("<Q", mutated, layout.entry_offset["WordDocument"] + 120, 0xFFFFFFF0)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(mutated))
    with pytest.raises(LegacyCorrupt):
        read_doc(path)


def test_a_mini_stream_size_beyond_the_fat_is_refused_quickly(tmp_path):
    """olefile only flags this at DEFECT_INCORRECT; at its default level it opens the file."""
    data, layout = b.cfb_layout(b.doc_streams("tiny"))
    mutated = bytearray(data)
    struct.pack_into("<Q", mutated, layout.dir_offset + 120, 0xFFFFFFF0)  # root entry size
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(mutated))
    started = time.perf_counter()
    with pytest.raises(LegacyCorrupt):
        read_doc(path)
    assert time.perf_counter() - started < 2


def test_a_fat_entry_pointing_outside_the_file_is_refused(tmp_path):
    data, layout = b.cfb_layout(b.doc_streams("x" * 5000))
    mutated = bytearray(data)
    first = layout.first_sector["WordDocument"]
    struct.pack_into("<I", mutated, layout.fat_offset - b.SECTOR * 0 + 4 * first, 0x7FFFFFFF)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(mutated))
    with pytest.raises(LegacyCorrupt):
        read_doc(path)


def test_a_looping_fat_chain_ends_in_bounded_time(tmp_path):
    data, layout = b.cfb_layout(b.doc_streams("x" * 5000))
    mutated = bytearray(data)
    first = layout.first_sector["WordDocument"]
    struct.pack_into("<I", mutated, layout.fat_offset + 4 * first, first)  # sector -> itself
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(mutated))
    started = time.perf_counter()
    with contextlib.suppress(LegacyCorrupt):
        read_doc(path)
    assert time.perf_counter() - started < 2


def test_header_counts_beyond_the_file_are_refused_before_olefile_loops(tmp_path):
    """A DIFAT of five million sectors that points at itself keeps olefile busy for good."""
    data = bytearray(b.cfb_bytes(b.doc_streams("x")))
    difat_sector = (len(data) - b.SECTOR) // b.SECTOR  # one more sector, appended below
    data += struct.pack("<128I", *([0] * 127), difat_sector)  # entries -> sector 0; next -> self
    count = 5_000_000
    struct.pack_into("<I", data, 44, 109 + 127 * count)  # FAT sectors
    struct.pack_into("<II", data, 68, difat_sector, count)  # first DIFAT sector, DIFAT sectors
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(data))
    started = time.perf_counter()
    with pytest.raises(LegacyCorrupt, match="header counts"):
        read_doc(path)
    assert time.perf_counter() - started < 2


def test_a_truncated_compound_file_is_corrupt_not_a_crash(tmp_path):
    data = b.cfb_bytes(b.doc_streams("x" * 5000))
    for keep in (0, 100, 512, len(data) // 2, len(data) - 1):
        path = tmp_path / f"cut{keep}.doc"
        path.write_bytes(data[:keep])
        with pytest.raises(LegacyCorrupt):
            read_doc(path)


def test_the_deadline_stops_a_slow_file(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_office, "DEADLINE_S", -1)
    with pytest.raises(LegacyCorrupt, match="time limit"):
        read_doc(_doc(tmp_path, _story()))


def test_a_looping_mini_stream_chain_cannot_hang_the_xls_reader(tmp_path):
    """xlrd's own container parser follows a mini-stream chain with no loop check.

    The last mini sector of the workbook points back at its first. olefile reads exactly
    the declared number of sectors, so the stream is whole; handing xlrd the file instead
    of the stream would make it loop and grow memory without end.
    """
    stream = b.xls_stream({"S": [["looped"]]})
    assert len(stream) < b.MINI_CUTOFF  # lives in the mini stream
    data = bytearray(b.cfb_bytes({"Workbook": stream}))
    minifat = b.sector_offset(struct.unpack_from("<I", data, 60)[0])
    last = -(-len(stream) // b.MINI_SECTOR) - 1
    struct.pack_into("<I", data, minifat + 4 * last, 0)
    path = tmp_path / "a.xls"
    path.write_bytes(bytes(data))
    started = time.perf_counter()
    assert read_xls(path) == "[sheet: S]\nlooped"
    assert time.perf_counter() - started < 2


def test_a_workbook_with_a_wrong_sheet_offset_is_corrupt(tmp_path):
    streams = {"Workbook": b.xls_stream({"S": [["x"]]})}
    stream = streams["Workbook"]
    boundsheet = stream.index(struct.pack("<H", 0x0085))
    streams = _with(streams, "Workbook", boundsheet + 4, "<I", 0x00FFFFF0)
    with pytest.raises(LegacyCorrupt):
        read_xls(_corrupt(tmp_path / "a.xls", streams))


def test_a_workbook_stream_without_a_bof_is_corrupt(tmp_path):
    path = _corrupt(tmp_path / "a.xls", {"Workbook": b"\x01\x02" * 40})
    with pytest.raises(LegacyCorrupt, match="BOF"):
        read_xls(path)


def test_olefile_stays_silent_on_hostile_files(tmp_path, caplog):
    data = bytearray(b.cfb_bytes(b.doc_streams("x" * 5000)))
    struct.pack_into("<I", data, 44, 0xFFFFFFFF)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(data))
    with caplog.at_level(logging.DEBUG), pytest.raises(LegacyCorrupt):
        read_doc(path)
    assert not [r for r in caplog.records if r.name == "olefile"]


# --- hostile workbooks: records xlrd would amplify -----------------------------

_HLINK_GUID = bytes.fromhex("d0c9ea79f9bace118c8200aa004ba90b")


def _hlink(rows: int, cols: int) -> bytes:
    """An HLINK record over ``rows`` x ``cols`` cells: 32 bytes of file, rows*cols for xlrd."""
    payload = struct.pack("<HHHH16s4si", 0, rows - 1, 0, cols - 1, _HLINK_GUID, b"\x02\0\0\0", 0)
    return b.biff_record(0x01B8, payload)


def _xls_with(tmp_path: Path, extra: bytes, cells=(("hello",),), name="a.xls") -> Path:
    sheets = {"S": [list(row) for row in cells]}
    return b.build_xls(tmp_path / name, sheets, sheet_extras={"S": extra})


def _peak_bytes(call) -> tuple[object, int]:
    """The result of ``call()`` and the most Python memory it held at once."""
    tracemalloc.start()
    try:
        result = call()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_a_hyperlink_over_a_huge_range_costs_no_memory(tmp_path):
    """xlrd records a dict entry per cell of the range, even without formatting_info:
    1,000 x 1,000 cells take 130 MB there, and 2,000 x 2,000 take 536 MB for 3 KB of file."""
    path = _xls_with(tmp_path, _hlink(1000, 1000))
    assert path.stat().st_size < 5000
    text, peak = _peak_bytes(lambda: read_xls(path))
    assert text == "[sheet: S]\nhello"
    assert peak < 5_000_000


@pytest.mark.parametrize(
    ("record", "handler"),
    [
        (0x01B8, "handle_hlink"),
        (0x0800, "handle_quicktip"),
        (0x005D, "handle_obj"),
        (0x01B6, "handle_txo"),
        (0x001C, "handle_note"),
    ],
)
def test_records_that_cannot_change_a_cell_never_reach_xlrd(tmp_path, monkeypatch, record, handler):
    import xlrd.sheet

    calls = []
    monkeypatch.setattr(xlrd.sheet.Sheet, handler, lambda *a, **k: calls.append(handler))
    # A CONTINUE record follows, as it does after a text box; the cell after it must survive.
    extra = b.biff_record(record, b"\0" * 24) + b.biff_record(0x003C, b"\0hello")
    path = _xls_with(tmp_path, extra)
    assert read_xls(path) == "[sheet: S]\nhello"
    assert calls == []


def test_neutralized_records_leave_every_cell_and_the_other_sheets_alone(tmp_path):
    cells = [["a", 1], ["b", 2]]
    extra = _hlink(3, 3) + b.biff_record(0x0800, b"\0" * 12) + b.biff_record(0x005D, b"\0" * 20)
    sheets = {"One": cells, "Two": [["z"]]}
    path = b.build_xls(tmp_path / "a.xls", sheets, sheet_extras={"One": extra})
    plain = b.build_xls(tmp_path / "plain.xls", sheets)
    assert read_xls(path) == read_xls(plain) == "[sheet: One]\na | 1\nb | 2\n\n[sheet: Two]\nz"


def test_records_after_an_embedded_chart_are_neutralized_too(tmp_path):
    """xlrd skips an embedded BOF to its first EOF; the walk here must end the sheet where
    xlrd does, or a record behind the chart escapes it."""
    chart_bof = b.biff_record(0x0809, struct.pack("<HHHHII", 0x0600, 0x0020, 0, 0, 0, 6))
    chart = chart_bof + b.biff_record(0x005D, b"\0" * 8) + b.biff_record(0x000A)
    path = _xls_with(tmp_path, chart + _hlink(1000, 1000))
    text, peak = _peak_bytes(lambda: read_xls(path))
    assert text == "[sheet: S]\nhello"
    assert peak < 5_000_000


def _rk(row: int, col: int) -> bytes:
    return b.biff_record(0x027E, struct.pack("<HHHI", row, col, 15, 0x3FF00000))


def test_one_cell_at_the_last_column_of_every_row_is_refused_before_xlrd_pads_it(tmp_path):
    """65,535 rows x 256 columns for a 0.9 MB file: 165 MB in xlrd's grid."""
    path = _xls_with(tmp_path, b"".join(_rk(r, 255) for r in range(65535)))
    started = time.perf_counter()
    with pytest.raises(LegacyCorrupt, match="spans more than"):
        read_xls(path)
    assert time.perf_counter() - started < 2


def test_the_cell_budget_counts_what_xlrd_allocates(tmp_path, monkeypatch):
    # Row 0 holds 1 cell, rows 1-3 are empty rows xlrd creates, row 4 is padded to 3 cells.
    path = _xls_with(tmp_path, _rk(0, 0) + _rk(4, 2))
    monkeypatch.setattr(legacy_office, "XLS_MAX_SHEET_CELLS", 7)
    assert read_xls(path)
    monkeypatch.setattr(legacy_office, "XLS_MAX_SHEET_CELLS", 6)
    with pytest.raises(LegacyCorrupt, match="spans more than 6"):
        read_xls(path)


def test_a_cell_beyond_the_last_column_is_refused_by_the_walk_not_by_an_assert(tmp_path):
    """xlrd checks the column with an assert; python -O would let it pad 65,535 columns."""
    path = _xls_with(tmp_path, _rk(0, 300))
    with pytest.raises(LegacyCorrupt, match="beyond the last column"):
        read_xls(path)


def test_worksheets_that_share_bytes_are_refused(tmp_path):
    stream = b.xls_stream({"One": [["a"]], "Two": [["b"]]})
    positions = []
    pos = 0
    while len(positions) < 2:  # the two BOUNDSHEET records of the globals
        opcode, length = struct.unpack_from("<HH", stream, pos)
        if opcode == 0x0085:
            positions.append(pos)
        pos += 4 + length
    first = struct.unpack_from("<I", stream, positions[0] + 4)[0]
    streams = _with({"Workbook": stream}, "Workbook", positions[1] + 4, "<I", first)
    with pytest.raises(LegacyCorrupt, match="overlap"):
        read_xls(_corrupt(tmp_path / "a.xls", streams))


def _xls_stream_path(tmp_path: Path, stream: bytes, name: str = "a.xls") -> Path:
    return b.build_cfb(tmp_path / name, {"Workbook": stream})


@pytest.mark.parametrize("opcode", [0x0409, 0x0209, 0x0009])
def test_a_worksheet_behind_an_older_bof_opcode_is_walked_like_any_other(tmp_path, opcode):
    """xlrd takes any BOF opcode at a worksheet offset; a walk that only knew 0x0809 left
    such a sheet, and its 1,000 x 1,000 hyperlink (130 MB in xlrd), alone."""
    stream = b.xls_stream(
        {"S": [["hello"]]}, sheet_bof=opcode, sheet_extras={"S": _hlink(1000, 1000)}
    )
    text, peak = _peak_bytes(lambda: read_xls(_xls_stream_path(tmp_path, stream)))
    assert text == "[sheet: S]\nhello"
    assert peak < 5_000_000


def _sheet_offset(stream: bytes) -> tuple[int, int]:
    """(position of the first BOUNDSHEET record, the worksheet offset it holds)."""
    pos = 0
    while True:
        opcode, length = struct.unpack_from("<HH", stream, pos)
        if opcode == 0x0085:
            return pos, struct.unpack_from("<I", stream, pos + 4)[0]
        pos += 4 + length


@pytest.mark.parametrize("target", ["a cell record", "a chart BOF"])
def test_a_worksheet_offset_must_point_at_a_worksheet_bof(tmp_path, target):
    stream = bytearray(b.xls_stream({"S": [["hello"]]}))
    record, offset = _sheet_offset(bytes(stream))
    if target == "a cell record":  # the DIMENSIONS record right behind the sheet's BOF
        struct.pack_into("<I", stream, record + 4, offset + 20)
    else:
        struct.pack_into("<H", stream, offset + 6, 0x0020)
    with pytest.raises(LegacyCorrupt, match="does not point at a worksheet BOF"):
        read_xls(_xls_stream_path(tmp_path, bytes(stream)))


def test_a_worksheet_inside_the_workbook_globals_is_refused(tmp_path):
    """A BOF and a cell inside the globals, and the sheet offset pointing there: xlrd ignores
    both while it reads the globals and reads them again as the sheet."""
    sheet_bof = _rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 0, 0, 6))
    inner = sheet_bof + _rec(0x0203, struct.pack("<HHHd", 0, 0, 15, 7.0))
    stream = bytearray(b.xls_stream({"S": [["x"]]}, globals_extras=inner))
    record, _offset = _sheet_offset(bytes(stream))
    struct.pack_into("<I", stream, record + 4, bytes(stream).index(sheet_bof))
    assert _raw_xlrd_text(bytes(stream)) == "[sheet: S]\n7"  # xlrd does read it
    with pytest.raises(LegacyCorrupt, match="overlap each other or the workbook globals"):
        read_xls(_xls_stream_path(tmp_path, bytes(stream)))


_STRAY_BOF = _rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0020, 0, 0, 0, 6))


def test_a_bof_inside_the_globals_hides_no_later_record(tmp_path):
    """xlrd reads the globals to their EOF and passes over a BOF; the walk must too, or the
    sheets (and an encryption record) behind that BOF go unchecked."""
    stream = b.xls_stream(
        {"S": [["hello"]]}, globals_extras=_STRAY_BOF, sheet_extras={"S": _hlink(1000, 1000)}
    )
    text, peak = _peak_bytes(lambda: read_xls(_xls_stream_path(tmp_path, stream)))
    assert text == "[sheet: S]\nhello"
    assert peak < 5_000_000
    filepass = _rec(0x002F, b"\x01\x00\x01\x00\x01\x00")
    locked = b.xls_stream({"S": [["x"]]}, globals_extras=_STRAY_BOF + filepass)
    with pytest.raises(LegacyUnsupported) as excinfo:
        read_xls(_xls_stream_path(tmp_path, locked, "locked.xls"))
    assert excinfo.value.reason == "encrypted"


def test_dimensions_records_cannot_make_xlrd_allocate_the_rows_again(tmp_path):
    """Every DIMENSIONS record resets xlrd's row count, and the next cell in row 9,999 then
    appends 10,000 rows again: 20 pairs of records (0.7 KB) cost 27 MB."""
    cell = _rec(0x0203, struct.pack("<HHHd", 9999, 0, 15, 1.0))
    dimensions = _rec(0x0200, struct.pack("<IIHHH", 0, 1, 0, 1, 0))
    path = _xls_with(tmp_path, (cell + dimensions) * 20, cells=((1,),))
    text, peak = _peak_bytes(lambda: read_xls(path))
    assert text == "[sheet: S]\n1"  # row 9,999 is past the row cap
    assert peak < 5_000_000


def _doubling_names(count: int) -> bytes:
    """NAME records where each name refers to the one before twice (N1 = N0 & N0, ...)."""
    names = _name(b"N000", bytes([0x17, 255]) + b"A" * 255)  # a 255-character text
    for k in range(1, count):
        tokens = struct.pack("<BHH", 0x23, k, 0) * 2 + bytes([0x08])  # name k, name k, &
        names += _name(f"N{k:03d}".encode(), tokens)
    return names


def test_names_never_reach_xlrd(tmp_path):
    """xlrd evaluates every name at the end of the globals: the text doubles per name (16
    names of 3.5 KB take 17 MB, 18 names 67 MB)."""
    stream = b.xls_stream({"S": [["hello"]]}, globals_extras=_doubling_names(16))
    text, peak = _peak_bytes(lambda: read_xls(_xls_stream_path(tmp_path, stream)))
    assert text == "[sheet: S]\nhello"
    assert peak < 5_000_000


def test_format_records_beyond_the_limit_are_refused(tmp_path, monkeypatch):
    """xlrd builds an object of about 800 bytes per XF record of 24 bytes."""
    monkeypatch.setattr(legacy_office, "XLS_MAX_FORMATS", 20)  # the builder writes 19 XFs
    xf = _rec(0x00E0, struct.pack("<HHHBBBBIiH", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    number_format = _rec(0x041E, struct.pack("<HHB", 200, 1, 0) + b"0")
    fits = b.xls_stream({"S": [["x"]]}, globals_extras=xf + number_format * 20)
    assert read_xls(_xls_stream_path(tmp_path, fits)) == "[sheet: S]\nx"
    for extra in (xf * 2, number_format * 21):
        stream = b.xls_stream({"S": [["x"]]}, globals_extras=extra)
        with pytest.raises(LegacyCorrupt, match="more than 20 format records"):
            read_xls(_xls_stream_path(tmp_path, stream))


def test_a_formula_whose_text_result_is_missing_is_refused(tmp_path):
    path = _xls_with(tmp_path, _formula(1, 0, _TEXT_RESULT) + _rk(1, 1))
    with pytest.raises(LegacyCorrupt, match="text result is missing"):
        read_xls(path)


@pytest.mark.parametrize("count", [-1, 1_000_000])
def test_a_shared_string_count_beyond_its_bytes_is_refused(tmp_path, count):
    """xlrd loops over the declared count: a million strings from 4 bytes take 1.3 s."""
    stream = b.xls_stream({"S": [[1]]}, sst=_sst(count, b"\x01\x00\x00a"))
    started = time.perf_counter()
    with pytest.raises(LegacyCorrupt, match="counts more strings than it holds"):
        read_xls(_xls_stream_path(tmp_path, stream))
    assert time.perf_counter() - started < 1


def test_a_negative_phonetic_size_cannot_send_xlrd_back_over_the_strings(tmp_path):
    """The phonetic size points back to the string's own start, so xlrd decodes the same
    3,000 characters once for every string the count still allows."""
    text = b"x" * 3000
    string = struct.pack("<HBi", len(text), 0x04, -(len(text) + 7)) + text
    stream = b.xls_stream({"S": [[1]]}, sst=_sst(len(string) // 3, string))
    assert len(_raw_xlrd_text(stream)) < 100  # xlrd reads it without complaint
    with pytest.raises(LegacyCorrupt, match="negative phonetic size"):
        read_xls(_xls_stream_path(tmp_path, stream))


def test_cells_that_share_one_long_string_are_cut_at_the_character_limit(
    tmp_path, monkeypatch, caplog
):
    """Every LABELSST cell may name the same shared string: 2,048 cells and one string of
    65,535 characters turn 95 KB into 134 million characters (384 MB)."""
    monkeypatch.setattr(legacy_office, "XLS_MAX_CHARS", 2500)
    cells = b"".join(_labelsst(r, c, 0) for r in range(1, 4) for c in range(4))  # 12 cells
    sst = _sst(1, struct.pack("<HB", 1000, 0) + b"A" * 1000)
    stream = b.xls_stream({"S": [[1]]}, sst=sst, sheet_extras={"S": cells})
    with caplog.at_level(logging.INFO, logger="filesystem.legacy_office"):
        text = read_xls(_xls_stream_path(tmp_path, stream))
    assert text.count("A") == 2500 - 1  # the "1" in row 0 took one character
    assert text.endswith("\n" + "A" * 1000 + " | " + "A" * 1000 + " | " + "A" * 499)
    assert "cut at 2500 characters" in caplog.text


def test_a_number_format_longer_than_excel_allows_is_refused(tmp_path):
    """xlrd's date check is quadratic in the format's length: one 64 KB format of "[" takes
    it 1.1 s, twenty take 23 s, all inside open_workbook where no deadline reaches."""
    longest = _rec(0x041E, struct.pack("<HHB", 200, 255, 0) + b"[" * 255)
    fits = b.xls_stream({"S": [["x"]]}, globals_extras=longest)
    assert read_xls(_xls_stream_path(tmp_path, fits)) == "[sheet: S]\nx"
    too_long = _rec(0x041E, struct.pack("<HHB", 200, 256, 0) + b"[" * 256)
    padded = _rec(0x041E, struct.pack("<HHB", 200, 1, 0) + b"[" + b"\0" * 600)
    for extra in (too_long, padded):
        stream = b.xls_stream({"S": [["x"]]}, globals_extras=extra)
        with pytest.raises(LegacyCorrupt, match="longer than 255 characters"):
            read_xls(_xls_stream_path(tmp_path, stream))


def test_a_long_format_in_a_biff5_workbook_is_refused_too(tmp_path, monkeypatch):
    """BIFF5 counts a format's characters in one byte; the check must read that byte."""
    monkeypatch.setattr(legacy_office, "XLS_MAX_FORMAT_CHARS", 8)
    for chars, refused in ((8, False), (9, True)):
        extra = _rec(0x041E, struct.pack("<HB", 164, chars) + b"0" * chars)
        stream = b.biff5_stream({"S": [["x"]]}, globals_extras=extra)
        path = b.build_cfb(tmp_path / f"{chars}.xls", {"Book": stream})
        if refused:
            with pytest.raises(LegacyCorrupt, match="longer than 8 characters"):
                read_xls(path)
        else:
            assert read_xls(path) == "[sheet: S]\nx"


def test_formatting_runs_in_the_shared_strings_are_capped(tmp_path, monkeypatch):
    """xlrd keeps a tuple per run even without formatting_info: 3.1 MB of runs take 107 MB."""
    monkeypatch.setattr(legacy_office, "XLS_MAX_SST_RUNS", 10)

    def rich(runs: int) -> bytes:  # an empty string with ``runs`` formatting runs
        return struct.pack("<HBH", 0, 0x08, runs) + struct.pack("<HH", 0, 0) * runs

    fits = b.xls_stream({"S": [[1]]}, sst=_sst(2, rich(4) + rich(6)))
    assert read_xls(_xls_stream_path(tmp_path, fits)) == "[sheet: S]\n1"
    stream = b.xls_stream({"S": [[1]]}, sst=_sst(2, rich(4) + rich(7)))
    with pytest.raises(LegacyCorrupt, match="more than 10 formatting runs"):
        read_xls(_xls_stream_path(tmp_path, stream))


def test_shared_strings_that_run_past_their_table_are_refused(tmp_path):
    """Only xlrd's assert stops this one; under python -O it reads the last record again."""
    stream = b.xls_stream({"S": [[1]]}, sst=_sst(2, b"\x03\x00\x00abc"))
    with pytest.raises(LegacyCorrupt, match="run past the end of their table"):
        read_xls(_xls_stream_path(tmp_path, stream))


# --- hostile containers: a directory olefile would cross-check quadratically ------


def test_a_directory_of_forty_thousand_entries_is_refused_before_olefile_opens_it(tmp_path):
    """olefile needed 3.8 s for this file inside OleFileIO(), ahead of any deadline."""
    path = tmp_path / "a.doc"
    path.write_bytes(b.cfb_bytes(b.doc_streams("x"), filler_entries=40_000))
    started = time.perf_counter()
    assert legacy_office.ole_streams(path, ("WordDocument",)) == frozenset()
    assert not sniff_matches_extension(path, "doc")
    with pytest.raises(LegacyCorrupt, match="directory holds more than"):
        read_doc(path)
    with pytest.raises(ParseError):
        parser_registry.parse_doc(path, ParserExtensionConfig(), None)
    assert time.perf_counter() - started < 1.5


def test_an_encrypted_package_behind_a_huge_directory_is_not_looked_for(tmp_path):
    path = tmp_path / "a.docx"
    streams = {"EncryptedPackage": b"\0" * 16}
    path.write_bytes(b.cfb_bytes(streams, filler_entries=40_000))
    started = time.perf_counter()
    with pytest.raises(ParseError) as excinfo:
        parser_registry.parse_docx(path, ParserExtensionConfig(), None, None, None)
    assert not isinstance(excinfo.value, UnsupportedFormatError)
    assert time.perf_counter() - started < 1.5


def test_the_directory_cap_is_counted_in_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_office, "CFB_MAX_DIR_ENTRIES", 8)  # two directory sectors
    fits = tmp_path / "fits.doc"
    fits.write_bytes(b.cfb_bytes(b.doc_streams("x"), filler_entries=0))  # 3 entries, 4 slots
    assert read_doc(fits) == "x"
    for fillers in (5, 9):  # 8 and 12 slots: 8 fit, 12 do not
        path = tmp_path / f"f{fillers}.doc"
        path.write_bytes(b.cfb_bytes(b.doc_streams("x"), filler_entries=fillers))
        found = legacy_office.ole_streams(path, ("WordDocument",))
        assert bool(found) == (fillers == 5)


def test_a_few_thousand_entries_still_open(tmp_path):
    path = tmp_path / "a.doc"
    path.write_bytes(b.cfb_bytes(b.doc_streams("x"), filler_entries=3000))
    assert legacy_office.ole_streams(path, ("WordDocument",)) == {"WordDocument"}


def test_a_directory_chain_that_loops_is_cut_off_by_the_cap(tmp_path):
    data, layout = b.cfb_layout(b.doc_streams("x"))
    mutated = bytearray(data)
    first = struct.unpack_from("<I", mutated, 48)[0]
    struct.pack_into("<I", mutated, layout.fat_offset + 4 * first, first)  # sector -> itself
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(mutated))
    with pytest.raises(LegacyCorrupt, match="directory holds more than"):
        read_doc(path)


def test_the_directory_is_found_through_a_difat_sector(tmp_path):
    """A FAT of more than 109 sectors is listed in DIFAT sectors; the walk must read them.

    The file is 7 MB of zeros around three hand-written sectors: the DIFAT sector (it names
    FAT sector #109), that FAT sector, and a directory chain whose only link loops. The
    header names FAT sectors #0-#108 (all the same zero sector): olefile reads the header's
    slots up to the first free one, so they must not be free.
    """
    sector = 512
    total = 14_100
    data = bytearray(sector * (total + 1))
    data[0:8] = b.CFB_MAGIC
    struct.pack_into("<HHHHH", data, 24, 0x3E, 3, 0xFFFE, 9, 6)
    directory = 14_000  # in the FAT sector that sits behind the 109 listed in the header
    struct.pack_into("<IIIII", data, 40, 0, 110, directory, 0, b.MINI_CUTOFF)
    struct.pack_into("<IIII", data, 60, b.ENDOFCHAIN, 0, 0, 1)  # one DIFAT sector: sector 0
    struct.pack_into("<109I", data, 76, *([2] * 109))  # sector 2: zeros
    difat = b.sector_offset(0)
    struct.pack_into("<128I", data, difat, 1, *([b.FREESECT] * 126), b.ENDOFCHAIN)
    fat = b.sector_offset(1)
    struct.pack_into("<128I", data, fat, *([b.FREESECT] * 128))
    struct.pack_into("<I", data, fat + 4 * (directory - 109 * 128), directory)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(data))
    with pytest.raises(LegacyCorrupt, match="directory holds more than"):
        read_doc(path)


def test_the_directory_cap_holds_when_the_header_understates_the_fat(tmp_path, monkeypatch):
    """olefile ignores the header's FAT sector count and reads the header's FAT slots up to
    the first free one; a walk that trusted the count (0 here) found no FAT, stopped, and
    let olefile open 40,000 entries in 4 s."""
    monkeypatch.setattr(legacy_office, "CFB_MAX_DIR_ENTRIES", 8)
    data = bytearray(b.cfb_bytes(b.doc_streams("x"), filler_entries=9))  # 12 entries
    struct.pack_into("<I", data, 44, 0)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(data))
    assert legacy_office.ole_streams(path, ("WordDocument",)) == frozenset()
    with pytest.raises(LegacyCorrupt, match="directory holds more than 8"):
        read_doc(path)


@pytest.mark.parametrize(
    ("offset", "value", "message"),
    [
        (48, 0x00FFFFFF, "directory chain leaves the FAT"),  # the first directory sector
        (76, 0x00FFFFFF, "FAT sector lies outside the file"),  # the first FAT sector
        (72, 1, "DIFAT count does not match"),  # a DIFAT sector with one FAT sector
    ],
    ids=["directory", "fat", "difat"],
)
def test_a_container_the_walk_cannot_follow_is_refused_by_the_walk(
    tmp_path, offset, value, message
):
    """Fail closed: what the directory walk cannot follow is refused there, not handed on
    to olefile with the cap unchecked."""
    data = bytearray(b.cfb_bytes(b.doc_streams("x")))
    struct.pack_into("<I", data, offset, value)
    path = tmp_path / "a.doc"
    path.write_bytes(bytes(data))
    assert legacy_office.ole_streams(path, ("WordDocument",)) == frozenset()
    with pytest.raises(LegacyCorrupt, match=message):
        read_doc(path)


# --- the contract: only the module's own errors ever come out ------------------


def _mutate(rng: random.Random, data: bytes) -> bytes:
    out = bytearray(data)
    kind = rng.randrange(6)
    if kind == 0 and out:  # flip a few bytes
        for _ in range(rng.randint(1, 4)):
            out[rng.randrange(len(out))] ^= rng.randint(1, 255)
    elif kind == 1 and len(out) > 4:  # overwrite a word with an extreme value
        pos = rng.randrange(len(out) - 4)
        out[pos : pos + 4] = rng.choice([b"\xff\xff\xff\xff", b"\0\0\0\0", b"\xff\xff\xff\x7f"])
    elif kind == 2 and out:  # truncate
        del out[rng.randrange(len(out)) :]
    elif kind == 3 and len(out) > 8:  # duplicate a chunk over another place
        src = rng.randrange(len(out) - 8)
        dst = rng.randrange(len(out) - 8)
        out[dst : dst + 8] = out[src : src + 8]
    elif kind == 4 and out:  # grow with junk
        out.extend(rng.randbytes(rng.randint(1, 600)))
    elif len(out) > 2:  # set one 16-bit field to a boundary value
        pos = rng.randrange(len(out) - 2)
        out[pos : pos + 2] = rng.choice([b"\xff\xff", b"\0\0", b"\x01\0"])
    return bytes(out)


def _fuzz(tmp_path: Path, streams: dict[str, bytes], reader, parse) -> None:
    """300 seeded mutations, half of the container and half of the streams inside it."""
    rng = random.Random(237)
    whole = b.cfb_bytes(streams)
    path = tmp_path / "fuzz.bin"
    started = time.perf_counter()
    for i in range(300):
        if i % 2:
            data = _mutate(rng, whole)
        else:
            name = rng.choice(sorted(streams))
            data = b.cfb_bytes({**streams, name: _mutate(rng, streams[name])})
        path.write_bytes(data)
        try:
            result = reader(path)
        except (LegacyCorrupt, LegacyUnsupported):
            pass
        else:
            assert isinstance(result, str)
        with contextlib.suppress(ParseError):
            parse(path)
    assert time.perf_counter() - started < 8, "300 mutations must stay fast"


def test_mutated_doc_files_only_ever_raise_the_modules_own_errors(tmp_path):
    story = [
        ("Intro \x13 PAGE \x142\x15 text\rName\x07Qty\x07\x07Apple\x073\x07\x07", True),
        ("Uni ✓ piece\r", False),
    ]
    streams = b.doc_streams(
        story,
        footer="footnote",
        prcs=[b"\x00" * 5],
        formatting=[(2, 9, b.SPRM_DELETED), (30, 41, b.SPRM_DELETED)],
        page_runs=3,
    )
    parse = lambda p: parser_registry.parse_doc(p, ParserExtensionConfig(), None)  # noqa: E731
    _fuzz(tmp_path, streams, read_doc, parse)


def test_mutated_xls_files_only_ever_raise_the_modules_own_errors(tmp_path):
    sheets = {
        "One": [["a", 1, 2.5, True], [dt.date(2026, 1, 2), b.XlsError(7), "text"]],
        "Two": [["z"]],
    }
    streams = {"Workbook": b.xls_stream(sheets)}
    parse = lambda p: parser_registry.parse_xls(p, ParserExtensionConfig(), None)  # noqa: E731
    _fuzz(tmp_path, streams, read_xls, parse)
