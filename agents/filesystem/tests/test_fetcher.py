"""Scanner tests using tmp_path trees."""

from pathlib import Path

import pytest
import yaml

from polder_agent_filesystem.config import SourceRootConfig, SourcesConfig
from polder_agent_filesystem.fetcher.filesystem_fetcher import (
    RootUnavailableError,
    scan_all_roots,
    scan_root,
)


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "doc1.docx").write_bytes(b"x" * 200)
    (tmp_path / "sub" / "doc2.pdf").write_bytes(b"y" * 300)
    (tmp_path / "sub" / "deep" / "sheet.xlsx").write_bytes(b"z" * 400)
    (tmp_path / "ignore.txt").write_bytes(b"t" * 200)  # extension filter
    (tmp_path / "~$temp.docx").write_bytes(b"l" * 200)  # exclude pattern
    (tmp_path / "tiny.docx").write_bytes(b"s" * 10)  # below min size
    (tmp_path / "huge.pdf").write_bytes(b"h" * (2 * 1024 * 1024))  # above max
    return tmp_path


def _sources(root: Path) -> SourcesConfig:
    return SourcesConfig(
        roots=[SourceRootConfig(key="test", path=str(root), enabled=True)],
        exclude_patterns=["~$*", "*.tmp"],
        follow_symlinks=False,
        max_file_size_mb=1,
    )


def _parsable(files) -> list[str]:
    """Names of files the scanner expects to be parsed (skip_reason unset)."""
    return sorted(f.relpath.replace("\\", "/") for f in files if not f.skip_reason)


def test_scan_finds_allowed_extensions_recursively(tree):
    sources = _sources(tree)
    files = scan_root(sources.roots[0], sources, {"pdf", "docx", "xlsx"}, min_file_size_bytes=100)
    assert _parsable(files) == ["doc1.docx", "sub/deep/sheet.xlsx", "sub/doc2.pdf"]
    by_name = {f.relpath.replace("\\", "/"): f for f in files}
    assert by_name["doc1.docx"].extension == "docx"
    assert by_name["doc1.docx"].size_bytes == 200
    assert by_name["doc1.docx"].root_key == "test"


def test_oversized_file_is_returned_flagged_not_dropped(tree):
    """It must stay visible: dropping it here would make it indistinguishable
    from a deleted file and it would silently go 'missing'."""
    sources = _sources(tree)
    files = scan_root(sources.roots[0], sources, {"pdf", "docx", "xlsx"}, min_file_size_bytes=100)
    by_name = {f.relpath.replace("\\", "/"): f for f in files}
    assert "huge.pdf" in by_name, "oversized file was dropped from the scan"
    huge = by_name["huge.pdf"]
    assert huge.skip_reason is not None
    assert "oversized" in huge.skip_reason
    assert "max_file_size_mb=1" in huge.skip_reason
    assert huge.size_bytes == 2 * 1024 * 1024
    # Everything else stays unflagged.
    assert all(f.skip_reason is None for n, f in by_name.items() if n != "huge.pdf")


def test_root_exclude_prunes_subtree(tree):
    sources = _sources(tree)
    sources.roots[0].exclude = ["sub"]
    files = scan_root(sources.roots[0], sources, {"pdf", "docx", "xlsx"}, min_file_size_bytes=100)
    assert _parsable(files) == ["doc1.docx"]


def test_root_exclude_matches_relative_path(tree):
    sources = _sources(tree)
    # "/" also matches on Windows: fnmatch normcases both sides to "\".
    sources.roots[0].exclude = ["sub/deep"]
    files = scan_root(sources.roots[0], sources, {"pdf", "docx", "xlsx"}, min_file_size_bytes=100)
    assert _parsable(files) == ["doc1.docx", "sub/doc2.pdf"]


def test_unreachable_root_raises(tmp_path):
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="gone", path=str(tmp_path / "nope"), enabled=True)],
    )
    with pytest.raises(RootUnavailableError):
        scan_root(sources.roots[0], sources, {"pdf"})


def test_disabled_root_skipped(tree):
    sources = _sources(tree)
    sources.roots[0].enabled = False
    assert scan_all_roots(sources, {"pdf"}) == {}


# --- Files skipped for an unsupported extension ------------------------------------


def _unsupported_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "INFO" and "unsupported extension" in r.getMessage()
    ]


def test_unsupported_files_are_summarized_in_one_info_line(tmp_path, caplog):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.pdf").write_bytes(b"p" * 200)
    (tmp_path / "notes.txt").write_bytes(b"t" * 200)
    (tmp_path / "sub" / "more.txt").write_bytes(b"t" * 200)
    (tmp_path / "sub" / "photo.PNG").write_bytes(b"i" * 200)
    (tmp_path / "Makefile").write_bytes(b"m" * 200)
    sources = _sources(tmp_path)
    with caplog.at_level("INFO", logger="filesystem.fetcher"):
        files = scan_all_roots(sources, {"pdf"}, min_file_size_bytes=100)
    assert _parsable(files["test"]) == ["a.pdf"]
    lines = _unsupported_lines(caplog)
    assert len(lines) == 1, lines
    assert "Skipped 4 file(s)" in lines[0]
    assert "txt (2)" in lines[0]
    assert "png (1)" in lines[0]
    assert "(none) (1)" in lines[0]
    assert "pdf" not in lines[0]


