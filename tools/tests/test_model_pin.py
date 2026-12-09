"""run-all verifies a GGUF model against its pin before llama-server starts (#311)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import model_pin  # noqa: E402

CONTENT = b"synthetic gguf bytes"
PIN = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture
def model(tmp_path: Path) -> Path:
    path = tmp_path / "m.gguf"
    path.write_bytes(CONTENT)
    return path


def test_a_matching_model_is_hashed_once_then_trusted_by_its_stamp(model, monkeypatch):
    assert model_pin.verify_model(model, PIN.upper()) == "hashed"
    assert json.loads(model_pin.stamp_path(model).read_text())["sha256"] == PIN
    monkeypatch.setattr(model_pin, "sha256_of", lambda _p: pytest.fail("hashed again"))
    assert model_pin.verify_model(model, PIN) == "stamp"


def test_a_model_that_does_not_match_is_refused_and_leaves_no_stamp(model):
    with pytest.raises(model_pin.ModelPinError, match="does not match its pinned SHA-256"):
        model_pin.verify_model(model, "0" * 64)
    assert not model_pin.stamp_path(model).exists()


def test_a_replaced_file_is_hashed_again_and_refused(model):
    model_pin.verify_model(model, PIN)
    model.write_bytes(b"tampered bytes, same stamp")
    with pytest.raises(model_pin.ModelPinError):
        model_pin.verify_model(model, PIN)
    assert not model_pin.stamp_path(model).exists()


def test_a_changed_modification_time_or_pin_needs_a_new_hash(model, monkeypatch):
    model_pin.verify_model(model, PIN)
    st = model.stat()
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert model_pin.verify_model(model, PIN) == "hashed"
    with pytest.raises(model_pin.ModelPinError):
        model_pin.verify_model(model, "f" * 64)


def test_an_unreadable_stamp_means_a_full_hash(model):
    model_pin.stamp_path(model).write_text("{not json")
    assert model_pin.verify_model(model, PIN) == "hashed"


def test_pin_for_finds_the_gguf_entry_by_target_path():
    inventory = {
        "models": [
            {"name": "a", "kind": "hf", "target_path": "models/a.gguf", "sha256": "1" * 64},
            {"name": "b", "kind": "gguf", "target_path": "models/b.gguf", "sha256": "AB" * 32},
            {"name": "c", "kind": "gguf", "target_path": "models/c.gguf", "sha256": None},
        ]
    }
    assert model_pin.pin_for(inventory, "models/b.gguf") == "ab" * 32
    assert model_pin.pin_for(inventory, "models/a.gguf") is None
    assert model_pin.pin_for(inventory, "models/c.gguf") is None
    assert model_pin.pin_for(inventory, "models/own.gguf") is None
    assert model_pin.pin_for(None, "models/b.gguf") is None


def _load_run_all():
    # Reuse the module another test file loaded, so all tests share one module state.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def test_run_all_refuses_to_resolve_a_llama_server_whose_model_does_not_match(
    tmp_path, monkeypatch
):
    run_all = _load_run_all()
    models = tmp_path / "models"
    models.mkdir()
    (models / "m.gguf").write_bytes(CONTENT)
    inventory = tmp_path / "models.yaml"
    inventory.write_text(
        "models:\n"
        "  - name: m\n    kind: gguf\n    target_path: models/m.gguf\n"
        f'    sha256: "{"0" * 64}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(run_all, "MODELS_INVENTORY", inventory)
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "find_llama_server", lambda: Path("/usr/bin/llama-server"))
    spec = {"type": "llama-server", "port": 8005, "model": "models/m.gguf"}
    with pytest.raises(ValueError, match=r"inference: m\.gguf does not match"):
        run_all.resolve_command("inference", spec)

    inventory.write_text(inventory.read_text().replace("0" * 64, PIN), encoding="utf-8")
    resolved = run_all.resolve_command("inference", spec)
    assert str(models / "m.gguf") in resolved.cmd
