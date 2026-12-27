"""The stored OCR switch (issue #472): what is written is read back, a damaged file is refused.

uv run pytest packages/sdk/tests/test_ocr_choice.py -q
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from polder_sdk import ocr_choice


def test_the_choice_lies_next_to_the_config_and_is_private(tmp_path: Path) -> None:
    file = ocr_choice.choice_file(tmp_path / "agent" / "config.yaml")
    assert file == tmp_path / "agent" / "ocr.json"
    assert ocr_choice.read_choice(file) is None

    for enabled in (False, True):
        ocr_choice.write_choice(file, enabled)
        assert ocr_choice.read_choice(file) is enabled
    assert [p.name for p in file.parent.iterdir()] == ["ocr.json"]  # no temporary file left
    if os.name == "posix":
        assert file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b"[]",
        b"\xff",
        b'{"enabled": true}',
        b'{"schema_version": 2, "enabled": true}',
        b'{"schema_version": 1, "enabled": "no"}',
        b" " * (ocr_choice.MAX_CHOICE_BYTES + 1),
    ],
)
def test_a_damaged_choice_is_refused(tmp_path: Path, content: bytes) -> None:
    file = tmp_path / "ocr.json"
    file.write_bytes(content)
    with pytest.raises(ocr_choice.OcrChoiceError, match=r"ocr\.json is not a valid OCR choice"):
        ocr_choice.read_choice(file)
