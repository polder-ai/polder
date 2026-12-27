"""Which Tesseract is used (ADR 0029): the configured one, the bundled one, or the one on PATH."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from polder_sdk import tesseract
from polder_sdk.bundle import Bundle
from polder_sdk.tesseract import Tesseract, find_tesseract


@pytest.fixture
def bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bundle:
    root = tmp_path / "Polder bundle"
    found = Bundle(
        root=root,
        version=1,
        release="",
        os="linux",
        arch="x86_64",
        python_dir=root / "runtime" / "python",
        node_dir=None,
        llama_cpp_dir=None,
        tesseract_dir=root / "runtime" / "tesseract",
    )
    assert found.tesseract is not None
    found.tesseract.parent.mkdir(parents=True)
    found.tesseract.write_bytes(b"")
    monkeypatch.setattr(tesseract, "current_bundle", lambda: found)
    return found


def test_the_bundled_program_comes_with_its_language_data(bundle: Bundle):
    assert find_tesseract() == Tesseract(str(bundle.tesseract), bundle.tessdata_dir)
    assert find_tesseract("  ") == find_tesseract()


def test_a_configured_program_wins_and_finds_its_own_language_data(bundle: Bundle):
    assert find_tesseract(" /opt/own/tesseract ") == Tesseract("/opt/own/tesseract", None)


def test_without_a_bundled_program_it_comes_from_the_path(bundle: Bundle, monkeypatch):
    assert bundle.tesseract is not None
    bundle.tesseract.unlink()
    assert find_tesseract() == Tesseract("tesseract", None)
    monkeypatch.setattr(tesseract, "current_bundle", lambda: None)
    assert find_tesseract() == Tesseract("tesseract", None)


def test_the_environment_is_set_for_the_block_only(monkeypatch):
    monkeypatch.setenv("TESSDATA_PREFIX", "/usr/share/own")
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    inner = SimpleNamespace(tesseract_cmd="tesseract", environ=os.environ)
    module = SimpleNamespace(pytesseract=inner)

    def fail_inside() -> None:
        with Tesseract("/b/tesseract", Path("tessdata")).selected(module, OMP_THREAD_LIMIT="1"):
            assert inner.tesseract_cmd == "/b/tesseract"
            assert inner.environ["TESSDATA_PREFIX"] == "tessdata"
            assert inner.environ["OMP_THREAD_LIMIT"] == "1"
            assert os.environ["TESSDATA_PREFIX"] == "/usr/share/own"
            raise RuntimeError("no text")

    with pytest.raises(RuntimeError):
        fail_inside()
    assert inner.environ is os.environ
    assert not hasattr(inner, "NamedTemporaryFile")
    assert "OMP_THREAD_LIMIT" not in os.environ
    with Tesseract("tesseract").selected(module):
        assert inner.environ["TESSDATA_PREFIX"] == "/usr/share/own"


#: Stands in for Tesseract: writes what it was started with as the recognized text.
_FAKE_PROGRAM = """#!{python}
import json, os, stat, sys
from pathlib import Path
if sys.argv[1] in ("--version", "--list-langs"):
    print("tesseract 5.5.6", *os.environ)
    sys.exit()
