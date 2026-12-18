"""Tests for polder_sdk.redact: the rules every report a user can share goes through (#283).

The rules themselves are tested in depth in tools/tests/test_diagnostics.py, through the names
``tools/diagnostics.py`` re-exports. Here: a whole synthetic report, as the status icon's doctor
report would carry it, comes out without the secrets and private paths in it.

    uv run pytest packages/sdk/tests/test_redact.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from polder_sdk.redact import (
    PLACEHOLDER_WITHHELD,
    REPORT_HEADER,
    Redactor,
    make_redactor,
    names_a_document,
    redact_report,
    withhold_or_redact,
)

HOME = Path("/home/tester.example")
ROOT = HOME / "Downloads" / "polder-0.1.0"
DATA = HOME / ".local" / "share" / "polder"
TOKEN = "Zm9vYmFyYmF6cXV4cXV1eHF1dXhmb29iYXJiYXo"  # 39 key-like characters
KEY = "sk-example0123456789abcdef"
OTHER_WINDOWS_ACCOUNT = r"D:\Users\other.account\AppData"  # hygiene: allow

REPORT = f"""Polder doctor ({ROOT})
OK    data directory: {DATA}
WARN  agents/filesystem reads {HOME}/Documents/Contracts/acme-offer.docx
FAIL  gateway: GET http://127.0.0.1:8080/api/ask?q=private+question answered 500
      Authorization: Bearer {TOKEN}
      api_key={KEY}
      contact tester.example or support@example.com
      account S-1-5-21-1004336348-1177238915-682003330-1001
      another account: /Users/someone.else/Library and {OTHER_WINDOWS_ACCOUNT}