def test_the_summary_counts_across_all_roots_in_one_line(tmp_path, caplog):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    (tmp_path / "one" / "a.txt").write_bytes(b"t" * 200)
    (tmp_path / "two" / "b.txt").write_bytes(b"t" * 200)
    sources = SourcesConfig(
        roots=[
            SourceRootConfig(key="one", path=str(tmp_path / "one")),
            SourceRootConfig(key="two", path=str(tmp_path / "two")),
        ],
    )
    with caplog.at_level("INFO", logger="filesystem.fetcher"):
        scan_all_roots(sources, {"pdf"})
    lines = _unsupported_lines(caplog)
    assert len(lines) == 1, lines
    assert "Skipped 2 file(s)" in lines[0]
    assert "txt (2)" in lines[0]


def test_no_summary_when_every_file_is_supported(tree, caplog):
    sources = _sources(tree)
    with caplog.at_level("INFO", logger="filesystem.fetcher"):
        scan_all_roots(sources, {"pdf", "docx", "xlsx", "txt"}, min_file_size_bytes=100)
    assert _unsupported_lines(caplog) == []


def test_excluded_files_are_not_counted_as_unsupported(tmp_path, caplog):
    (tmp_path / "~$lock.txt").write_bytes(b"l" * 200)
    (tmp_path / "scratch.tmp").write_bytes(b"s" * 200)
    sources = _sources(tmp_path)
    with caplog.at_level("INFO", logger="filesystem.fetcher"):
        scan_all_roots(sources, {"pdf"}, min_file_size_bytes=100)
    assert _unsupported_lines(caplog) == []


def test_scan_root_on_its_own_logs_its_summary(tree, caplog):
    sources = _sources(tree)
    with caplog.at_level("INFO", logger="filesystem.fetcher"):
        scan_root(sources.roots[0], sources, {"pdf", "docx", "xlsx"}, min_file_size_bytes=100)
    lines = _unsupported_lines(caplog)
    assert len(lines) == 1
    assert "txt (1)" in lines[0]


# --- Credential file names (issue #1) ---------------------------------------------

_EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "config.example.yaml"


def _example_exclude_patterns() -> list[str]:
    data = yaml.safe_load(_EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    return list(data["sources"]["exclude_patterns"])


def test_example_excludes_skip_credential_files_in_any_case(tmp_path):
    """Credential file names in several languages are excluded on every OS, in any case.

    Each name sits in its own folder so 'wachtwoorden.xlsx' and
    'Wachtwoorden.xlsx' can coexist on a case-insensitive filesystem."""
    names = [
        "wachtwoorden.xlsx",
        "Wachtwoorden.xlsx",
        "inloggegevens beheer.docx",
        "toegangscodes.txt",
        "Passwords.xlsx",
        "Passwort Liste.xlsx",
        "mot_de_passe.docx",
        "Mot de passe admin.docx",
        "contraseñas.txt",
        "Contrasenas.txt",
    ]
    for i, name in enumerate(names):
        folder = tmp_path / f"d{i}"
        folder.mkdir()
        (folder / name).write_bytes(b"x" * 200)
    (tmp_path / "handboek.docx").write_bytes(b"h" * 200)
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="test", path=str(tmp_path), enabled=True)],
        exclude_patterns=_example_exclude_patterns(),
    )
    files = scan_root(sources.roots[0], sources, {"xlsx", "docx", "txt"}, min_file_size_bytes=100)
    assert _parsable(files) == ["handboek.docx"]


def test_exclude_patterns_match_case_insensitively(tmp_path):
    (tmp_path / "API-KEY overzicht.txt").write_bytes(b"k" * 200)
    (tmp_path / "notes.txt").write_bytes(b"n" * 200)
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="test", path=str(tmp_path), enabled=True)],
        exclude_patterns=["*api-key*"],
    )
    files = scan_root(sources.roots[0], sources, {"txt"}, min_file_size_bytes=100)
    assert _parsable(files) == ["notes.txt"]


def test_case_insensitive_excludes_never_exclude_less(tmp_path):
    """casefold() rewrites '[ß]' to '[ss]', a one-character class that no longer
    matches 'ß'; the platform fnmatch match runs first so nothing that was
    excluded before slips through."""
    (tmp_path / "Straße.txt").write_bytes(b"s" * 200)
    (tmp_path / "notes.txt").write_bytes(b"n" * 200)
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="test", path=str(tmp_path), enabled=True)],
        exclude_patterns=["Stra[ß]e*"],
    )
    files = scan_root(sources.roots[0], sources, {"txt"}, min_file_size_bytes=100)
    assert _parsable(files) == ["notes.txt"]


def test_example_excludes_prune_credential_folders(tmp_path):
    (tmp_path / "Wachtwoordbeleid").mkdir()
    (tmp_path / "Wachtwoordbeleid" / "beleid.docx").write_bytes(b"b" * 200)
    (tmp_path / "handboek.docx").write_bytes(b"h" * 200)
    sources = SourcesConfig(
        roots=[SourceRootConfig(key="test", path=str(tmp_path), enabled=True)],
        exclude_patterns=_example_exclude_patterns(),
    )
    files = scan_root(sources.roots[0], sources, {"docx"}, min_file_size_bytes=100)
    assert _parsable(files) == ["handboek.docx"]
