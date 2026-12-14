"""Tests for tools/check_public_hygiene.py.

Sample values are assembled at runtime so this file itself passes the check.
"""

from pathlib import Path

import pytest

from check_public_hygiene import load_denylist, scan_text, should_skip

AT = "@"


def rules(text: str) -> list[str]:
    return [f.rule for f in scan_text("sample.txt", text)]


@pytest.mark.parametrize(
    "ip",
    ["10.1.2.3", "172.16.0.9", "172.31.255.1", "192.168.50.20"],  # hygiene: allow
)
def test_flags_private_ipv4(ip: str) -> None:
    assert rules(f"host: {ip}") == ["private-ipv4"]


@pytest.mark.parametrize(
    "text", ["127.0.0.1", "192.0.2.10", "172.32.0.1", "version 110.1.2.3", "1.10.1.2.3"]
)
def test_ignores_public_and_documentation_addresses(text: str) -> None:
    assert rules(text) == []


def test_flags_real_looking_email() -> None:
    assert rules(f"owner: jane{AT}corp.nl") == ["email"]


@pytest.mark.parametrize(
    "address",
    [
        f"you{AT}example.com",
        f"ops{AT}mail.example.test",
        f"bot{AT}service.invalid",
        f"noreply{AT}vendor.com",
        f"git{AT}github.com",
        f"123+dev{AT}users.noreply.github.com",
        f"conduct{AT}polder-ai.org",
    ],
)
def test_allows_reserved_and_noreply_emails(address: str) -> None:
    assert rules(f"contact {address}") == []


def test_only_the_published_contact_of_the_project_domain_is_allowed() -> None:
    assert rules(f"owner: someone{AT}polder-ai.org") == ["email"]


def test_ignores_package_specifiers_and_decorators() -> None:
    text = '"packageManager": "pnpm@11.9.0"\n    @pytest.fixture\nuses: actions/checkout@v4'
    assert rules(text) == []


def test_flags_windows_drive_paths() -> None:
    assert rules("model: " + "C:" + "\\models\\x.gguf") == ["drive-path"]
    assert rules("root: " + "F:" + "\\\\share") == ["drive-path"]


def test_allow_marker_skips_line() -> None:
    assert rules("10.0.0.1  # hygiene: allow") == []


def test_reports_line_numbers() -> None:
    findings = list(scan_text("a.md", "ok\nok\nip 10.9.9.9\n"))  # hygiene: allow
    assert [(f.path, f.line) for f in findings] == [("a.md", 3)]


def test_private_denylist_terms_and_regexes(tmp_path: Path) -> None:
    denylist = tmp_path / "denylist.txt"
    denylist.write_text("# private terms\nAcmeCorp\nre:intranet\\.[a-z]+\n\n", encoding="utf-8")
    terms = load_denylist(denylist)

    text = "Built for ACMECORP\nsee intranet.local\nclean line"
    found = [(f.line, f.rule) for f in scan_text("x.md", text, terms)]

    assert found == [(1, "denylist[AcmeCorp]"), (2, r"denylist[re:intranet\.[a-z]+]")]


@pytest.mark.parametrize(
    "path",
    ["deploy/bundle/Polder.app/Contents/Resources/Polder.icns", "x/ICON.ICNS", "a/b.png", "c.ico"],
)
def test_binary_image_formats_are_skipped(path: str) -> None:
    assert should_skip(path)


@pytest.mark.parametrize("path", ["README.md", "deploy/bundle/Polder.app/Contents/Info.plist"])
def test_text_files_are_not_skipped(path: str) -> None:
    assert not should_skip(path)
