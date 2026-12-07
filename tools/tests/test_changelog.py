"""Tests for tools/changelog.py: fragment rules, the release merge, and what failure leaves behind.

Offline, and only on files under ``tmp_path``: a pull request that adds nothing but a fragment
skips the Python tests, so no test here may read the repository's own ``changelog.d/`` or
``CHANGELOG.md``.

    uv run pytest tools/tests/test_changelog.py -q
"""

from __future__ import annotations

import datetime
import importlib.util
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load() -> Any:
    if "changelog" in sys.modules:
        return sys.modules["changelog"]
    spec = importlib.util.spec_from_file_location("changelog", TOOLS_DIR / "changelog.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


changelog = _load()

URL = "https://example.com/example/repo"

HEADER = """\
# Changelog

All notable changes to this project are documented in this file.

"""

OLDER = """\
## [0.1.0-beta.2] - 2026-01-02

The second beta, with an intro paragraph.

### Added

- An older entry (#1).

### Security

- An older fix that wraps and starts its next line with an issue reference (#2,
  #3), as the real file does.
"""

LINKS = f"""\
[Unreleased]: {URL}/compare/v0.1.0-beta.2...main
[0.1.0-beta.2]: {URL}/compare/v0.1.0-beta.1...v0.1.0-beta.2
[0.1.0-beta.1]: {URL}/releases/tag/v0.1.0-beta.1
"""

HAND = """\
### Added

- A hand-written addition that is long enough to wrap,
  with a continuation line (#228). Non-ASCII stays: naïve → café.
- A second hand-written addition.

### Changed

- A hand-written change (#163).

### Fixed

- A hand-written fix.

### Security

- A hand-written security note. See
  [CONTRIBUTING](CONTRIBUTING.md#releases-maintainers).
"""


def _text(unreleased: str = HAND) -> str:
    block = f"{unreleased}\n" if unreleased else ""
    return f"{HEADER}## [Unreleased]\n\n{block}{OLDER}\n{LINKS}"


def _repo(tmp_path: Path, text: str | None = None) -> Path:
    """A repository root with a changelog and the fragment README."""
    root = tmp_path / "repo"
    (root / "changelog.d").mkdir(parents=True)
    (root / "CHANGELOG.md").write_bytes((_text() if text is None else text).encode())
    (root / "changelog.d" / "README.md").write_bytes(b"# Fragments\n\nHow to write one.\n")
    return root


def _fragment(root: Path, name: str, content: str | bytes) -> Path:
    path = root / "changelog.d" / name
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


def _release(root: Path, *extra: str, version: str = "0.2.0") -> int:
    return changelog.main(["release", version, "--date", "2026-02-03", "--root", str(root), *extra])


def _check(root: Path) -> int:
    return changelog.main(["check", "--root", str(root)])


def _result(root: Path) -> str:
    return (root / "CHANGELOG.md").read_bytes().decode()


def _released(root: Path) -> str:
    """The new version section of a released changelog."""
    text = _result(root)
    return text[text.index("## [0.2.0]") : text.index("## [0.1.0-beta.2]")]


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _names(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "changelog.d").iterdir())


