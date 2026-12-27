"""Which Tesseract is used (ADR 0029): the configured one, the bundled one, or the one on PATH."""

from __future__ import annotations

import os
import subprocess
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
    module = SimpleNamespace(pytesseract=SimpleNamespace(tesseract_cmd="tesseract"))

    def fail_inside() -> None:
        with Tesseract("/b/tesseract", Path("tessdata")).selected(module, OMP_THREAD_LIMIT="1"):
            assert module.pytesseract.tesseract_cmd == "/b/tesseract"
            assert os.environ["TESSDATA_PREFIX"] == "tessdata"
            assert os.environ["OMP_THREAD_LIMIT"] == "1"
            raise RuntimeError("no text")

    with pytest.raises(RuntimeError):
        fail_inside()
    assert os.environ["TESSDATA_PREFIX"] == "/usr/share/own"
    assert "OMP_THREAD_LIMIT" not in os.environ
    with Tesseract("tesseract").selected(module):
        assert os.environ["TESSDATA_PREFIX"] == "/usr/share/own"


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
    assert Tesseract("tesseract").version(0) == "unknown"
    assert Tesseract("tesseract").languages() == frozenset()
    assert [call["timeout"] for call in calls] == [None, None]


def test_a_program_that_is_not_there_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        Tesseract(str(tmp_path / "none")).version(9)
