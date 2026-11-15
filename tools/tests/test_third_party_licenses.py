"""Tests for tools/third_party_licenses.py: parsing, grouping, and formatting.

Offline: fixtures stand in for ``uv export``, ``importlib.metadata``, and ``pnpm licenses``.

    uv run pytest tools/tests/test_third_party_licenses.py -q
"""

from __future__ import annotations

import importlib.util
import sys
from email.message import Message
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    if "polder_third_party_licenses" in sys.modules:
        return sys.modules["polder_third_party_licenses"]
    spec = importlib.util.spec_from_file_location(
        "polder_third_party_licenses", TOOLS_DIR / "third_party_licenses.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tpl = _load()


def _metadata(**fields: str | list[str]) -> Message:
    message = Message()
    for key, value in fields.items():
        header = key.replace("_", "-")
        for item in value if isinstance(value, list) else [value]:
            message[header] = item
    return message


UV_EXPORT = """\
annotated-types==0.8.0
    # via pydantic
anyio==4.16.0 ; python_full_version >= '3.12'
    # via
    #   httpx
    #   starlette
Some_Package[extra]==1.2.3
nvidia-cublas==13.4.1.3 ; sys_platform == 'linux'
    #   nvidia-cudnn-cu13
"""


def test_parse_requirements_ignores_comments_markers_and_normalizes_names():
    assert tpl.parse_requirements(UV_EXPORT) == {
        "annotated-types": "0.8.0",
        "anyio": "4.16.0",
        "some-package": "1.2.3",
        "nvidia-cublas": "13.4.1.3",
    }


def test_parse_requirements_keeps_unpinned_sources_with_an_empty_version():
    assert tpl.parse_requirements("local-thing @ file:///x\n") == {"local-thing": ""}


def test_normalize_name():
    assert tpl.normalize_name("Zope.Interface_X") == "zope-interface-x"


def test_license_prefers_the_spdx_expression():
    meta = _metadata(License_Expression="Apache-2.0 OR BSD-3-Clause", License="Other")
    assert tpl.license_from_metadata(meta) == "Apache-2.0 OR BSD-3-Clause"


def test_license_uses_a_short_license_field():
    assert tpl.license_from_metadata(_metadata(License="MIT License")) == "MIT License"


def test_license_field_with_the_full_text_falls_back_to_classifiers():
    text = "Permission is hereby granted, free of charge,\nto any person obtaining a copy"
    meta = _metadata(
        License=text,
        Classifier=[
            "Programming Language :: Python :: 3",
            "License :: OSI Approved",
            "License :: OSI Approved :: BSD License",
            "License :: OSI Approved :: BSD License",
            "License :: OSI Approved :: MIT License",
        ],
    )
    assert tpl.license_from_metadata(meta) == "BSD License / MIT License"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"License": "UNKNOWN"},
        {"License": "x" * 200},
        {"Classifier": ["License :: OSI Approved", "Topic :: Utilities"]},
    ],
)
def test_license_without_usable_metadata_is_marked_unknown(fields):
    assert tpl.license_from_metadata(_metadata(**fields)) == tpl.UNKNOWN


def test_homepage_order_and_fallbacks():
    assert tpl.homepage_from_metadata(_metadata(Home_page="https://example.com/a")) == (
        "https://example.com/a"
    )
    urls = _metadata(
        Project_URL=["Changelog, https://example.com/changes", "Source, https://example.com/src"]
    )
    assert tpl.homepage_from_metadata(urls) == "https://example.com/src"
    other = _metadata(Project_URL=["Chat, https://example.com/chat"])
    assert tpl.homepage_from_metadata(other) == "https://example.com/chat"
    assert tpl.homepage_from_metadata(_metadata()) == ""


def test_resolve_packages_marks_missing_ones_unknown_and_sorts():
    installed = {"b-pkg": tpl.PythonPackage("B-Pkg", "2.0", "MIT", "https://example.com/b")}
    result = tpl.resolve_packages({"b-pkg": "2.0", "a-pkg": "1.0"}, installed)
    assert [p.name for p in result] == ["a-pkg", "B-Pkg"]
    assert result[0] == tpl.PythonPackage("a-pkg", "1.0", tpl.UNKNOWN, "")


