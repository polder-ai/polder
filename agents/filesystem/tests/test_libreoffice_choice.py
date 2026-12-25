"""The administrator's LibreOffice switch reaches the parsers (issue #239).

Offline: ``soffice`` is a file the test makes (never run: ``libreoffice.run_tree`` is replaced), and
the configuration is a temporary directory.

    uv run pytest agents/filesystem/tests/test_libreoffice_choice.py -q
"""

from __future__ import annotations

import importlib.util
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    ParserExtensionConfig,
    ParsersConfig,
    load_config,
)
from polder_agent_filesystem.processor import parser_registry
from polder_agent_filesystem.processor.parser_registry import (
    OversizedError,
    ParseError,
    UnsupportedFormatError,
    extract_document,
)
from polder_agent_filesystem.projects.ingest import project_parsers
from polder_sdk import libreoffice


def _load_builders():
    path = Path(__file__).with_name("legacy_office_builders.py")
    spec = importlib.util.spec_from_file_location("legacy_office_builders", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


b = _load_builders()
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")

_DOMAINS = (
    'domains:\n  fallback_domain: "GENERAL"\n  known:\n    - key: "GENERAL"\n      name: "G"\n'
)


def _soffice(folder: Path, name: str = "soffice") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    fake = folder / name
    fake.write_bytes(b"")
    fake.chmod(0o755)
    return fake


def _config(tmp_path: Path, methods: str = "native") -> Path:
    path = tmp_path / "cfg" / "config.yaml"
    path.parent.mkdir()
    path.write_text(
        _DOMAINS
        + "parsers:\n  extensions:\n"
        + f'    doc: {{enabled: true, method: "{methods}"}}\n'
        + f'    xls: {{enabled: true, method: "{methods}"}}\n'
        + '    pdf: {enabled: true}\n  libreoffice_path: ""\n',
        encoding="utf-8",
    )
    return path


def _methods(settings) -> dict[str, str]:
    return {ext: settings.parsers.extensions[ext].method for ext in ("doc", "xls", "pdf")}


def test_the_switch_on_sets_the_path_and_the_method_of_doc_and_xls(tmp_path):
    config = _config(tmp_path)
    soffice = _soffice(tmp_path / "lo")
    libreoffice.write_choice(
        libreoffice.choice_file(config),
        libreoffice.Choice(enabled=True, path=str(soffice), version="24.8.2.1"),
    )
    settings = load_config(config)
    assert settings.parsers.libreoffice_path == str(soffice)
    assert _methods(settings) == {"doc": "libreoffice", "xls": "libreoffice", "pdf": "native"}


def test_the_switch_off_wins_over_a_hand_edited_method(tmp_path):
    config = _config(tmp_path, methods="libreoffice")
    assert _methods(load_config(config))["doc"] == "libreoffice"  # without a switch
    libreoffice.disable(libreoffice.choice_file(config))
    assert _methods(load_config(config))["doc"] == "native"


def test_without_a_choice_file_config_yaml_decides(tmp_path):
    settings = load_config(_config(tmp_path, methods="libreoffice"))
    assert _methods(settings)["xls"] == "libreoffice"


def test_a_damaged_choice_file_is_ignored_with_a_warning(tmp_path, caplog):
    config = _config(tmp_path)
    libreoffice.choice_file(config).write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="filesystem.config"):
        settings = load_config(config)
    assert _methods(settings)["doc"] == "native"
    assert any("LibreOffice" in r.getMessage() for r in caplog.records)


def _parsers(path: str) -> ParsersConfig:
    return ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=path,
    )


def _must_not_run(monkeypatch):
    def run(*_a, **_k):
        raise AssertionError("soffice must not run")

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", run)


@pytest.mark.parametrize("name", ["not-soffice", "libreoffice", "soffice.sh"])
def test_a_program_with_another_name_is_never_run(tmp_path, monkeypatch, name):
    _must_not_run(monkeypatch)
    monkeypatch.setattr(parser_registry, "_LO_MISSING_LOGGED", False)
    program = _soffice(tmp_path / "lo", name)
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    assert extract_document(str(doc), "doc", _parsers(str(program))).text == "Built-in text"