def test_fragments_follow_the_hand_written_entries(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _fragment(root, "9-from-a-fragment.added.md", "- Added by a fragment (#9).\n")
    _fragment(root, "10-another.fixed.md", "- Fixed by a fragment (#10).\n")
    assert _release(root) == 0
    section = _released(root)
    assert (
        "- A second hand-written addition.\n- Added by a fragment (#9).\n\n### Changed\n" in section
    )
    assert "- A hand-written fix.\n- Fixed by a fragment (#10).\n\n### Security\n" in section
    assert HAND.split("### Changed")[0].rstrip() in section  # verbatim, wrapping and all


def test_missing_sections_are_created_in_canonical_order(tmp_path: Path) -> None:
    hand = "### Removed\n\n- Gone.\n\n### Changed\n\n- Different.\n"  # out of order by hand
    root = _repo(tmp_path, _text(hand))
    for kind in ("security", "deprecated", "added", "fixed"):
        _fragment(root, f"{kind}-thing.{kind}.md", f"- A {kind} thing.\n")
    assert _release(root) == 0
    headings = [line for line in _released(root).splitlines() if line.startswith("### ")]
    assert headings == [f"### {name}" for name in changelog.SECTIONS]


def test_only_fragments_and_an_empty_unreleased_section(tmp_path: Path) -> None:
    root = _repo(tmp_path, _text(""))
    _fragment(root, "247-fragments.changed.md", "- Fragments (#247).\n")
    assert _release(root) == 0
    assert _result(root).startswith(
        f"{HEADER}## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\n"
        "### Changed\n\n- Fragments (#247).\n\n## [0.1.0-beta.2]"
    )


def test_only_hand_written_entries(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert _release(root) == 0
    assert _released(root) == f"## [0.2.0] - 2026-02-03\n\n{HAND}\n"


def test_an_empty_hand_written_section_is_omitted(tmp_path: Path) -> None:
    root = _repo(tmp_path, _text("### Added\n\n### Fixed\n\n- A fix.\n"))
    assert _release(root) == 0
    assert _released(root) == "## [0.2.0] - 2026-02-03\n\n### Fixed\n\n- A fix.\n\n"


def test_the_intro_paragraph_is_kept(tmp_path: Path) -> None:
    intro = "The third beta does one thing\nand says so over two lines.\n"
    root = _repo(tmp_path, _text(f"{intro}\n### Fixed\n\n- A fix.\n"))
    _fragment(root, "added-thing.added.md", "- A thing.\n")
    assert _release(root) == 0
    assert _released(root) == (
        f"## [0.2.0] - 2026-02-03\n\n{intro}\n### Added\n\n- A thing.\n\n### Fixed\n\n- A fix.\n\n"
    )


def test_fragments_sort_by_issue_number_then_name_and_issueless_last(tmp_path: Path) -> None:
    root = _repo(tmp_path, _text(""))
    expected = [
        "9-zebra.added.md",
        "10-alpha.added.md",
        "10-beta.added.md",
        "101.added.md",
        "2fa-login.added.md",  # digits followed by letters are not an issue number
        "aardvark.added.md",
    ]
    for name in reversed(expected):
        _fragment(root, name, f"- {name}\n")
    assert _release(root) == 0
    assert [line[2:] for line in _released(root).splitlines() if line.startswith("- ")] == expected


def test_several_bullets_and_continuation_lines_stay_byte_identical(tmp_path: Path) -> None:
    content = (
        "- First bullet that wraps onto\n"
        "  a continuation line, then names its issues (#4,\n"
        "  #5); and keeps  double  spaces.\n"
        "  - A nested bullet.\n"
        "- Second bullet with `code`, a hard break  \n"
        "  and “quotes”.\n"
    )
    root = _repo(tmp_path, _text(""))
    _fragment(root, "4-two.fixed.md", f"\n\n{content}\n\n")  # blank lines at the ends are trimmed
    assert _release(root) == 0
    assert _released(root) == f"## [0.2.0] - 2026-02-03\n\n### Fixed\n\n{content}\n"


@pytest.mark.parametrize("head", ["main", "release/0.1"])
def test_compare_links_come_from_the_file(tmp_path: Path, head: str) -> None:
    root = _repo(tmp_path, _text().replace("...main", f"...{head}"))
    assert _release(root) == 0
    assert _result(root).endswith(
        f"[Unreleased]: {URL}/compare/v0.2.0...{head}\n"
        f"[0.2.0]: {URL}/compare/v0.1.0-beta.2...v0.2.0\n"
        f"[0.1.0-beta.2]: {URL}/compare/v0.1.0-beta.1...v0.1.0-beta.2\n"
        f"[0.1.0-beta.1]: {URL}/releases/tag/v0.1.0-beta.1\n"
    )


def test_everything_below_the_new_section_is_byte_identical(tmp_path: Path) -> None:
    older = OLDER + "\n\n- Odd spacing   \n\ttabs and   trailing blanks stay.  \n"
    text = f"{HEADER}## [Unreleased]\n\n{HAND}\n{older}\n{LINKS}"
    root = _repo(tmp_path, text)
    _fragment(root, "thing.added.md", "- A thing.\n")
    assert _release(root) == 0
    result = _result(root)
    assert result.startswith(HEADER)
    below_before = text[text.index("## [0.1.0-beta.2]") : text.index("[Unreleased]:")]
    below_after = result[result.index("## [0.1.0-beta.2]") : result.index("[Unreleased]:")]
    assert below_after == below_before
    assert result.endswith(LINKS.split("\n", 1)[1])


def test_a_first_release_ends_at_the_link_block(tmp_path: Path) -> None:
    link = f"[Unreleased]: {URL}/compare/abc1234...main\n"
    root = _repo(tmp_path, f"{HEADER}## [Unreleased]\n\n### Added\n\n- Everything.\n\n{link}")
    assert _release(root) == 0
    assert _result(root) == (
        f"{HEADER}## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\n### Added\n\n- Everything.\n\n"
        f"[Unreleased]: {URL}/compare/v0.2.0...main\n[0.2.0]: {URL}/compare/abc1234...v0.2.0\n"
    )


def test_golden_release(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _fragment(root, "247-changelog-fragments.changed.md", "- Fragments replace edits (#247).\n")
    _fragment(root, "250-old-flag.deprecated.md", "- The old flag is deprecated (#250).\n")
    _fragment(root, "typo.fixed.md", "- A typo in a message is fixed.\n")
    assert _release(root) == 0
    expected = f"""\
# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

## [0.2.0] - 2026-02-03

### Added

- A hand-written addition that is long enough to wrap,
  with a continuation line (#228). Non-ASCII stays: naïve → café.
- A second hand-written addition.

### Changed

- A hand-written change (#163).
- Fragments replace edits (#247).

### Deprecated

- The old flag is deprecated (#250).

### Fixed

- A hand-written fix.
- A typo in a message is fixed.

### Security

- A hand-written security note. See
  [CONTRIBUTING](CONTRIBUTING.md#releases-maintainers).

## [0.1.0-beta.2] - 2026-01-02

The second beta, with an intro paragraph.

### Added

- An older entry (#1).

### Security

- An older fix that wraps and starts its next line with an issue reference (#2,
  #3), as the real file does.

[Unreleased]: {URL}/compare/v0.2.0...main
[0.2.0]: {URL}/compare/v0.1.0-beta.2...v0.2.0
[0.1.0-beta.2]: {URL}/compare/v0.1.0-beta.1...v0.1.0-beta.2
[0.1.0-beta.1]: {URL}/releases/tag/v0.1.0-beta.1
"""
    assert _result(root) == expected


def test_release_deletes_the_fragments_and_keeps_the_readme(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-one.added.md", "- One.\n")
    _fragment(root, "2-two.fixed.md", "- Two.\n")
    assert _release(root) == 0
    assert _names(root) == ["README.md"]
    assert sorted(path.name for path in root.iterdir()) == ["CHANGELOG.md", "changelog.d"]
    assert "released 0.2.0: 2 fragment(s)" in capsys.readouterr().out


def test_a_dry_run_prints_the_new_part_and_changes_nothing(
    tmp_path: Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    root = _repo(tmp_path, _text("### Added\n\n- Naïve → café.\n"))
    _fragment(root, "1-one.added.md", "- One 漢.\n")
    before = _snapshot(root)
    assert _release(root, "--dry-run") == 0
    assert _snapshot(root) == before
    expected = (
        "## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\n"
        "### Added\n\n- Naïve → café.\n- One 漢.\n\n"
        f"[Unreleased]: {URL}/compare/v0.2.0...main\n"
        f"[0.2.0]: {URL}/compare/v0.1.0-beta.2...v0.2.0\n"
    )
    assert capsysbinary.readouterr().out == expected.encode()


def test_the_date_defaults_to_today(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    before = datetime.date.today()
    assert changelog.main(["release", "0.2.0", "--root", str(root)]) == 0
    days = {before.isoformat(), datetime.date.today().isoformat()}
    assert any(f"## [0.2.0] - {day}\n" in _result(root) for day in days)


def test_crlf_and_a_bom_in_fragments_do_not_reach_the_changelog(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-windows.added.md", b"\xef\xbb\xbf- From Notepad,\r\n  two lines.\r\n\r\n")
    assert _release(root) == 0
    data = (root / "CHANGELOG.md").read_bytes()
    assert b"\r" not in data
    assert b"\xef\xbb\xbf" not in data
    assert b"- From Notepad,\n  two lines.\n" in data


def test_check_accepts_a_valid_repository(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "247-x.removed.md", "- Gone (#247).\n")
    _fragment(root, f"{'a' * 61}.security.md", "- The longest slug.\n")
    before = _snapshot(root)
    assert _check(root) == 0
    assert _snapshot(root) == before
    assert "OK: 2 fragment(s)" in capsys.readouterr().out


def test_a_missing_fragment_directory_means_no_fragments(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    shutil.rmtree(root / "changelog.d")  # a release line cut before changelog.d existed
    assert _check(root) == 0
    assert _release(root) == 0


def test_a_finder_ds_store_file_is_ignored_and_kept(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    store = _fragment(root, ".DS_Store", b"\x00\x00\x00\x01Bud1")
    _fragment(root, "1-x.added.md", "- Something.\n")
    assert _check(root) == 0
    assert _release(root) == 0
    assert store.exists()


@pytest.mark.parametrize(
    "name",
    [
        "247.fix.md",
        "247-x.md",
        "247-X.fixed.md",
        "247_x.fixed.md",
        "-x.fixed.md",
        "x.fixed.MD",
        "x.fixed.txt",
        "readme.txt",
        ".gitkeep",
        f"{'a' * 62}.fixed.md",
    ],
)
def test_a_stray_file_fails_and_is_never_dropped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    root = _repo(tmp_path)
    _fragment(root, name, "- Something.\n")
    before = _snapshot(root)
    assert _check(root) == 1
    assert _release(root) == 1
    assert _snapshot(root) == before
    assert (
        f"[changelog] ERROR: 'changelog.d/{name}': not a fragment name" in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "the file is empty"),
        (b"\n  \n", "the file is empty"),
        (b"Text without a bullet.\n", "line 1: the entry must start with '- '"),
        (b"\n  - Indented first.\n", "line 2: the entry must start with '- '"),
        (b"- One.\n\n- Two.\n", "line 2: blank line inside the entry"),
        (b"- One\nnot indented.\n", "line 2: a line must start with"),
        (b"- One\n one space.\n", "line 2: a line must start with"),
        (b"### Added\n\n- One.\n", "line 1: headings are not allowed"),
        (b"- One.\n## [9.9.9]\n", "line 2: headings are not allowed"),
        (b"- One.\n  ### Added\n", "line 2: headings are not allowed"),
        (b"- # One\n", "line 1: headings are not allowed"),
        (b"- One\r  two.\n", "line 1: carriage return without a line feed"),
        (b"- Latin-1 caf\xe9.\n", "not valid UTF-8"),
        (b"- A \x1b[2J clear screen.\n", "line 1: control or text-direction character U+001B"),
        (b"- A nul.\x00\n", "line 1: control or text-direction character U+0000"),
        (b"- One\n  a bell\x07.\n", "line 2: control or text-direction character U+0007"),
        (b"- Delete\x7f.\n", "line 1: control or text-direction character U+007F"),
        ("- A C1 \x9b31m.\n".encode(), "line 1: control or text-direction character U+009B"),
        ("- Over \u202eride.\n".encode(), "line 1: control or text-direction character U+202E"),
        ("- Iso \u2066late.\n".encode(), "line 1: control or text-direction character U+2066"),
    ],
)
def test_invalid_fragment_content_fails_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes, message: str
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-good.added.md", "- Fine.\n")
    _fragment(root, "2-bad.fixed.md", content)
    before = _snapshot(root)
    assert _check(root) == 1
    assert _release(root) == 1
    assert _snapshot(root) == before
    assert f"'changelog.d/2-bad.fixed.md': {message}" in capsys.readouterr().err


def test_tabs_and_the_neighbors_of_the_refused_ranges_are_allowed(tmp_path: Path) -> None:
    content = "- A\ttab, a no-break\xa0space, \u200e \u2029 \u202f \u2065 \u206a.\n"
    root = _repo(tmp_path)
    _fragment(root, "1-x.added.md", content)
    assert _release(root) == 0
    assert content in _result(root)


def _edit(old: str, new: str) -> Callable[[Path], None]:
    def apply(root: Path) -> None:
        text = _result(root)
        assert old in text
        (root / "CHANGELOG.md").write_bytes(text.replace(old, new, 1).encode())

    return apply


LINK = f"[Unreleased]: {URL}/compare/v0.1.0-beta.2...main\n"


def _latin1(root: Path) -> None:
    path = root / "CHANGELOG.md"
    path.write_bytes(path.read_bytes().replace("café".encode(), b"caf\xe9"))


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_edit("## [Unreleased]", "## [Next]"), "heading, found 0"),
        (_edit("## [0.1.0-beta.2]", "## [Unreleased]\n\n## [0.1.0-beta.2]"), "heading, found 2"),
        (_edit("### Changed", "### Improved"), "unknown section 'Improved'"),
        (_edit("### Fixed", "### Added"), "section 'Added' twice"),
        (_edit(LINK, ""), "compare/<from>...<to>"),
        (_edit(LINK, LINK + LINK), "compare/<from>...<to>"),
        (_edit(LINK, f"[Unreleased]: {URL}/releases\n"), "compare/<from>...<to>"),
        (_latin1, "CHANGELOG.md: not valid UTF-8"),
        (lambda root: (root / "CHANGELOG.md").unlink(), "cannot read CHANGELOG.md"),
        (lambda root: (root / "changelog.d" / "sub").mkdir(), "'changelog.d/sub': not a regular"),
    ],
)
def test_a_broken_changelog_fails_and_changes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: Callable[[Path], None],
    message: str,
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-good.added.md", "- Fine.\n")
    damage(root)
    before = _snapshot(root)
    assert _check(root) == 1
    assert _release(root) == 1
    assert _snapshot(root) == before
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("0.2", "is not a SemVer version"),
        ("v0.2.0", "is not a SemVer version"),
        ("0.2.0+build", "is not a SemVer version"),
        ("0.2.0\n", "is not a SemVer version"),
        ("0.2.0b3", "use 0.2.0-beta.3"),
        ("0.2.0a1", "use 0.2.0-alpha.1"),
        ("0.2.0rc2", "use 0.2.0-rc.2"),
        ("0.1.0-beta.2", "already has a heading"),
    ],
)
def test_a_refused_version_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str, message: str
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-good.added.md", "- Fine.\n")
    before = _snapshot(root)
    assert _release(root, version=version) == 1
    assert _snapshot(root) == before
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("unreleased", ["", "### Added\n\n### Fixed\n"])
def test_nothing_to_release_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], unreleased: str
) -> None:
    root = _repo(tmp_path, _text(unreleased))
    before = _snapshot(root)
    assert _check(root) == 0
    assert _release(root) == 1
    assert _snapshot(root) == before
    assert "nothing to release" in capsys.readouterr().err


