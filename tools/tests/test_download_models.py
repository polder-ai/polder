"""Tests for tools/download-models.py: license gating and checksum verification.

Offline: the HTTP fetch is replaced; files live in tmp_path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "download_models", TOOLS_DIR / "download-models.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


dm = _load()


@pytest.fixture(autouse=True)
def _checkout_mode(monkeypatch, tmp_path):
    """No data directory, no platform config of the developer's, no Hugging Face home."""
    for name in ("POLDER_DATA_DIR", "POLDER_CONFIG", "HF_HOME"):
        # setenv first: delenv of an absent variable records no undo, and main() sets HF_HOME.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "no-polder-root"))


# Only used to resolve relative target paths; never written to.
ROOT = Path("/nonexistent-polder-root")
PAYLOAD = b"GGUF test payload"
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


def _entry(**overrides):
    raw = {
        "name": "tiny",
        "kind": "gguf",
        "repo_id": "example/tiny-gguf",
        "filename": "tiny.gguf",
        "target_path": "models/tiny.gguf",
        "sha256": PAYLOAD_SHA,
        "license": "Apache-2.0",
    }
    raw.update(overrides)
    return raw


def _restricted(**overrides):
    fields = {
        "name": "nc-model",
        "license": "CC-BY-NC-4.0",
        "license_warning": "Non-commercial use only.",
        **overrides,
    }
    return dm.parse_entry(_entry(**fields), ROOT)


# ---------------------------------------------------------------------------
# License gating
# ---------------------------------------------------------------------------


def test_unrestricted_model_needs_no_acceptance():
    entry = dm.parse_entry(_entry(), ROOT)
    assert not entry.restricted
    assert dm.license_accepted(entry, [])


def test_restricted_model_is_refused_without_acceptance():
    entry = _restricted()
    assert entry.restricted
    assert not dm.license_accepted(entry, [])
    assert dm.refused_by_license([entry], []) == [entry]


def test_restricted_model_accepted_by_license_id_case_insensitive():
    assert dm.license_accepted(_restricted(), ["cc-by-nc-4.0"])


def test_restricted_model_accepted_by_name():
    assert dm.license_accepted(_restricted(), ["nc-model"])


def test_accepting_another_license_does_not_help():
    assert not dm.license_accepted(_restricted(), ["Apache-2.0", "other-model"])


def test_other_is_not_an_acceptance_token():
    entry = _restricted(license="other")
    assert not dm.license_accepted(entry, ["other"])
    assert dm.license_accepted(entry, ["nc-model"])
    assert "--accept-license nc-model" in dm.license_refusal_message(entry)


def test_license_is_required():
    raw = _entry()
    del raw["license"]
    with pytest.raises(dm.ModelConfigError, match="license"):
        dm.parse_entry(raw, ROOT)


def test_download_refuses_everything_before_fetching(monkeypatch, capsys):
    free = dm.parse_entry(_entry(name="free"), ROOT)
    restricted = _restricted()

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("nothing may be downloaded while a license is refused")

    monkeypatch.setattr(dm, "download_gguf", must_not_run)
    rc = dm.cmd_download([free, restricted], accepted=[], allow_unpinned=False)

    assert rc == 2
    err = capsys.readouterr().err
    assert "nc-model" in err
    assert "--accept-license CC-BY-NC-4.0" in err