"""


def test_a_synthetic_doctor_report_is_redacted() -> None:
    redactor = make_redactor({"USER": "tester.example"}, ROOT, DATA, home=HOME)

    text = redactor.redact(REPORT)

    for private in (
        str(HOME),
        "tester.example",
        TOKEN,
        KEY,
        "private+question",
        "support@example.com",
        "S-1-5-21-1004336348",
        "someone.else",
        "other.account",
    ):
        assert private not in text, private
    assert "Polder doctor (<repo>)" in text
    assert "data directory: <data>" in text
    assert "~/Documents/Contracts/<document>.docx" in text
    assert "acme-offer" not in text
    assert "GET http://127.0.0.1:8080/api/ask answered 500" in text
    assert "Authorization: <redacted>" in text
    assert "api_key=<redacted>" in text
    assert "<email>" in text
    assert "<sid>" in text


def test_a_log_line_with_a_question_is_withheld() -> None:
    redactor = make_redactor({}, ROOT, None, home=HOME)
    line = 'INFO ask {"question": "what does the contract with ACME say?"}'
    assert withhold_or_redact(line, redactor, 300) == PLACEHOLDER_WITHHELD


# ---------------------------------------------------------------------------
# What the security review found in reports (#283): servers, shares, document names, folders
# ---------------------------------------------------------------------------

POOL_LINE = (
    "WARNING urllib3.connectionpool Retrying: HTTPSConnectionPool("
    "host='intranet.corp.example.test', port=443): Max retries exceeded with url: "
    "/sites/Legal/Lists/Salaries?view=all&owner=jdoe (Caused by NewConnectionError)"
)
UNC_LINE = r"ERROR cannot read \\fileserver01.corp.example.test\Legal$\2024\Offer ACME.pdf"
PNG_LINE = r"INFO indexed file=C:\Scans\Passport Jane.png pages=1"  # hygiene: allow
ONEDRIVE = r"C:\Users\jdoe\OneDrive - Example Holding B.V.\Polder"  # hygiene: allow


def test_a_connection_pools_server_and_the_query_of_its_url_are_masked() -> None:
    text = Redactor().redact(POOL_LINE)
    assert "intranet" not in text
    assert "Salaries?" not in text
    assert "jdoe" not in text
    assert "host='<host>', port=443" in text
    assert "url: /sites/Legal/Lists/Salaries (Caused by" in text


@pytest.mark.parametrize(
    "line",
    [
        "HTTPConnectionPool(host='127.0.0.1', port=8080): Max retries exceeded with url: /health",
        "Host: localhost:8080",
        "Host: [::1]:8080",
        "bound host=0.0.0.0",
    ],
)
def test_a_loopback_or_unspecified_host_stays(line: str) -> None:
    assert Redactor().redact(line) == line


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        ("Host: intranet.example.test:8443", "Host: <host>"),
        ('{"host": "192.0.2.10"}', '{"host": "<host>"}'),
        ("server_hostname='db.example.test'", "server_hostname='<host>'"),
    ],
)
def test_a_server_in_a_host_field_is_masked(line: str, masked: str) -> None:
    assert Redactor().redact(line) == masked


@pytest.mark.parametrize(
    ("path", "masked"),
    [
        (r"\\fs01\Legal\x", r"\\<host>\<share>\x"),
        (r"\\\\fs01\\Legal\\x", r"\\\\<host>\\<share>\\x"),  # escaped in JSON
        (r"\\?\UNC\fs01\Legal\x", r"\\?\UNC\<host>\<share>\x"),
        ("//fs01/Legal/x", "//<host>/<share>/x"),
    ],
)
def test_a_network_path_loses_its_server_and_share(path: str, masked: str) -> None:
    assert Redactor().redact(f"open {path} failed") == f"open {masked} failed"


def test_local_device_paths_and_urls_are_not_network_paths() -> None:
    line = r"pipe \\.\pipe\polder-1 and \\?\C:\x and http://example.com/a"  # hygiene: allow
    assert Redactor().redact(line) == line


@pytest.mark.parametrize(
    "line",
    [
        UNC_LINE,
        PNG_LINE,
        "INFO indexed file=scan.PNG done",
        "opened /srv/share/Q3 Board minutes.docx",
        "attachment Notes.msg (12 kB)",
    ],
)
def test_a_log_line_that_names_a_document_is_withheld(line: str) -> None:
    assert names_a_document(line)
    assert withhold_or_redact(line, Redactor(), 300) == PLACEHOLDER_WITHHELD


@pytest.mark.parametrize(
    "line",
    ["GET /api/health 200", "loaded tools/run-all.yaml", "model qwen.gguf", "version 1.2.3"],
)
def test_a_line_without_a_document_is_not_withheld(line: str) -> None:
    assert not names_a_document(line)
    assert withhold_or_redact(line, Redactor(), 300) == line


def test_a_document_name_is_masked_where_a_line_is_not_withheld() -> None:
    text = Redactor().redact(f"{UNC_LINE}\n{PNG_LINE}")
    assert "Offer" not in text
    assert "ACME" not in text
    assert "Passport" not in text
    assert r"\\<host>\<share>\2024\<document>.pdf" in text
    assert r"file=C:\Scans\<document>.png pages=1" in text  # hygiene: allow


def test_the_organization_of_a_business_onedrive_is_masked() -> None:
    text = Redactor().redact(f"data in {ONEDRIVE}")
    assert "Example Holding" not in text
    assert "OneDrive - <org>" in text


@pytest.mark.parametrize(
    ("line", "masked"),
    [
        (r"C:\Users\Jane Doe\AppData\x", r"C:\Users\<user>\AppData\x"),  # hygiene: allow
        ("C:/Users/Jane Doe/AppData/x", "C:/Users/<user>/AppData/x"),
        (r"C:\\Users\\Jane Doe\\x", r"C:\\Users\\<user>\\x"),  # hygiene: allow
        (r'path="C:\Users\Jane Doe"', r'path="C:\Users\<user>"'),  # hygiene: allow
        ("/Users/Jane Doe/Library/x", "/Users/<user>/Library/x"),
        ("/home/Jane Q Doe/.cache", "/home/<user>/.cache"),
        ("ends in /home/Jane Doe", "ends in /home/<user>"),
        # A name followed by more text is taken up to the first space only.
        ("/home/dave and /home/erin", "/home/<user> and /home/<user>"),
    ],
)
def test_another_accounts_folder_with_a_space_is_masked_whole(line: str, masked: str) -> None:
    assert Redactor().redact(line) == masked


def test_a_doctor_report_withholds_document_lines_and_keeps_line_ends() -> None:
    redactor = make_redactor({}, ROOT, DATA, home=HOME)
    text = f"OK    data: {DATA}\r\nWARN  cannot read {HOME}/Contracts/offer.docx\nlast"
    assert redact_report(text, redactor) == (f"OK    data: <data>\r\n{PLACEHOLDER_WITHHELD}\nlast")


def test_the_report_header_asks_to_read_before_sharing() -> None:
    assert "before you share" in REPORT_HEADER
    assert not names_a_document(REPORT_HEADER)
    assert Redactor().redact(REPORT_HEADER) == REPORT_HEADER