@posix_only
def test_a_program_that_others_can_write_is_never_run(tmp_path, monkeypatch):
    _must_not_run(monkeypatch)
    monkeypatch.setattr(parser_registry, "_LO_MISSING_LOGGED", False)
    program = _soffice(tmp_path / "lo")
    program.chmod(0o777)
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    assert extract_document(str(doc), "doc", _parsers(str(program))).text == "Built-in text"


def test_a_relative_path_is_never_run(tmp_path, monkeypatch):
    _must_not_run(monkeypatch)
    monkeypatch.setattr(parser_registry, "_LO_MISSING_LOGGED", False)
    _soffice(tmp_path / "lo")
    monkeypatch.chdir(tmp_path)
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    parsers = _parsers(os.path.join("lo", "soffice"))
    assert extract_document(str(doc), "doc", parsers).text == "Built-in text"


def test_a_conversion_runs_the_checked_real_path(tmp_path, monkeypatch):
    real = _soffice(tmp_path / "real")
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    link = link_dir / "soffice"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("no symlinks here")
    seen: list[list[str]] = []

    class _Proc:
        returncode = 1
        stdout = b""
        stderr = b"refused"

    monkeypatch.setattr(
        parser_registry.libreoffice, "run_tree", lambda cmd, **_k: seen.append(cmd) or _Proc()
    )
    doc = b.build_doc(tmp_path / "a.doc", "Text")
    extract_document(str(doc), "doc", _parsers(str(link)))
    assert seen[0][0] == os.path.realpath(real)


def test_uploads_never_use_libreoffice_even_when_it_is_switched_on(tmp_path):
    config = _config(tmp_path)
    soffice = _soffice(tmp_path / "lo")
    libreoffice.write_choice(
        libreoffice.choice_file(config),
        libreoffice.Choice(enabled=True, path=str(soffice), version="24.8.2.1"),
    )
    settings = load_config(config)
    assert settings.parsers.extensions["doc"].method == "libreoffice"
    project = project_parsers(settings)
    assert project.extensions["doc"].method == "native"
    assert project.extensions["xls"].method == "native"


class _Failed:
    returncode = 1
    stdout = b""
    stderr = b"refused"


def test_a_conversion_hardens_its_profile_environment_and_command_line(tmp_path, monkeypatch):
    program = _soffice(tmp_path / "lo")
    seen: dict = {}

    def run(cmd, **kw):
        profile_uri = next(a for a in cmd if a.startswith("-env:UserInstallation="))
        profile = Path(profile_uri.split("file:///", 1)[1])
        seen["xcu"] = (profile / "user" / "registrymodifications.xcu").read_text(encoding="utf-8")
        seen["cmd"] = cmd
        seen.update(kw)
        return _Failed()

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", run)
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy"):
        monkeypatch.setenv(name, "http://proxy.example.test:3128")
    monkeypatch.setenv("POLDER_ADMIN_TOKEN", "not-a-real-token")  # hygiene: allow
    doc = b.build_doc(tmp_path / "a.doc", "Text")
    extract_document(str(doc), "doc", _parsers(str(program)))

    for flag in ("--headless", "--norestore", "--nolockcheck", "--nodefault", "--nologo"):
        assert flag in seen["cmd"]
    assert "MacroSecurityLevel" in seen["xcu"]
    leaked = {n for n in seen["env"] if "PROXY" in n.upper() or "TOKEN" in n.upper()}
    assert not leaked
    assert seen["timeout_s"] == parser_registry.libreoffice.CONVERT_TIMEOUT_S


def test_a_profile_that_cannot_be_hardened_is_not_used(tmp_path, monkeypatch):
    program = _soffice(tmp_path / "lo")

    def refuse(_profile):
        raise OSError("read-only")

    monkeypatch.setattr(parser_registry.libreoffice, "write_profile_settings", refuse)
    monkeypatch.setattr(parser_registry, "_LO_PROFILE_DIR", None)
    _must_not_run(monkeypatch)
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    assert extract_document(str(doc), "doc", _parsers(str(program))).text == "Built-in text"


