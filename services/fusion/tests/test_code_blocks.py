"""Tests for ``polder_fusion.code_blocks``: which lines of an answer are fenced code."""

from __future__ import annotations

import random
import time

import pytest

from polder_fusion.code_blocks import MAX_FENCE_LINE_LENGTH, CodeSplitter, split_code


def _code(text: str) -> str:
    return "".join(part for part, is_code in split_code(text) if is_code)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("a\n```mermaid\nx\n```\nb", "```mermaid\nx\n```\n"),
        ("~~~\nx\n~~~ \nb", "~~~\nx\n~~~ \n"),
        # A block that is never closed runs to the end, also when only its opener is there.
        ("a\n```\nx\nb", "```\nx\nb"),
        ("a\n```mermaid", "```mermaid"),
        # Only a line of the same character, at least as long and with nothing after it, closes.
        ("````\n```\nx\n```\n````\nb", "````\n```\nx\n```\n````\n"),
        ("~~~\n```\nx\n~~~~\nb", "~~~\n```\nx\n~~~~\n"),
        ("```\nx\n``` y\n```\nb", "```\nx\n``` y\n```\n"),
        # An indented fence line inside a block is content.
        ("```\n    ```\nx\n```\nb", "```\n    ```\nx\n```\n"),
        ("```\n\t```\nx\n```\nb", "```\n\t```\nx\n```\n"),
        ("```\r\nx\r\n```\r\nb", "```\r\nx\r\n```\r\n"),
        # Blocks in lists: indented, and right after the list marker.
        ("1. a\n   ```\n   x\n   ```\n   b", "   ```\n   x\n   ```\n"),
        ("- a\n     ```\n     x\n     ```\nb", "     ```\n     x\n     ```\n"),
        ("- ```mermaid\n  x\n  ```\nb", "- ```mermaid\n  x\n  ```\n"),
        ("10. - ~~~\n      x\n      ~~~\nb", "10. - ~~~\n      x\n      ~~~\n"),
    ],
)
def test_fenced_code_is_found(text: str, code: str) -> None:
    assert _code(text) == code


@pytest.mark.parametrize(
    "text",
    [
        "```a` b\nc",  # a code span: a backtick follows the opener on its line
        "a ```\nb\n",
        "``\nb\n``\n",
        "-```\nb\n",  # no space after the list marker
        "> ```\n> b\n> ```\nc",  # blockquotes are not covered
        "```" + "x" * MAX_FENCE_LINE_LENGTH + "\nb\n",
    ],
)
def test_other_text_is_prose(text: str) -> None:
    assert _code(text) == ""


def test_plain_text_is_passed_on_at_once() -> None:
    splitter = CodeSplitter()
    assert splitter.feed("Plain") == [("Plain", False)]
    assert splitter.feed(" ``` text") == [(" ``` text", False)]


def test_a_possible_opener_is_held_until_its_line_ends() -> None:
    splitter = CodeSplitter()
    assert splitter.feed("a\n ``") == [("a\n", False)]
    assert splitter.feed("`mer") == []
    assert splitter.feed("maid\nA[") == [(" ```mermaid\n", True), ("A[", True)]
    assert splitter.feed("x]") == [("x]", True)]
    assert splitter.flush() == []


def test_the_hold_is_bounded() -> None:
    splitter = CodeSplitter()
    line = "```" + "x" * MAX_FENCE_LINE_LENGTH
    assert splitter.feed(line) == [(line, False)]


def test_a_stream_splits_like_the_whole_text() -> None:
    rng = random.Random(1)
    alphabet = ["```", "~~~", "`", "\n", "\n", "\r\n", " ", "- ", "1. ", "a", "    ", "\t"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(14))
        whole = split_code(text)
        assert "".join(part for part, _ in whole) == text
        splitter = CodeSplitter()
        segments = [segment for ch in text for segment in splitter.feed(ch)] + splitter.flush()
        flags = [is_code for part, is_code in segments for _ in part]
        assert flags == [is_code for part, is_code in whole for _ in part], repr(text)


def _scan_time(n: int) -> float:
    """CPU time of scanning five texts, whole and in pieces: the fastest of three runs."""
    times: list[float] = []
    for _ in range(3):
        started = time.process_time()
        for text in ("```\n" * n, "```\n" + "x" * 4 * n, "- " * n, "`" * 4 * n, " " * 4 * n):
            split_code(text)
            splitter = CodeSplitter()
            for start in range(0, len(text), 7):
                splitter.feed(text[start : start + 7])
            splitter.flush()
        times.append(time.process_time() - started)
    return min(times)


def test_scanning_takes_linear_time() -> None:
    # Growth, not time, since CI runners can be many times slower: linear work grows 4x here and
    # quadratic work 16x. The floor is above the resolution of the clock on Windows.
    small = _scan_time(12_500)
    large = _scan_time(50_000)
    assert large < max(small, 0.02) * 8
