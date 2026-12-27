"""Which Tesseract is used (ADR 0029): the configured one, the bundled one, or the one on PATH."""

from __future__ import annotations

import os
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