def test_python_groups_split_default_extras_and_dev():
    default = {"httpx": "1", "numpy": "2"}
    extras = {
        "model": {"httpx": "1", "numpy": "2", "torch": "3"},
        "local-models": {"httpx": "1", "numpy": "2", "torch": "3", "accelerate": "4"},
        "ocr": {"httpx": "1", "numpy": "2", "pytesseract": "5"},
        "media": {"httpx": "1", "numpy": "2"},
    }
    dev = {"httpx": "1", "pytest": "9", "pytesseract": "5", "ruff": "8"}
    got_default, by_set, dev_only = tpl.python_groups(default, extras, dev)
    assert got_default == default
    assert by_set == {
        ("local-models", "model"): {"torch": "3"},
        ("local-models",): {"accelerate": "4"},
        ("ocr",): {"pytesseract": "5"},
    }
    # pytesseract belongs to an extra, so the dev section does not repeat it.
    assert dev_only == {"pytest": "9", "ruff": "8"}


def test_parse_pnpm_licenses_flattens_sorts_and_drops_first_party():
    data = {
        "MIT": [
            {"name": "zeta", "versions": ["1.0.0", "2.0.0"], "license": "MIT", "homepage": "h1"},
            {"name": "@polder-ai/shared-types", "versions": ["0.1.0"], "license": "Apache-2.0"},
        ],
        "Unknown": [{"name": "alpha", "versions": ["0.0.1"], "license": "Unknown"}],
        "ISC": [{"name": "Beta", "versions": ["3.0.0"]}],
    }
    got = tpl.parse_pnpm_licenses(data)
    assert [p.name for p in got] == ["alpha", "Beta", "zeta"]
    assert got[0].license == tpl.UNKNOWN
    assert got[1].license == "ISC"  # falls back to the group key
    assert got[2].versions == "1.0.0, 2.0.0"
    assert got[2].homepage == "h1"


def _render(**overrides):
    kwargs = {
        "default": [
            tpl.PythonPackage("pycountry", "24.6.1", "LGPL-2.1-only", "https://example.com/pc"),
            tpl.PythonPackage("weird|name", "1", "MIT", ""),
        ],
        "extras": {
            ("model",): [
                tpl.PythonPackage("torch", "3.0", "BSD-3-Clause", "https://example.com/t")
            ],
            ("pdf-fallback-agpl",): [tpl.PythonPackage("pymupdf", "1.28", "AGPL-3.0-only", "")],
        },
        "empty_extras": ["media"],
        "dev": [tpl.PythonPackage("pytest", "9", "MIT", "")],
        "node": {"apps/api": [tpl.NodePackage("zod", "4.6.7", tpl.UNKNOWN, "")]},
    }
    kwargs.update(overrides)
    return tpl.render(**kwargs)


def test_render_has_header_sections_and_tables():
    text = _render()
    assert text.startswith("# Third-party licenses\n")
    assert "Generated by tools/third_party_licenses.py" in text
    assert "uv run python tools/third_party_licenses.py" in text
    for heading in (
        "## Python: default install",
        "## Python: optional extras",
        "### Extra `model`",
        "### Extra `pdf-fallback-agpl`",
        "## Python: development tools",
        "## Node: runtime dependencies",
        "### apps/api",
    ):
        assert heading in text
    assert "| Package | Version | License | Homepage |" in text
    assert "| pycountry | 24.6.1 | LGPL-2.1-only | https://example.com/pc |" in text
    assert "Adds nothing beyond the default install: `media`." in text
    assert text.endswith("\n")
    assert not text.endswith("\n\n")


def test_render_escapes_pipes_and_fills_empty_cells():
    text = _render()
    assert "| weird\\|name | 1 | MIT | - |" in text


def test_render_notes_flag_lgpl_strong_copyleft_and_unknown():
    notes = _render().split("## Python: default install")[0]
    assert "**LGPL packages:** `pycountry`" in notes
    assert "unmodified" in notes
    assert "dynamically" in notes
    assert "`pymupdf` (AGPL-3.0-only)" in notes
    assert "`zod`" in notes.split("License UNKNOWN")[1]


def test_render_notes_flag_an_agpl_extra_even_when_its_license_is_unknown():
    extras = {("pdf-fallback-agpl",): [tpl.PythonPackage("pymupdf", "1.28", tpl.UNKNOWN, "")]}
    notes = _render(extras=extras).split("## Python: default install")[0]
    assert "`pymupdf` (AGPL extra)" in notes


def test_render_notes_without_findings():
    text = _render(
        default=[tpl.PythonPackage("a", "1", "MIT", "")], extras={}, dev=[], node={}
    ).split("## Python: default install")[0]
    assert "**LGPL packages:** none found." in text
    assert "**License UNKNOWN:** none." in text
    assert "Strong copyleft" not in text