def test_main_download_with_acceptance_proceeds(tmp_path, monkeypatch):
    config = tmp_path / "models.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            models:
              - name: nc-model
                kind: gguf
                repo_id: example/nc
                filename: nc.gguf
                target_path: {tmp_path / "nc.gguf"}
                sha256: "{PAYLOAD_SHA}"
                license: CC-BY-NC-4.0
                license_warning: "Non-commercial use only."
            """
        ),
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(dm, "download_gguf", lambda entry, **_: calls.append(entry.name) or True)

    assert dm.main(["download", "--config", str(config)]) == 2
    assert calls == []
    assert dm.main(["download", "--config", str(config), "--accept-license", "CC-BY-NC-4.0"]) == 0
    assert calls == ["nc-model"]


def test_committed_inventory_declares_licenses():
    entries = dm.load_entries(TOOLS_DIR / "models.yaml")
    assert entries
    for entry in entries:
        assert entry.license, entry.name
        if entry.kind == "gguf":
            assert entry.sha256, f"{entry.name}: gguf entries must be pinned"
            assert entry.revision, f"{entry.name}: gguf entries must pin a revision"


# ---------------------------------------------------------------------------
# Checksum verification
# ---------------------------------------------------------------------------


def _gguf(tmp_path, **overrides):
    return dm.parse_entry(_entry(**overrides), tmp_path)


def _fake_fetch(payload: bytes):
    def fetch(url, dest):
        assert url.startswith("https://huggingface.co/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)

    return fetch


def test_matching_download_is_moved_into_place(tmp_path, monkeypatch):
    entry = _gguf(tmp_path)
    monkeypatch.setattr(dm, "_fetch", _fake_fetch(PAYLOAD))

    assert dm.download_gguf(entry, allow_unpinned=False)
    assert entry.target_path.read_bytes() == PAYLOAD
    assert not entry.target_path.with_name("tiny.gguf.part").exists()


def test_mismatching_download_is_deleted(tmp_path, monkeypatch, capsys):
    entry = _gguf(tmp_path)
    monkeypatch.setattr(dm, "_fetch", _fake_fetch(b"tampered"))

    assert not dm.download_gguf(entry, allow_unpinned=False)
    assert not entry.target_path.exists()
    assert not entry.target_path.with_name("tiny.gguf.part").exists()
    assert "MISMATCH" in capsys.readouterr().err


def test_unpinned_download_is_refused_without_flag(tmp_path, monkeypatch):
    entry = _gguf(tmp_path, sha256=None)

    def must_not_fetch(*_args):
        raise AssertionError("an unpinned file must not be fetched without --allow-unpinned")

    monkeypatch.setattr(dm, "_fetch", must_not_fetch)
    assert not dm.download_gguf(entry, allow_unpinned=False)


def test_unpinned_download_with_flag_warns(tmp_path, monkeypatch, capsys):
    entry = _gguf(tmp_path, sha256=None)
    monkeypatch.setattr(dm, "_fetch", _fake_fetch(PAYLOAD))

    assert dm.download_gguf(entry, allow_unpinned=True)
    err = capsys.readouterr().err
    assert "UNVERIFIED" in err
    assert PAYLOAD_SHA in err


def test_verified_file_is_not_downloaded_again(tmp_path, monkeypatch):
    entry = _gguf(tmp_path)
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(PAYLOAD)
    monkeypatch.setattr(dm, "_fetch", lambda *_: pytest.fail("must not re-download"))
    assert dm.download_gguf(entry, allow_unpinned=False)


def test_verify_fails_on_mismatch_missing_and_unpinned(tmp_path):
    good = _gguf(tmp_path, name="good", target_path="models/good.gguf")
    bad = _gguf(tmp_path, name="bad", target_path="models/bad.gguf")
    missing = _gguf(tmp_path, name="missing", target_path="models/missing.gguf")
    unpinned = _gguf(tmp_path, name="unpinned", target_path="models/unpinned.gguf", sha256=None)
    for entry, data in ((good, PAYLOAD), (bad, b"changed one byte"), (unpinned, PAYLOAD)):
        entry.target_path.parent.mkdir(parents=True, exist_ok=True)
        entry.target_path.write_bytes(data)

    assert dm.cmd_verify([good]) == 0
    for entry in (bad, missing, unpinned):
        assert dm.cmd_verify([entry]) == 1, entry.name


def test_invalid_pin_is_rejected():
    with pytest.raises(dm.ModelConfigError, match="64 hex"):
        dm.parse_entry(_entry(sha256="1234"), ROOT)


def test_only_selects_exact_names(tmp_path):
    entries = [_gguf(tmp_path, name="a"), _gguf(tmp_path, name="b")]
    assert [e.name for e in dm.select_entries(entries, "", ["b"])] == ["b"]
    with pytest.raises(dm.ModelConfigError, match="unknown"):
        dm.select_entries(entries, "", ["c"])


# ---------------------------------------------------------------------------
# Hugging Face snapshots: file filter, cache ref, committed inventory
# ---------------------------------------------------------------------------

REVISION = "5617a9f61b028005a4858fdac845db406aefb181"


def _hf(**overrides):
    raw = {
        "name": "tok",
        "kind": "hf",
        "repo_id": "example/model",
        "revision": REVISION,
        "license": "MIT",
        "allow_patterns": ["tokenizer.json", "config.json"],
        "cache_ref": "main",
    }
    raw.update(overrides)
    return dm.parse_entry(raw, ROOT)


def _fake_hub(monkeypatch, calls):
    """Stand in for huggingface_hub so nothing is fetched."""
    module = type(sys)("huggingface_hub")
    module.snapshot_download = lambda **kwargs: calls.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", module)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")


def test_hf_download_is_limited_to_the_allowed_files(tmp_path, monkeypatch):
    calls: list[dict] = []
    _fake_hub(monkeypatch, calls)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))

    assert dm.download_hf(_hf())

    assert calls == [
        {
            "repo_id": "example/model",
            "revision": REVISION,
            "allow_patterns": ["tokenizer.json", "config.json"],
        }
    ]


def test_hf_download_without_patterns_fetches_the_whole_repository(tmp_path, monkeypatch):
    calls: list[dict] = []
    _fake_hub(monkeypatch, calls)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))

    assert dm.download_hf(_hf(allow_patterns=[], cache_ref=None))

    assert calls[0]["allow_patterns"] is None


def test_cache_ref_lets_an_offline_load_by_name_find_the_pinned_snapshot(tmp_path, monkeypatch):
    calls: list[dict] = []
    _fake_hub(monkeypatch, calls)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))

    dm.download_hf(_hf())

    ref = tmp_path / "models--example--model" / "refs" / "main"
    assert ref.read_text(encoding="utf-8") == REVISION


def test_a_stale_cache_ref_is_moved_to_the_pinned_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    ref = tmp_path / "models--example--model" / "refs" / "main"
    ref.parent.mkdir(parents=True)
    ref.write_text("0" * 40, encoding="utf-8")

    dm.record_cache_ref(_hf())

    assert ref.read_text(encoding="utf-8") == REVISION


def test_verify_needs_the_named_files_and_the_cache_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    entry = _hf()
    snapshot = tmp_path / "models--example--model" / "snapshots" / REVISION
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer.json").write_text("{}", encoding="utf-8")
    assert not dm.hf_snapshot_present(entry), "config.json is missing"

    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    assert not dm.hf_snapshot_present(entry), "refs/main is missing"

    dm.record_cache_ref(entry)
    assert dm.hf_snapshot_present(entry)


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "gguf", "filename": "m.gguf", "target_path": "models/m.gguf"},
        {"allow_patterns": "tokenizer.json"},
        {"revision": None},
    ],
)
def test_filter_and_cache_ref_are_validated(overrides):
    with pytest.raises(dm.ModelConfigError):
        _hf(**overrides)


def _committed():
    return {e.name: e for e in dm.load_entries(TOOLS_DIR / "models.yaml", ROOT)}


def test_the_quickstart_profile_downloads_the_bge_m3_tokenizer_only():
    """cpu-16gb indexes with service_for_rebuild, and the indexer still loads the tokenizer."""
    entries = _committed()
    tokenizer = entries["bge-m3-tokenizer"]
    full = entries["bge-m3"]

    assert tokenizer.wanted_by("cpu-16gb")
    assert tokenizer.repo_id == full.repo_id
    assert tokenizer.revision == full.revision, "same pinned revision as the full snapshot"
    assert tokenizer.cache_ref == "main"
    assert "tokenizer.json" in tokenizer.allow_patterns
    weights = (".bin", ".safetensors", ".onnx", ".pt")
    assert not any(pattern.endswith(weights) for pattern in tokenizer.allow_patterns)
    selected = {e.name for e in dm.select_entries(list(entries.values()), "cpu-16gb")}
    assert "bge-m3-tokenizer" in selected
    assert "bge-m3" not in selected, "the 2.3 GB weights stay out of the quickstart"


def test_the_reranker_download_is_one_weight_format_and_the_tokenizer_files():
    reranker = _committed()["mmarco-mminilmv2-l12-h384"]

    assert reranker.revision, "keeps the revision pin"
    assert "model.safetensors" in reranker.allow_patterns
    assert "pytorch_model.bin" not in reranker.allow_patterns
    assert not any(p.startswith(("onnx", "openvino")) or "*" in p for p in reranker.allow_patterns)


# ---------------------------------------------------------------------------
# Where models land: the checkout, the data directory, or paths.modelsDir
# ---------------------------------------------------------------------------

_AWKWARD = Path("Zoë Müller") / "App Data" / "Polder"


def _inventory(tmp_path: Path) -> Path:
    config = tmp_path / "models.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            models:
              - name: tiny
                kind: gguf
                repo_id: example/tiny-gguf
                filename: tiny.gguf
                target_path: models/tiny.gguf
                sha256: "{PAYLOAD_SHA}"
                license: Apache-2.0
            """
        ),
        encoding="utf-8",
    )
    return config