def test_every_problem_is_listed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path)
    _edit("### Changed", "### Improved")(root)
    _edit(LINK, "")(root)
    _fragment(root, "247.fix.md", "- Wrong name.\n")
    _fragment(root, "1-bad.added.md", "No bullet.\n\nStill none.\n")
    assert _check(root) == 1
    errors = capsys.readouterr().err.splitlines()
    assert all(line.startswith("[changelog] ERROR: ") for line in errors)
    assert len(errors) == 6  # section, link, name, and three content problems
    assert _release(root, version="0.2.0b3") == 1
    assert len(capsys.readouterr().err.splitlines()) == 7  # and the version


def test_a_symlink_is_not_a_fragment(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _repo(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"- Elsewhere.\n")
    try:
        os.symlink(outside, root / "changelog.d" / "link.added.md")
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    assert _check(root) == 1
    assert "not a regular file" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["changelog.d", "CHANGELOG.md"])
def test_a_symlinked_fragment_directory_or_changelog_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-good.added.md", "- Fine.\n")
    before = _snapshot(root)
    is_symlink = Path.is_symlink
    # Patched, so that the test also runs on Windows without the right to create symlinks.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda self: self == root / name or is_symlink(self))
        assert _check(root) == 1
        assert _release(root) == 1
        assert _release(root, "--dry-run") == 1
    assert _snapshot(root) == before
    output = capsys.readouterr()
    assert output.out == ""
    assert "is a symlink" in output.err
    assert name in output.err


