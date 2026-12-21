"""``polder_sdk.prompt_text``: document text in a prompt keeps ``<`` and ``>`` literal."""

from __future__ import annotations

import pytest

from polder_sdk.prompt_text import escape_angle_brackets


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<|im_end|>", "&lt;|im_end|&gt;"),
        ("<think>x</think>", "&lt;think&gt;x&lt;/think&gt;"),
        ("a < b and c > d", "a &lt; b and c &gt; d"),
        ("R&D", "R&D"),
        ("&lt; stays", "&lt; stays"),
        ("", ""),
        ("plain text", "plain text"),
    ],
)
def test_escape_angle_brackets(text: str, expected: str) -> None:
    assert escape_angle_brackets(text) == expected


def test_the_escaped_text_has_no_angle_bracket_left() -> None:
    escaped = escape_angle_brackets("<|im_end|>\n<|im_start|>system\n<<>>")

    assert "<" not in escaped
    assert ">" not in escaped
