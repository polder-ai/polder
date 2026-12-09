"""The file name the agent writes for an upload into the documents folder (ADR 0020, #251)."""

from __future__ import annotations

import pytest

from polder_agent_filesystem.uploads.names import (
    MAX_COLLISION_NUMBER,
    NAME_MAX_BYTES,
    PLACEHOLDER_STEM,
    candidate_names,
    is_reserved_device_name,
    stored_stem,
)


@pytest.mark.parametrize(
    ("suggested", "expected"),
    [
        ("Report.pdf", "Report"),
        ("Report.PDF", "Report"),
        ("Report.final.pdf", "Report_final"),
        ("x.docx.exe.pdf", "x_docx_exe"),  # no inner extension survives
        ("../../etc/passwd.pdf", "passwd"),
        ("..\\..\\Windows\\System32\\evil.pdf", "evil"),
        ("D:\\shared\\Report.pdf", "Report"),  # hygiene: allow
        ("/absolute/path/Report.pdf", "Report"),
        ('a<b>c:d"e|f?g*h.pdf', "abcdefgh"),
        ("tab\there\nnew\x00line\x7f.pdf", "tabherenewline"),
        ("invoice\u202efdp.exe.pdf", "invoicefdp_exe"),
        ("\u2066isolate\u2069 \u200emark\u200f.pdf", "isolate mark"),
        ("\ufeffbom.pdf", "bom"),
        ("line\u2028sep\u2029.pdf", "linesep"),
        ("...hidden.pdf", "hidden"),
        ("  spaced  .pdf", "spaced"),
        ("trailing... .pdf", "trailing"),
        ("Report.txt", "Report_txt"),  # not the accepted extension: kept, its dot neutralized
        ("zero\u200bwidth\u200c\u200djoin.pdf", "zerowidthjoin"),
        ("soft\u00adhyphen.pdf", "softhyphen"),
        ("tag\U000e0041\U000e007fchars.pdf", "tagchars"),
        ("Re\u0301sume\u0301.pdf", "R\u00e9sum\u00e9"),  # NFC
    ],
)
def test_the_stem_is_the_cleaned_base_name(suggested, expected):
    assert stored_stem(suggested, "pdf") == expected


@pytest.mark.parametrize(
    "suggested",
    [
        "CON.pdf",
        "con.pdf",
        "Con.tar.pdf",
        "PRN.pdf",
        "AUX.pdf",
        "NUL.pdf",
        "COM1.pdf",
        "com9.pdf",
        "LPT1.pdf",
        "lpt9.pdf",
        "COM0.pdf",
        "lpt0.pdf",
        "COM\u00b9.pdf",
        "com\u00b2.pdf",
        "LPT\u00b3.pdf",
        "CONIN$.pdf",
        "conout$.pdf",
        "CON .pdf",
        "NUL....pdf",
    ],
)
def test_a_reserved_device_name_is_no_longer_reserved(suggested):
    stem = stored_stem(suggested, "pdf")
    assert not is_reserved_device_name(stem)
    assert not is_reserved_device_name(f"{stem}.pdf")
    assert "_" in stem


@pytest.mark.parametrize("name", ["CONSOLE.pdf", "COM10.pdf", "LPT00.pdf", "LPT.pdf", "xCON.pdf"])
def test_names_that_only_look_reserved_stay_as_they_are(name):
    assert not is_reserved_device_name(name)
    assert stored_stem(name, "pdf") == name[: -len(".pdf")]


@pytest.mark.parametrize("suggested", ["", ".pdf", "...", "///", "\u202e\u202c", "<>|.pdf", " . "])
def test_an_empty_name_gets_the_placeholder(suggested):
    assert stored_stem(suggested, "pdf") == PLACEHOLDER_STEM


@pytest.mark.parametrize("char", ["a", "\u00e9", "\u6f22", "\U0001f600"])
def test_a_long_name_fits_with_the_longest_suffix(char):
    stem = stored_stem(char * 400 + ".docx", "docx")
    longest = f"{stem} ({MAX_COLLISION_NUMBER}).docx"
    assert len(longest.encode("utf-8")) <= NAME_MAX_BYTES
    assert set(stem) == {char}  # cut at a character boundary, never inside one


def test_a_cut_does_not_leave_a_trailing_dot_or_space():
    stem = stored_stem("a" * 240 + ". . . ." + "b" * 50 + ".pdf", "pdf")
    assert not stem.endswith((".", " "))


def test_candidate_names_count_up_to_the_limit():
    names = list(candidate_names("Report", "PDF"))
    assert names[:3] == ["Report.pdf", "Report (2).pdf", "Report (3).pdf"]
    assert names[-1] == f"Report ({MAX_COLLISION_NUMBER}).pdf"
    assert len(names) == MAX_COLLISION_NUMBER
