"""`_SanitizingReader` must replace and count illegal control bytes, whatever the speed.

Regression test for #116. The reader counted the bytes it stripped with a Python generator over
every byte of every chunk, which cost about 18 seconds per GiB. The count now runs in C. These
tests pin the behaviour, so the faster version cannot drift: XML 1.0 forbids the control bytes
below 0x20 except tab, LF, and CR; each is replaced by a space, nothing else changes, and the
total ends up in `stripped` and in the one warning the parser logs.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import BinaryIO

import pytest

from polder_agent_jira.processor import xml_parser
from polder_agent_jira.processor.xml_parser import _SanitizingReader, parse_entities_xml

# Spelled out on purpose: the test pins the XML 1.0 rule, not the module's constant.
_ILLEGAL = set(range(0x20)) - {0x09, 0x0A, 0x0D}


def _reference(data: bytes) -> tuple[bytes, int]:
    """Pure-Python expected output and count."""
    out = bytes(0x20 if b in _ILLEGAL else b for b in data)
    return out, sum(1 for b in data if b in _ILLEGAL)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(bytes(sorted(_ILLEGAL)), id="all-illegal-bytes"),
        pytest.param(b"abc\x07def\x00ghi\x1fjkl", id="mixed-ascii"),
        pytest.param("Grüße ✓".encode() + b"\x0b", id="utf8-then-vertical-tab"),
        pytest.param(b"\t\n\r \x7f", id="nothing-illegal"),
    ],
)
def test_sanitizer_replaces_and_counts(data: bytes) -> None:
    expected, expected_count = _reference(data)
    reader = _SanitizingReader(io.BytesIO(data))
    out = reader.read(-1)
    assert out == expected
    assert len(out) == len(data)
    assert reader.stripped == expected_count


def test_sanitizer_counts_across_small_reads() -> None:
    # Illegal bytes on both sides of the 3-byte boundaries, and the 3-byte "✓" (e2 9c 93)
    # split across one.
    data = b"ab\x07\x00cd" + "✓".encode() + b"\x1fe\x01\x02fg\x1e"
    expected, expected_count = _reference(data)
    assert expected_count == 6

    reader = _SanitizingReader(io.BytesIO(data))
    chunks: list[bytes] = []
    while chunk := reader.read(3):
        assert len(chunk) <= 3
        chunks.append(chunk)

    assert len(chunks) > 1
    assert b"".join(chunks) == expected
    assert reader.stripped == expected_count


class _NoPythonLoopBytes(bytes):
    """Bytes that refuse to be iterated from Python; C-level methods still work."""

    def __iter__(self):
        raise AssertionError("the reader looped over the chunk in Python")


class _OneChunk:
    """A file-like object that hands out one prepared chunk, then end of file."""

    def __init__(self, chunk: bytes) -> None:
        self._chunks = [chunk]

    def read(self, n: int = -1) -> bytes:
        return self._chunks.pop() if self._chunks else b""


def test_sanitizer_does_not_loop_over_the_chunk_in_python() -> None:
    # This is the defect of #116: a generator ran over every byte of every chunk.
    data = b"clean text \x07 with one illegal byte"
    reader = _SanitizingReader(_OneChunk(_NoPythonLoopBytes(data)))  # type: ignore[arg-type]
    assert reader.read(-1) == _reference(data)[0]
    assert reader.stripped == 1


def test_parse_logs_the_stripped_count(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    f = tmp_path / "entities.xml"
    f.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<entity-engine-xml>\n'
        b'  <Project id="20" key="PROJ" name="Gen\x07eral project" lead="x"/>\n'
        b"</entity-engine-xml>"
    )
    with caplog.at_level(logging.WARNING, logger="jira.processor.xml_parser"):
        snap = parse_entities_xml(f)

    assert snap.projects["20"]["name"] == "Gen eral project"
    messages = [r.getMessage() for r in caplog.records if "stripped" in r.getMessage()]
    assert messages == ["stripped 1 illegal XML 1.0 control bytes from entities.xml"]


def test_the_reader_is_closed_when_parsing_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    readers: list[_SanitizingReader] = []

    class _RecordingReader(_SanitizingReader):
        def __init__(self, fh: BinaryIO) -> None:
            super().__init__(fh)
            readers.append(self)

    def _broken_attr(*args: object, **kwargs: object) -> str | None:
        raise RuntimeError("parsing failed")

    monkeypatch.setattr(xml_parser, "_SanitizingReader", _RecordingReader)
    monkeypatch.setattr(xml_parser, "_attr", _broken_attr)
    path = tmp_path / "entities.xml"
    path.write_bytes(b'<entity-engine-xml><Project id="1" key="ABC"/></entity-engine-xml>')

    with pytest.raises(RuntimeError):
        parse_entities_xml(path)

    [reader] = readers
    assert reader._fh.closed
    path.unlink()  # on Windows an open handle would block this


_PROJECT_XML = b'<entity-engine-xml><Project id="20" key="PROJ" name="x"/>'
_END = b"</entity-engine-xml>"


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(_END, id="plain"),
        pytest.param(_END + b"\r\n\t \n", id="whitespace"),
        pytest.param(_END + b"\n<!-- 12 ms -->\n<?done?>\n", id="comment-and-pi"),
        pytest.param(_END + b"\x07" + b"\x00" * 512, id="control-bytes"),
        pytest.param(b" " * 200_000 + _END, id="longer-than-the-tail"),
    ],
)
def test_a_complete_file_loads(tmp_path: Path, tail: bytes) -> None:
    f = tmp_path / "entities.xml"
    f.write_bytes(_PROJECT_XML + tail)
    assert "20" in parse_entities_xml(f).projects


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(b"", id="no-closing-root"),
        pytest.param(_END[:-1], id="cut-inside-the-closing-root"),
        pytest.param(b"<Action><body><![CDATA[" + _END + b" quoted", id="quoted-in-a-comment"),
    ],
)
def test_a_cut_off_file_is_refused(tmp_path: Path, tail: bytes) -> None:
    f = tmp_path / "entities.xml"
    f.write_bytes(_PROJECT_XML + tail)
    with pytest.raises(ValueError, match="cut off"):
        parse_entities_xml(f)