folder = Path(sys.argv[2]).parent
seen = {{
    "env": sorted(os.environ),
    "folder": str(folder),
    "mode": stat.S_IMODE(folder.stat().st_mode),
    "input": Path(sys.argv[1]).parent == folder,
}}
Path(sys.argv[2] + ".txt").write_text(json.dumps(seen), encoding="utf-8")
"""


@pytest.fixture
def fake_program(tmp_path: Path) -> Path:
    if os.name == "nt":
        pytest.skip("the stand-in is a script with a #! line")
    program = tmp_path / "bin" / "tesseract"
    program.parent.mkdir()
    program.write_text(_FAKE_PROGRAM.format(python=sys.executable), encoding="utf-8")
    program.chmod(0o755)
    return program


def test_the_program_gets_no_tokens_and_a_private_folder(fake_program: Path, monkeypatch):
    """With the real pytesseract: a version that names things differently must fail here."""
    pytesseract = pytest.importorskip("pytesseract")
    image = pytest.importorskip("PIL.Image").new("L", (4, 4))
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
    monkeypatch.setenv("POLDER_CONFLUENCE_API_TOKEN", "synthetic")
    monkeypatch.setenv("OMP_NUM_THREADS", "2")
    found = Tesseract(str(fake_program), Path("tessdata"))

    with found.selected(pytesseract, OMP_THREAD_LIMIT="1"):
        seen = json.loads(pytesseract.image_to_string(image))

    assert "POLDER_CONFLUENCE_API_TOKEN" not in seen["env"]
    assert {"PATH", "TESSDATA_PREFIX", "OMP_THREAD_LIMIT", "OMP_NUM_THREADS"} <= set(seen["env"])
    assert seen["input"] is True
    assert seen["mode"] == 0o700
    assert not Path(seen["folder"]).exists()
    assert "POLDER_CONFLUENCE_API_TOKEN" not in found._ask("--version", 9)


def test_windows_keeps_what_a_process_needs_there(monkeypatch):
    windows = {
        "SYSTEMROOT": "C:/Windows",
        "PATH": "C:/bin",
        "TEMP": "C:/t",
        "GITHUB_TOKEN": "synthetic",
    }
    monkeypatch.setattr(tesseract.os, "environ", windows)
    assert set(Tesseract("tesseract")._environment()) == {"SYSTEMROOT", "PATH", "TEMP"}


def test_a_bare_name_is_found_on_the_path_and_never_in_the_working_directory(
    fake_program: Path, tmp_path: Path, monkeypatch
):
    module = SimpleNamespace(pytesseract=SimpleNamespace(tesseract_cmd="tesseract"))
    monkeypatch.chdir(fake_program.parent)
    for relative in (".", "", f"..{os.sep}bin"):
        monkeypatch.setenv("PATH", relative)
        with Tesseract("tesseract").selected(module):
            command = Path(module.pytesseract.tesseract_cmd)
            assert command.is_absolute()
            assert not command.exists()
        with pytest.raises(FileNotFoundError):
            Tesseract("tesseract").version(9)

    monkeypatch.setenv(
        "PATH", os.pathsep.join([".", str(tmp_path / "none"), str(fake_program.parent)])
    )
    with Tesseract("tesseract").selected(module):
        assert module.pytesseract.tesseract_cmd == str(fake_program)


def _answers(monkeypatch, *outputs: str) -> list[dict]:
    """Let ``subprocess.run`` answer with ``outputs`` in turn; returns the calls."""
    calls: list[dict] = []
    left = list(outputs)

    def run(command, **options):
        calls.append({"command": command, **options})
        return subprocess.CompletedProcess(command, 0, left.pop(0))

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_the_program_is_asked_with_a_time_limit_and_its_own_data(monkeypatch):
    listed = 'List of available languages in "/b c/tessdata/" (2):\neng\nnld\n'
    calls = _answers(monkeypatch, "tesseract v5.5.6\n leptonica-1.87.0\n", listed)
    found = Tesseract("/b c/tesseract", Path("tessdata"))

    assert found.version(9) == "5.5.6"
    assert found.languages(9) == {"eng", "nld"}

    assert [call["command"][1] for call in calls] == ["--version", "--list-langs"]
    for call in calls:
        assert call["command"][0] == "/b c/tesseract"
        assert (call["timeout"], call["env"]["TESSDATA_PREFIX"]) == (9, "tessdata")


def test_zero_is_no_time_limit(monkeypatch):
    calls = _answers(monkeypatch, "", "")
    assert Tesseract("/b/tesseract").version(0) == "unknown"
    assert Tesseract("/b/tesseract").languages() == frozenset()
    assert [call["timeout"] for call in calls] == [None, None]


def test_a_program_that_is_not_there_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        Tesseract(str(tmp_path / "none")).version(9)