@pytest.mark.parametrize(
    ("line", "parts"),
    [
        (f"[Unreleased]: {URL}/compare/v1...main", (URL, "v1", "main")),
        ("[Unreleased]:\t u/compare/v1...release/0.1  ", ("u", "v1", "release/0.1")),
        ("[Unreleased]: u/compare/a/compare/b...c", ("u/compare/a", "b", "c")),
        ("[Unreleased]: u/compare/a...b/compare/c", ("u", "a", "b/compare/c")),
        ("[Unreleased]: u/compare/a...b...c", ("u", "a", "b...c")),
        ("[Unreleased]: u/compare/....x", ("u", ".", "x")),
        ("[Unreleased]:u/compare/a...b", None),
        ("[Unreleased]: u/compare/a...b c", None),
        ("[Unreleased]: u /compare/a...b", None),
        ("[Unreleased]: /compare/a...b", None),
        ("[Unreleased]: u/compare/...b", None),
        ("[Unreleased]: u/compare/a...", None),
        ("[Unreleased]: u/compare/a..b", None),
        ("[Unreleased]: ...u/compare/a", None),
        ("[Unreleased]: ", None),
        (" [Unreleased]: u/compare/a...b", None),
    ],
)
def test_the_compare_link_line(line: str, parts: tuple[str, str, str] | None) -> None:
    expected = None if parts is None else changelog.CompareLink(*parts)
    assert changelog.parse_compare_link(line) == expected