def _targets_of_a_download(monkeypatch, tmp_path) -> list[Path]:
    targets: list[Path] = []
    monkeypatch.setattr(
        dm, "download_gguf", lambda entry, **_: targets.append(entry.target_path) or True
    )
    assert dm.main(["download", "--config", str(_inventory(tmp_path))]) == 0
    return targets


def test_checkout_mode_downloads_into_the_repository_models_folder(tmp_path, monkeypatch):
    assert _targets_of_a_download(monkeypatch, tmp_path) == [
        (dm.REPO_ROOT / "models" / "tiny.gguf").resolve()
    ]
    assert "HF_HOME" not in dm.os.environ


def test_a_data_dir_moves_the_models_and_the_hugging_face_home(tmp_path, monkeypatch):
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))

    assert _targets_of_a_download(monkeypatch, tmp_path) == [
        (data / "models" / "tiny.gguf").resolve()
    ]
    assert dm.os.environ["HF_HOME"] == str(data / "models" / "huggingface")
    assert dm.hf_cache_dir() == data / "models" / "huggingface" / "hub"


def test_an_hf_home_from_the_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / _AWKWARD))
    monkeypatch.setenv("HF_HOME", str(tmp_path / "own-hf"))
    _targets_of_a_download(monkeypatch, tmp_path)
    assert dm.os.environ["HF_HOME"] == str(tmp_path / "own-hf")


