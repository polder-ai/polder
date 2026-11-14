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


# ---------------------------------------------------------------------------
# --apply safeguards
# ---------------------------------------------------------------------------


def _inventory_only(monkeypatch):
    monkeypatch.setattr(cm, "_load_yaml", lambda path: INVENTORY if path == cm.MODELS_YAML else {})


def test_a_folder_named_gguf_is_never_removed(tmp_path, monkeypatch, capsys):
    models = tmp_path / "repo" / "models"
    _models(models)
    (models / "folder.gguf").mkdir()
    (models / "folder.gguf" / "inside.txt").write_text("keep", encoding="utf-8")
    _inventory_only(monkeypatch)

    assert cm.main(["--apply", "-y"]) == 0

    assert (models / "folder.gguf" / "inside.txt").is_file()
    assert not (models / "old.gguf").exists()
    assert (models / "active.gguf").exists()
    assert "not a regular file" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need privileges on Windows")
def test_a_link_named_gguf_is_never_followed(tmp_path, monkeypatch):
    models = tmp_path / "repo" / "models"
    _models(models)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"keep")
    (models / "link.gguf").symlink_to(victim)
    _inventory_only(monkeypatch)

    assert cm.main(["--apply", "-y"]) == 0

    assert (models / "link.gguf").is_symlink()
    assert victim.read_bytes() == b"keep"


def test_the_home_folder_and_a_root_are_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cm.Path, "home", staticmethod(lambda: tmp_path))
    flags = {"relocated": True, "apply": True, "assume_yes": False}
    assert "home folder" in cm.models_dir_refusal(tmp_path, **flags)
    assert "filesystem root" in cm.models_dir_refusal(Path(tmp_path.anchor), **flags)

    (tmp_path / "repo" / "polder.yaml").write_text(
        f"paths:\n  modelsDir: '{tmp_path}'\n", encoding="utf-8"
    )
    (tmp_path / "old.gguf").write_bytes(b"")
    _inventory_only(monkeypatch)
    assert cm.main(["--apply", "-y"]) == 1
    assert (tmp_path / "old.gguf").exists()
    assert "refusing" in capsys.readouterr().err


def _relocated(tmp_path, monkeypatch) -> Path:
    disk = tmp_path / "Große Platte" / "models"
    _models(disk)
    (tmp_path / "repo" / "polder.yaml").write_text(
        f"paths:\n  modelsDir: '{disk}'\n", encoding="utf-8"
    )
    _inventory_only(monkeypatch)
    return disk


def test_unattended_cleanup_of_an_unmarked_relocated_folder_is_refused(
    tmp_path, monkeypatch, capsys
):
    disk = _relocated(tmp_path, monkeypatch)

    assert cm.main(["--apply", "-y"]) == 1

    assert (disk / "old.gguf").exists()
    assert ".polder-models" in capsys.readouterr().err


def test_a_marked_relocated_folder_may_be_cleaned_unattended(tmp_path, monkeypatch):
    disk = _relocated(tmp_path, monkeypatch)
    (disk / ".polder-models").write_text("x", encoding="utf-8")

    assert cm.main(["--apply", "-y"]) == 0

    assert not (disk / "old.gguf").exists()
    assert (disk / "active.gguf").exists()


def test_an_unmarked_relocated_folder_asks_per_file(tmp_path, monkeypatch):
    disk = _relocated(tmp_path, monkeypatch)
    asked: list[str] = []
    monkeypatch.setattr(cm, "confirm", lambda prompt: asked.append(prompt) or True)

    assert cm.main(["--apply"]) == 0

    assert len(asked) == 1
    assert "old.gguf" in asked[0]
    assert not (disk / "old.gguf").exists()
