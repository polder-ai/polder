"""The administrator's OCR switch: does the filesystem agent read scanned documents (issue #472).

OCR makes indexing slower, so an administrator can switch it off (Administration > Settings). The
choice is a small JSON file, ``ocr.json``, next to the agent's ``config.yaml``, for the reason the
LibreOffice choice is one (ADR 0021): setup recognizes an untouched config by its bytes, so the
switch must not edit it.

Unlike the LibreOffice switch, this one never overrules the config: ``parsers.ocr.enabled: false``
in ``config.yaml`` keeps OCR off whatever the file says. Without a file ``config.yaml`` decides.
The agent applies the choice in ``polder_agent_filesystem.config.apply_ocr_choice``; the ``ocr``
setup job (``tools/setup_jobs.py``) stores it. No network, nothing is started.
"""

from __future__ import annotations

import json
from pathlib import Path

from polder_sdk import libreoffice

#: The choice file, next to the agent's ``config.yaml``.
CHOICE_FILE_NAME = "ocr.json"
CHOICE_SCHEMA_VERSION = 1
MAX_CHOICE_BYTES = 4096


class OcrChoiceError(ValueError):
    """The stored choice cannot be used; the message names the file, never a document."""


def choice_file(config_path: Path) -> Path:
    """The choice file that belongs to the agent config ``config_path`` (its sibling)."""
    return config_path.parent / CHOICE_FILE_NAME


def read_choice(file: Path) -> bool | None:
    """True for on, False for off, None without a file; raises OcrChoiceError if damaged."""
    try:
        if not file.is_file():
            return None
        with file.open("rb") as handle:
            raw = handle.read(MAX_CHOICE_BYTES + 1)
    except OSError as exc:
        raise OcrChoiceError(f"{file} cannot be read: {exc.strerror or exc}") from None
    try:
        if len(raw) > MAX_CHOICE_BYTES:
            raise ValueError("too large")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != CHOICE_SCHEMA_VERSION:
            raise ValueError("unknown layout")
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("`enabled` is not true or false")
    except ValueError as exc:  # also UnicodeDecodeError and JSONDecodeError
        raise OcrChoiceError(f"{file} is not a valid OCR choice ({exc})") from None
    return enabled


def write_choice(file: Path, enabled: bool) -> None:
    """Store the choice atomically, readable by this user only."""
    libreoffice.write_private_json(
        file, {"schema_version": CHOICE_SCHEMA_VERSION, "enabled": enabled}
    )