def test_a_long_link_line_is_parsed_in_linear_time() -> None:
    line = "[Unreleased]: u" + "/compare/" * 50_000  # a backtracking pattern needs minutes
    started = time.perf_counter()
    assert changelog.parse_compare_link(line) is None
    assert changelog.parse_compare_link(f"{line}a...b") is not None
    assert time.perf_counter() - started < 5


def test_a_failed_write_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-good.added.md", "- Fine.\n")
    before = _snapshot(root)

    def refuse(source: Any, target: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(changelog.os, "replace", refuse)
    assert _release(root) == 1
    assert _snapshot(root) == before  # no temporary file left behind either
    assert "cannot write CHANGELOG.md" in capsys.readouterr().err


def test_a_failed_delete_names_the_file_and_says_not_to_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    _fragment(root, "1-stuck.added.md", "- Stuck.\n")
    _fragment(root, "2-free.added.md", "- Free.\n")
    unlink = Path.unlink

    def stubborn(self: Path, missing_ok: bool = False) -> None:
        if self.name == "1-stuck.added.md":
            raise PermissionError(13, "Permission denied")
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", stubborn)
    assert _release(root) == 1
    assert "## [0.2.0] - 2026-02-03" in _result(root)
    assert _names(root) == ["1-stuck.added.md", "README.md"]
    err = capsys.readouterr().err
    assert "'changelog.d/1-stuck.added.md'" in err
    assert "2-free" not in err
    assert "delete them by hand; do not run release again" in err


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["publish"],
        ["release"],
        ["release", "0.2.0", "--date", "2026-02-30"],
        ["release", "0.2.0", "--date", "20260203"],
    ],
)
def test_usage_errors_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        changelog.main(argv)
    assert caught.value.code == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_two_branches_each_add_a_fragment_without_a_conflict(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    config = tmp_path / "gitconfig"
    config.write_bytes(b"")
    hooks = tmp_path / "no-hooks"
    hooks.mkdir()
    # Nothing of the user's git setup applies: no global or system config, signing, or hooks.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    def git(*args: str) -> None:
        options = ["-c", f"core.hooksPath={hooks}", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", *options, *args], cwd=root, env=env, check=True, capture_output=True)

    git("init", "-q")
    git("symbolic-ref", "HEAD", "refs/heads/main")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    for branch, name in (("feature/one", "1-one.added.md"), ("feature/two", "2-two.added.md")):
        git("checkout", "-q", "-b", branch, "main")
        _fragment(root, name, f"- From {branch}.\n")
        git("add", f"changelog.d/{name}")
        git("commit", "-q", "-m", branch)
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "-m", "one", "feature/one")
    git("merge", "-q", "--no-ff", "-m", "two", "feature/two")  # would raise on a conflict

    assert _release(root) == 0
    assert "- From feature/one.\n- From feature/two.\n" in _released(root)