def test_paths_models_dir_relocates_the_models_of_a_checkout(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    big_disk = tmp_path / "Große Platte" / "models"
    (root / "polder.yaml").write_text(f"paths:\n  modelsDir: '{big_disk}'\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_ROOT", str(root))

    assert _targets_of_a_download(monkeypatch, tmp_path) == [(big_disk / "tiny.gguf").resolve()]
    assert dm.os.environ["HF_HOME"] == str(big_disk / "huggingface")


def test_a_relative_models_dir_stops_the_download(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "polder.yaml").write_text("paths:\n  modelsDir: models\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_ROOT", str(root))
    monkeypatch.setattr(dm, "download_gguf", lambda entry, **_: pytest.fail("downloaded"))

    assert dm.main(["download", "--config", str(_inventory(tmp_path))]) == 1
    assert "modelsDir" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Owner-only folders, the cleanup marker, and the .part file
# ---------------------------------------------------------------------------

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and links")


def test_a_relocated_download_marks_its_folder_for_cleanup(tmp_path, monkeypatch):
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    _targets_of_a_download(monkeypatch, tmp_path)
    assert (data / "models" / ".polder-models").is_file()
    assert {p.name for p in data.iterdir()} >= {"config", "models", "index", "db", "logs"}


def test_a_checkout_download_leaves_no_marker(tmp_path, monkeypatch):
    _targets_of_a_download(monkeypatch, tmp_path)
    assert not (dm.REPO_ROOT / "models" / ".polder-models").exists()


@posix_only
def test_a_relocated_download_creates_the_folders_owner_only(tmp_path, monkeypatch):
    import stat

    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    _targets_of_a_download(monkeypatch, tmp_path)
    assert stat.S_IMODE((data / "models").stat().st_mode) == 0o700
    assert stat.S_IMODE(data.stat().st_mode) == 0o700


@posix_only
def test_a_shared_models_dir_is_warned_about(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repo"
    root.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    (root / "polder.yaml").write_text(f"paths:\n  modelsDir: '{shared}'\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_ROOT", str(root))
    _targets_of_a_download(monkeypatch, tmp_path)
    assert "writable by other users" in capsys.readouterr().err


@posix_only
def test_a_link_planted_as_the_part_file_is_replaced_not_followed(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    part = tmp_path / "m.gguf.part"
    part.symlink_to(victim)

    with dm.open_part_file(part) as out:
        out.write(PAYLOAD)

    assert victim.read_text(encoding="utf-8") == "keep me"
    assert not part.is_symlink()
    assert part.read_bytes() == PAYLOAD


def test_fetch_writes_a_fresh_part_file(tmp_path, monkeypatch):
    class Response:
        def __init__(self) -> None:
            self.headers = {"Content-Length": str(len(PAYLOAD))}
            self._chunks = [PAYLOAD, b""]

        def read(self, _size):
            return self._chunks.pop(0)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(dm.urllib.request, "urlopen", lambda request, timeout: Response())
    part = tmp_path / "models" / "m.gguf.part"
    part.parent.mkdir()
    part.write_bytes(b"stale leftover that is longer than the payload")

    dm._fetch("https://huggingface.co/example/tiny/resolve/main/m.gguf", part)

    assert part.read_bytes() == PAYLOAD
