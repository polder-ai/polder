"""The administrator's LibreOffice switch reaches the parsers (issue #239).

Offline: ``soffice`` is a file the test makes (never run: ``subprocess.run`` is replaced), and
the configuration is a temporary directory.

    uv run pytest agents/filesystem/tests/test_libreoffice_choice.py -q
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    ParserExtensionConfig,
    ParsersConfig,
    load_config,
)
from polder_agent_filesystem.processor import parser_registry
from polder_agent_filesystem.processor.parser_registry import extract_document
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

    monkeypatch.setattr(parser_registry.subprocess, "run", run)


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
        parser_registry.subprocess, "run", lambda cmd, **_k: seen.append(cmd) or _Proc()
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
