"""Tests for tools/cleanup-models.py: which GGUF files count as orphans, in both layouts.

The script deletes what it reports (with --apply), so the active models must never be
reported, whether they live in the checkout, the data directory, or paths.modelsDir.
Offline; files live in tmp_path.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
_AWKWARD = Path("Zoë Müller") / "App Data" / "Polder"


def _load():
    spec = importlib.util.spec_from_file_location("cleanup_models", TOOLS_DIR / "cleanup-models.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cm = _load()

INVENTORY = {"models": [{"name": "active", "target_path": "models/active.gguf"}]}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in ("POLDER_DATA_DIR", "POLDER_CONFIG", "HF_HOME"):
        monkeypatch.setenv(name, "")  # so delenv records an undo for what main() sets
        monkeypatch.delenv(name)
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    monkeypatch.setattr(cm, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setattr(cm, "MODELS_DIR", tmp_path / "repo" / "models")


def _models(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / "active.gguf").write_bytes(b"")
    (directory / "old.gguf").write_bytes(b"")


def test_checkout_mode_reports_only_the_unreferenced_file(tmp_path):
    _models(tmp_path / "repo" / "models")
    assert cm.relocated_models_dir() is None
    assert cm.orphan_ggufs(INVENTORY) == [(tmp_path / "repo" / "models" / "old.gguf")]


def test_with_a_data_dir_the_active_model_there_is_kept(tmp_path, monkeypatch):
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    _models(data / "models")

    relocated = cm.relocated_models_dir()

    assert relocated == data / "models"
    assert cm.orphan_ggufs(INVENTORY, relocated) == [data / "models" / "old.gguf"]


def test_main_in_a_data_dir_scans_it_and_deletes_nothing_without_apply(
    tmp_path, monkeypatch, capsys
):
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    _models(data / "models")
    monkeypatch.setattr(cm, "_load_yaml", lambda path: INVENTORY if path == cm.MODELS_YAML else {})

    assert cm.main([]) == 0

    out = capsys.readouterr().out
    assert str(data / "models" / "old.gguf") in out
    assert "active.gguf" not in out
    assert (data / "models" / "old.gguf").exists()
    assert cm.hf_cache_dir() == data / "models" / "huggingface" / "hub"
