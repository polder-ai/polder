"""tools/diagnostics.py never shows the llama-server API key (#53).

The report is meant to be attached to an issue. run-all keeps the key, like the control token,
in the owner-only run file and in its children's environment. The report reads neither, but
any text that reaches it passes the redactor, which masks the key as it masks the control token:
a copy of a run file, a variable assignment, an ``Authorization`` header, the bare key.

    uv run pytest tools/tests/test_diagnostics_llama_key.py -q
"""

from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from diagnostics import Redactor  # noqa: E402

# Made like run-all makes the key and the control token (secrets.token_urlsafe(32)).
KEY = secrets.token_urlsafe(32)
TOKEN = secrets.token_urlsafe(32)


def _redactor() -> Redactor:
    return Redactor(home="/home/user.example", user_names=["user.example"])


def test_a_copy_of_the_run_file_shows_neither_the_token_nor_the_key() -> None:
    run_file = json.dumps(
        {"version": 1, "pid": 4242, "port": 50123, "token": TOKEN, "llama_api_key": KEY}, indent=2
    )

    text = _redactor().redact(run_file)

    assert KEY not in text
    assert TOKEN not in text
    assert '"pid": 4242' in text, "the rest of the file stays readable"


@pytest.mark.parametrize(
    "line",
    [
        f"LLAMA_API_KEY={KEY}",
        f"POLDER_LLAMA_API_KEY={KEY}",
        f"Authorization: Bearer {KEY}",
        f"[inference] request with key {KEY} refused",
    ],
)
def test_a_log_line_with_the_key_is_masked(line: str) -> None:
    assert KEY not in _redactor().redact(line)


def test_a_json_value_holding_the_key_is_masked() -> None:
    report = {"run": {"llama_api_key": KEY, "token": TOKEN, "pid": 4242}}

    redacted = _redactor().redact_value(report)

    assert KEY not in json.dumps(redacted)
    assert TOKEN not in json.dumps(redacted)
    assert redacted["run"]["pid"] == 4242