def test_render_is_deterministic():
    assert _render() == _render()


_PROJECT = '[project]\nname = "{name}"\n[project.optional-dependencies]\n{extra}\n'


def test_discover_extras_reads_workspace_pyprojects(tmp_path):
    for rel, body in {
        "packages/sdk": _PROJECT.format(name="polder_sdk", extra='media = ["pillow"]'),
        "agents/a": _PROJECT.format(name="polder-agent-a", extra='ocr = ["x"]'),
        "services/s": '[project]\nname = "polder-s"\n',
    }.items():
        (tmp_path / rel).mkdir(parents=True)
        (tmp_path / rel / "pyproject.toml").write_text(body, encoding="utf-8")
    extras, members = tpl.discover_extras(tmp_path)
    assert extras == ["media", "ocr"]
    assert members == {"polder-sdk", "polder-agent-a", "polder-s"}


def test_generate_combines_lock_environment_and_node(tmp_path, monkeypatch):
    (tmp_path / "agents" / "a").mkdir(parents=True)
    (tmp_path / "agents" / "a" / "pyproject.toml").write_text(
        _PROJECT.format(name="polder-agent-a", extra='ocr = ["pytesseract"]'),
        encoding="utf-8",
    )
    exports = {
        ("--no-dev",): "httpx==1.0\n",
        ("--no-dev", "--extra", "ocr"): "httpx==1.0\npytesseract==0.3\n",
        ("--only-dev",): "httpx==1.0\npytest==9\n",
    }
    monkeypatch.setattr(
        tpl, "uv_export", lambda _root, *flags: tpl.parse_requirements(exports[flags])
    )
    monkeypatch.setattr(
        tpl,
        "installed_packages",
        lambda _paths=None: {"httpx": tpl.PythonPackage("httpx", "1.0", "BSD-3-Clause", "")},
    )
    monkeypatch.setattr(tpl, "node_licenses", lambda _root: {"apps/web": []})
    text = tpl.generate(tmp_path)
    assert "| httpx | 1.0 | BSD-3-Clause | - |" in text
    assert "| pytesseract | 0.3 | **UNKNOWN** | - |" in text  # not installed here
    assert "| pytest | 9 | **UNKNOWN** | - |" in text
    assert "### apps/web" in text


def _which(found: dict[str, str]):
    return lambda name: found.get(name)


def test_pnpm_command_uses_the_path_which_found(tmp_path, monkeypatch):
    """A Windows .cmd shim only starts by its full path; a bare ``pnpm`` is FileNotFoundError."""
    shim = str(tmp_path / "pnpm.CMD")
    monkeypatch.setattr(tpl.shutil, "which", _which({"pnpm": shim}))
    assert tpl.pnpm_command() == [shim]

    (tmp_path / "apps" / "web").mkdir(parents=True)
    (tmp_path / "apps" / "web" / "package.json").write_text("{}", encoding="utf-8")
    commands: list[list[str]] = []
    monkeypatch.setattr(tpl, "_run", lambda command, _cwd: commands.append(command) or "{}")
    assert tpl.node_licenses(tmp_path) == {"apps/web": []}
    assert commands[0][0] == shim


def test_pnpm_command_falls_back_to_the_corepack_path(tmp_path, monkeypatch):
    shim = str(tmp_path / "corepack.CMD")
    monkeypatch.setattr(tpl.shutil, "which", _which({"corepack": shim}))
    assert tpl.pnpm_command() == [shim, "pnpm"]


def test_pnpm_command_without_pnpm_or_corepack_exits(monkeypatch):
    monkeypatch.setattr(tpl.shutil, "which", _which({}))
    with pytest.raises(SystemExit, match="neither pnpm nor corepack"):
        tpl.pnpm_command()


def test_main_writes_and_check_detects_drift(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tpl, "generate", lambda *_a, **_k: "# Third-party licenses\n")
    out = tmp_path / "out.md"
    assert tpl.main(["--root", str(tmp_path), "--output", str(out), "--no-node"]) == 0
    assert out.read_text(encoding="utf-8") == "# Third-party licenses\n"
    assert tpl.main(["--root", str(tmp_path), "--output", str(out), "--check"]) == 0
    out.write_text("old\n", encoding="utf-8")
    assert tpl.main(["--root", str(tmp_path), "--output", str(out), "--check"]) == 1
    assert "out of date" in capsys.readouterr().err