def test_a_conversion_that_times_out_falls_back_to_the_built_in_reader(tmp_path, monkeypatch):
    program = _soffice(tmp_path / "lo")

    def run(cmd, **_kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(parser_registry.libreoffice, "run_tree", run)
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    assert extract_document(str(doc), "doc", _parsers(str(program))).text == "Built-in text"


# ---------------------------------------------------------------------------
# No network (ADR 0022): the input gate, the block and the import filter
# ---------------------------------------------------------------------------

#: A recognizable block: what the agent must put in front of soffice.
WRAPPED = libreoffice.Confinement(True, "sandbox-exec", None, ("/usr/bin/sandbox-exec", "-p", "P"))


def _docx_bytes(tmp_path: Path) -> bytes:
    import docx

    document = docx.Document()
    document.add_paragraph("Really a docx")
    target = tmp_path / "made.docx"
    document.save(str(target))
    return target.read_bytes()


def _xlsx_bytes(tmp_path: Path) -> bytes:
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["really", "xlsx"])
    target = tmp_path / "made.xlsx"
    book.save(str(target))
    return target.read_bytes()


def _foreign(tmp_path: Path) -> dict[str, tuple[str, bytes]]:
    """Files under a legacy name that LibreOffice would open as something else."""
    return {
        "html.doc": ("doc", b'<html><head><link rel="stylesheet" href="http://192.0.2.1/a.css">'),
        "rtf.doc": ("doc", b"{\\rtf1\\ansi {\\field{\\*\\fldinst INCLUDEPICTURE x}}}"),
        "flat-odt.doc": ("doc", b'<?xml version="1.0"?><office:document xmlns:office="x"/>'),
        "docx.doc": ("doc", _docx_bytes(tmp_path)),
        "sheet.doc": ("doc", b.cfb_bytes({"Workbook": b"\x09\x08" + b"\x00" * 30})),
        "html.xls": ("xls", b"<table><tr><td>=WEBSERVICE(1)</td></tr></table>"),
        "xlsx.xls": ("xls", _xlsx_bytes(tmp_path)),
        "word.xls": ("xls", (b.build_doc(tmp_path / "w.doc", "x")).read_bytes()),
    }


def test_a_file_that_is_not_a_legacy_compound_file_never_reaches_libreoffice(tmp_path, monkeypatch):
    _must_not_run(monkeypatch)
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: WRAPPED)
    program = _soffice(tmp_path / "lo")
    for name, (kind, data) in _foreign(tmp_path).items():
        path = tmp_path / name
        path.write_bytes(data)
        parsers = ParsersConfig(
            extensions={kind: ParserExtensionConfig(enabled=True, method="libreoffice")},
            libreoffice_path=str(program),
        )
        with pytest.raises(ParseError, match="not handed to LibreOffice"):
            parser_registry.parse_legacy_office(path, parsers.extensions[kind], parsers)


def test_html_and_rtf_named_doc_get_the_built_in_answer_with_libreoffice_on(tmp_path, monkeypatch):
    _must_not_run(monkeypatch)
    program = _soffice(tmp_path / "lo")
    for name, reason in (("html.doc", "html"), ("rtf.doc", "rtf")):
        kind, data = _foreign(tmp_path)[name]
        path = tmp_path / name
        path.write_bytes(data)
        with pytest.raises(UnsupportedFormatError) as excinfo:
            extract_document(str(path), kind, _parsers(str(program)))
        assert excinfo.value.reason == reason


@pytest.mark.parametrize(("kind", "infilter"), [("doc", "MS Word 97"), ("xls", "MS Excel 97")])
def test_a_conversion_runs_behind_the_block_with_an_explicit_import_filter(
    tmp_path, monkeypatch, kind, infilter
):
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: WRAPPED)
    program = _soffice(tmp_path / "lo")
    seen: list[list[str]] = []
    monkeypatch.setattr(
        parser_registry.libreoffice, "run_tree", lambda cmd, **_k: seen.append(cmd) or _Failed()
    )
    if kind == "doc":
        original = b.build_doc(tmp_path / "Report Q3.doc", "Text")
    else:
        original = b.build_xls(tmp_path / "Report Q3.xls", {"S": [["cell"]]})
    parsers = ParsersConfig(
        extensions={kind: ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=str(program),
    )
    extract_document(str(original), kind, parsers)

    (cmd,) = seen
    assert tuple(cmd[:3]) == WRAPPED.prefix  # the block comes first
    assert cmd[3] == os.path.realpath(program)
    assert f"--infilter={infilter}" in cmd
    handed = Path(cmd[-1])
    assert handed.name == f"document.{kind}"  # a private copy, never the original path
    assert str(tmp_path) not in str(handed)
    assert Path(cmd[cmd.index("--outdir") + 1]) != handed.parent


@pytest.mark.parametrize(
    "status",
    [
        libreoffice.Confinement(False, "bwrap", "bubblewrap (bwrap) is not installed"),
        libreoffice.self_test("win32"),
    ],
    ids=["linux-without-bwrap", "windows"],
)
def test_without_a_network_block_the_built_in_reader_answers_and_nothing_starts(
    tmp_path, monkeypatch, caplog, status
):
    _must_not_run(monkeypatch)
    monkeypatch.setattr(parser_registry, "_LO_MISSING_LOGGED", False)
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)
    program = _soffice(tmp_path / "lo")
    doc = b.build_doc(tmp_path / "a.doc", "Built-in text")
    with caplog.at_level(logging.WARNING, logger="filesystem.parser"):
        for _ in range(3):
            assert extract_document(str(doc), "doc", _parsers(str(program))).text == (
                "Built-in text"
            )
    warnings = [r.getMessage() for r in caplog.records if "network access" in r.getMessage()]
    assert len(warnings) == 1  # once per process, not once per file
    assert str(tmp_path) not in warnings[0]
    with pytest.raises(ParseError, match="network access"):
        parser_registry.parse_legacy_office(
            doc, _parsers(str(program)).extensions["doc"], _parsers(str(program))
        )


@pytest.mark.parametrize("cap", ["extension", "sources"])
def test_the_copy_for_libreoffice_stops_at_the_size_cap(tmp_path, monkeypatch, cap):
    """The cap holds for the bytes copied, even when the file grew after it was checked."""
    _must_not_run(monkeypatch)
    program = _soffice(tmp_path / "lo")
    doc = b.build_doc(tmp_path / "a.doc", "Text")
    extension = ParserExtensionConfig(
        enabled=True, method="libreoffice", max_bytes_mb=1 if cap == "extension" else 0
    )
    parsers = ParsersConfig(extensions={"doc": extension}, libreoffice_path=str(program))
    # Passes the check on the original, then grows to 2 MB before the copy.
    monkeypatch.setattr(parser_registry, "_check_byte_cap", lambda *_a: None)
    with doc.open("ab") as grow:
        grow.write(b"\0" * (2 * 1024 * 1024))
    copies: list[Path] = []
    monkeypatch.setattr(
        parser_registry, "_check_legacy_input", lambda copy, kind: copies.append(copy)
    )
    with pytest.raises(OversizedError, match="while copying"):
        parser_registry.parse_legacy_office(
            doc, extension, parsers, max_file_size_mb=1 if cap == "sources" else None
        )
    assert copies == []  # never checked, never handed over


def test_legacy_route_says_libreoffice_only_when_it_would_really_be_used(tmp_path, monkeypatch):
    fake = _soffice(tmp_path / "bin")
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: WRAPPED)
    parsers = ParsersConfig(
        extensions={
            "doc": ParserExtensionConfig(enabled=True, method="libreoffice"),
            "xls": ParserExtensionConfig(enabled=True, method="native"),
        },
        libreoffice_path=str(fake),
    )

    assert parser_registry.legacy_route(parsers, "doc") == "libreoffice"
    assert parser_registry.legacy_route(parsers, "xls") == "builtin"
    assert parser_registry.legacy_route(parsers, "pdf") == "builtin"

    parsers.libreoffice_path = str(tmp_path / "missing" / "soffice")
    assert parser_registry.legacy_route(parsers, "doc") == "builtin"


def test_legacy_route_is_builtin_when_the_network_cannot_be_blocked(tmp_path, monkeypatch):
    fake = _soffice(tmp_path / "bin")
    status = libreoffice.Confinement(False, "bwrap", "bubblewrap (bwrap) is not installed")
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)
    parsers = ParsersConfig(
        extensions={"doc": ParserExtensionConfig(enabled=True, method="libreoffice")},
        libreoffice_path=str(fake),
    )

    assert parser_registry.legacy_route(parsers, "doc") == "builtin"
