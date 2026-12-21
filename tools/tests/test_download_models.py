"""Tests for tools/download-models.py: licenses, pins, resume, the host allow-list, progress.

Offline: downloads go to the ``fake_hub`` fixture (conftest.py), a local HTTP server on
127.0.0.1; files live in tmp_path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import stat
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
    for name in ("POLDER_DATA_DIR", "POLDER_CONFIG", "HF_HOME", "HF_HUB_CACHE", "HF_TOKEN"):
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
        if entry.kind == "hf":
            assert entry.revision, f"{entry.name}: hf entries must pin a revision"
            assert len(entry.revision) == 40, f"{entry.name}: pin a commit, not a branch"


# ---------------------------------------------------------------------------
# Checksum verification (a local fake hub stands in for huggingface.co)
# ---------------------------------------------------------------------------

GGUF_PATH = "/example/tiny-gguf/resolve/main/tiny.gguf"
BIG = bytes(range(256)) * 64  # 16 KiB, so a body can be cut in the middle
BIG_SHA = hashlib.sha256(BIG).hexdigest()


def _gguf(tmp_path, **overrides):
    return dm.parse_entry(_entry(**overrides), tmp_path)


def _downloader(hub, *, hosts=("127.0.0.1",), retries=3, progress=None):
    """A downloader whose allow-list is the fake hub; sleeps are recorded, not slept."""
    sleeps: list[float] = []
    policy = dm.NetworkPolicy(
        endpoint=hub.url(""),
        hosts=frozenset(hosts),
        schemes=frozenset({"http"}),
        token_host="127.0.0.1",
        any_port=True,
    )
    dl = dm.Downloader(
        policy=policy,
        proxies={},
        retries=retries,
        backoff=1.0,
        timeout=5,
        sleep=sleeps.append,
        progress=progress or dm.Progress(),
    )
    return dl, sleeps


def _part(entry):
    return entry.target_path.with_name(entry.target_path.name + ".part")


def test_matching_download_is_moved_into_place(tmp_path, fake_hub):
    entry = _gguf(tmp_path)
    fake_hub.serve(GGUF_PATH, PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert entry.target_path.read_bytes() == PAYLOAD
    assert not _part(entry).exists()
    assert not dm.state_path(_part(entry)).exists()


def test_mismatching_download_is_deleted(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path)
    fake_hub.serve(GGUF_PATH, b"tampered")
    dl, _ = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert not entry.target_path.exists()
    assert not _part(entry).exists()
    assert not dm.state_path(_part(entry)).exists()
    assert "MISMATCH" in capsys.readouterr().err


def test_unpinned_download_is_refused_without_flag(tmp_path, fake_hub):
    entry = _gguf(tmp_path, sha256=None)
    fake_hub.serve(GGUF_PATH, PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert fake_hub.requests == [], "an unpinned file must not be fetched without the flag"


def test_unpinned_download_with_flag_warns(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path, sha256=None)
    fake_hub.serve(GGUF_PATH, PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=True, downloader=dl)
    err = capsys.readouterr().err
    assert "UNVERIFIED" in err
    assert PAYLOAD_SHA in err


def test_verified_file_is_not_downloaded_again(tmp_path, fake_hub):
    entry = _gguf(tmp_path)
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert fake_hub.requests == []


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


def _hf_paths(revision=REVISION):
    return f"/example/model/resolve/{revision}/tokenizer.json", (
        f"/example/model/resolve/{revision}/config.json"
    )


TOKENIZER = b'{"tokenizer": true}'
CONFIG = b'{"config": true}'


def _serve_snapshot(hub):
    tokenizer, config = _hf_paths()
    hub.serve(tokenizer, TOKENIZER)
    hub.serve(config, CONFIG)


def _snapshot(tmp_path):
    return tmp_path / "models--example--model" / "snapshots" / REVISION


def test_hf_download_fetches_only_the_allowed_files_into_the_cache(tmp_path, monkeypatch, fake_hub):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    fake_hub.serve(f"/example/model/resolve/{REVISION}/model.safetensors", b"weights")
    dl, _ = _downloader(fake_hub)

    assert dm.download_hf(_hf(), allow_unpinned=True, downloader=dl)

    assert sorted(fake_hub.paths()) == sorted(_hf_paths()), "no listing, no other file"
    snapshot = _snapshot(tmp_path)
    assert (snapshot / "tokenizer.json").read_bytes() == TOKENIZER
    assert (snapshot / "config.json").read_bytes() == CONFIG
    assert dl.observed == {
        "tok": {
            "tokenizer.json": hashlib.sha256(TOKENIZER).hexdigest(),
            "config.json": hashlib.sha256(CONFIG).hexdigest(),
        }
    }


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege on Windows")
def test_hf_files_are_blobs_linked_from_the_snapshot_as_huggingface_hub_lays_them_out(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    dl, _ = _downloader(fake_hub)

    assert dm.download_hf(_hf(), allow_unpinned=True, downloader=dl)

    link = _snapshot(tmp_path) / "tokenizer.json"
    digest = hashlib.sha256(TOKENIZER).hexdigest()
    assert link.is_symlink()
    assert os.readlink(link) == os.path.join("..", "..", "blobs", digest)
    assert (tmp_path / "models--example--model" / "blobs" / digest).read_bytes() == TOKENIZER


def test_without_links_the_file_lands_in_the_snapshot_itself(tmp_path, monkeypatch, fake_hub):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)

    def no_links(*_args, **_kwargs):
        raise OSError("symbolic links are not available")

    monkeypatch.setattr(dm.os, "symlink", no_links)
    dl, _ = _downloader(fake_hub)

    assert dm.download_hf(_hf(), allow_unpinned=True, downloader=dl)
    link = _snapshot(tmp_path) / "tokenizer.json"
    assert not link.is_symlink()
    assert link.read_bytes() == TOKENIZER


def test_cache_ref_lets_an_offline_load_by_name_find_the_pinned_snapshot(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    dl, _ = _downloader(fake_hub)

    assert dm.download_hf(_hf(), allow_unpinned=True, downloader=dl)

    ref = tmp_path / "models--example--model" / "refs" / "main"
    assert ref.read_text(encoding="utf-8") == REVISION
    assert dm.hf_snapshot_present(_hf())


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
    # Compare before and after: a relocated download into the checkout's models/ may have left
    # a marker there on this machine, and that is not this download's doing (#61).
    marker = dm.REPO_ROOT / "models" / ".polder-models"
    existed = marker.exists()
    _targets_of_a_download(monkeypatch, tmp_path)
    assert marker.exists() == existed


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


def test_a_leftover_part_without_its_record_is_replaced_not_resumed(tmp_path, fake_hub):
    entry = _gguf(tmp_path)
    _part(entry).parent.mkdir(parents=True)
    _part(entry).write_bytes(b"stale leftover that is longer than the payload")
    fake_hub.serve(GGUF_PATH, PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "Range" not in fake_hub.requests[0].headers
    assert entry.target_path.read_bytes() == PAYLOAD


# ---------------------------------------------------------------------------
# Resume: range requests, and only for a .part this script created
# ---------------------------------------------------------------------------


def _interrupted(tmp_path, hub, *, cut=5000):
    """Leave a .part (and its record) the way a dropped connection does."""
    entry = _gguf(tmp_path, sha256=BIG_SHA)
    hub.serve(GGUF_PATH, BIG, truncate=[cut])
    dl, _ = _downloader(hub, retries=1)
    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert _part(entry).stat().st_size == cut
    hub.requests.clear()
    return entry


def test_an_interrupted_download_resumes_with_a_range_request(tmp_path, fake_hub):
    entry = _gguf(tmp_path, sha256=BIG_SHA)
    fake_hub.serve(GGUF_PATH, BIG, truncate=[5000])
    dl, sleeps = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    assert entry.target_path.read_bytes() == BIG
    first, second = fake_hub.requests
    assert "Range" not in first.headers
    assert second.headers["Range"] == "bytes=5000-"
    assert second.headers["If-Range"] == '"v1"'
    assert sleeps == [1.0]
    assert not _part(entry).exists()
    assert not dm.state_path(_part(entry)).exists()


def test_a_failed_run_keeps_the_part_and_the_next_run_resumes_it(tmp_path, fake_hub, capsys):
    entry = _interrupted(tmp_path, fake_hub)
    assert "kept; run the same command again" in capsys.readouterr().err

    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)
    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    assert [seen.headers.get("Range") for seen in fake_hub.requests] == ["bytes=5000-"]
    assert entry.target_path.read_bytes() == BIG


def test_a_server_that_ignores_range_restarts_from_byte_zero(tmp_path, fake_hub):
    entry = _interrupted(tmp_path, fake_hub)
    fake_hub.serve(GGUF_PATH, BIG, honor_range=False)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert entry.target_path.read_bytes() == BIG


@pytest.mark.parametrize(
    "mismatch",
    [{"range_shift": 1}, {"range_etag": '"v2"'}],
    ids=["content-range-elsewhere", "another-etag"],
)
def test_a_206_that_does_not_continue_the_file_starts_over(tmp_path, fake_hub, mismatch):
    entry = _interrupted(tmp_path, fake_hub)
    fake_hub.serve(GGUF_PATH, BIG, **mismatch)
    dl, sleeps = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    ranges = [seen.headers.get("Range") for seen in fake_hub.requests]
    assert ranges == ["bytes=5000-", None], "one refused resume, then a fresh download"
    assert sleeps == [], "starting over does not wait"
    assert entry.target_path.read_bytes() == BIG


def test_a_part_recorded_for_another_pin_is_not_resumed(tmp_path, fake_hub):
    entry = _interrupted(tmp_path, fake_hub)
    record = dm.state_path(_part(entry))
    data = json.loads(record.read_text(encoding="utf-8"))
    data["sha256"] = "0" * 64
    record.write_text(json.dumps(data), encoding="utf-8")
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "Range" not in fake_hub.requests[0].headers


@posix_only
def test_a_link_planted_as_the_part_is_never_appended_to(tmp_path, fake_hub):
    entry = _interrupted(tmp_path, fake_hub)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(_part(entry).read_bytes())
    _part(entry).unlink()
    _part(entry).symlink_to(victim)
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert victim.read_bytes() == BIG[:5000], "the link target is untouched"
    assert "Range" not in fake_hub.requests[0].headers
    assert entry.target_path.read_bytes() == BIG


def test_a_part_with_a_second_name_is_never_appended_to(tmp_path, fake_hub):
    entry = _interrupted(tmp_path, fake_hub)
    other = tmp_path / "other-name.bin"
    os.link(_part(entry), other)
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert other.read_bytes() == BIG[:5000]
    assert "Range" not in fake_hub.requests[0].headers


def test_damaged_kept_bytes_are_caught_by_the_hash_and_downloaded_again(tmp_path, fake_hub):
    entry = _interrupted(tmp_path, fake_hub)
    with _part(entry).open("r+b") as handle:  # same file, same inode: only the hash can tell
        handle.write(b"\x00" * 16)
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert [seen.headers.get("Range") for seen in fake_hub.requests] == ["bytes=5000-", None]
    assert entry.target_path.read_bytes() == BIG


def test_transient_errors_are_retried_with_backoff(tmp_path, fake_hub):
    entry = _gguf(tmp_path)
    fake_hub.serve(GGUF_PATH, PAYLOAD, failures=[503, 429])
    dl, sleeps = _downloader(fake_hub, retries=3)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert sleeps == [1.0, 2.0]


def test_retries_end_with_a_clear_message(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path)
    fake_hub.serve(GGUF_PATH, PAYLOAD, failures=[503] * 5)
    dl, sleeps = _downloader(fake_hub, retries=3)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    err = capsys.readouterr().err
    assert "gave up after 3 failed attempt(s)" in err
    assert "HTTP 503" in err
    assert sleeps == [1.0, 2.0]
    assert len(fake_hub.requests) == 3


def test_a_permanent_error_is_not_retried(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path)  # no route: 404
    dl, sleeps = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "HTTP 404" in capsys.readouterr().err
    assert sleeps == []
    assert len(fake_hub.requests) == 1


# ---------------------------------------------------------------------------
# The host allow-list and redirects (ADR 0008)
# ---------------------------------------------------------------------------


def test_the_allow_list_is_fixed():
    """Changing this set needs a security review (ADR 0008)."""
    assert {
        "huggingface.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cdn-lfs-eu-1.hf.co",
        "cdn-lfs.huggingface.co",
        "cdn-lfs-us-1.huggingface.co",
        "cdn-lfs-eu-1.huggingface.co",
        "cas-bridge.xethub.hf.co",
        "us.aws.cdn.hf.co",
    } == dm.ALLOWED_HOSTS
    policy = dm.Downloader().policy
    assert policy == dm.NetworkPolicy()
    assert policy.endpoint == "https://huggingface.co"
    assert policy.schemes == frozenset({"https"})
    assert policy.token_host == "huggingface.co"
    assert not policy.any_port


@pytest.mark.parametrize("host", sorted(dm.ALLOWED_HOSTS))
def test_the_production_policy_accepts_https_to_listed_hosts(host):
    dm.NetworkPolicy().check(f"https://{host}/some/file")
    dm.NetworkPolicy().check(f"https://{host.upper()}:443/some/file")


@pytest.mark.parametrize(
    "url",
    [
        "http://huggingface.co/x",
        "https://example.com/x",
        "https://huggingface.co.example.com/x",
        "https://evil-huggingface.co/x",
        "https://cdn-lfs.hf.co.example.net/x",
        "https://huggingface.co:8443/x",
        "https://user:secret@huggingface.co/x",  # hygiene: allow (URL credentials)
        "https://192.0.2.10/x",
        "file:///etc/passwd",
        "ftp://huggingface.co/x",
    ],
)
def test_the_production_policy_refuses_everything_else(url):
    with pytest.raises(dm.HostRefused):
        dm.NetworkPolicy().check(url)


def test_hf_endpoint_from_the_environment_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_ENDPOINT", "https://mirror.example.com")
    assert dm.gguf_url(_gguf(tmp_path)).startswith("https://huggingface.co/")
    assert dm.Downloader().policy.endpoint == "https://huggingface.co"


def test_a_redirect_to_an_allowed_host_is_followed(tmp_path, fake_hub):
    entry = _gguf(tmp_path)
    fake_hub.redirect(GGUF_PATH, fake_hub.url("/cdn/blob"))
    fake_hub.serve("/cdn/blob", PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert fake_hub.paths() == [GGUF_PATH, "/cdn/blob"]


def test_a_redirect_off_the_allow_list_is_refused_before_any_request(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path)
    fake_hub.redirect(GGUF_PATH, fake_hub.url("/elsewhere", host="localhost"))
    fake_hub.serve("/elsewhere", PAYLOAD)
    dl, sleeps = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert fake_hub.paths() == [GGUF_PATH]
    assert "refusing to contact 'localhost'" in capsys.readouterr().err
    assert sleeps == [], "a refused host is not retried"
    assert not entry.target_path.exists()


def test_every_redirect_hop_is_checked(tmp_path, fake_hub, capsys):
    entry = _gguf(tmp_path)
    fake_hub.redirect(GGUF_PATH, fake_hub.url("/hop"))
    fake_hub.redirect("/hop", fake_hub.url("/elsewhere", host="localhost"))
    fake_hub.serve("/elsewhere", PAYLOAD)
    dl, _ = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert fake_hub.paths() == [GGUF_PATH, "/hop"]
    assert "localhost" in capsys.readouterr().err


def test_the_token_goes_to_the_hub_host_and_never_to_a_download_host(
    tmp_path, fake_hub, monkeypatch
):
    monkeypatch.setenv("HF_TOKEN", "hf_example_token")
    entry = _gguf(tmp_path)
    fake_hub.redirect(GGUF_PATH, fake_hub.url("/cdn/blob", host="localhost"))
    fake_hub.serve("/cdn/blob", PAYLOAD)
    dl, _ = _downloader(fake_hub, hosts=("127.0.0.1", "localhost"))

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    hub_request, cdn_request = fake_hub.requests
    assert hub_request.headers["Authorization"] == "Bearer hf_example_token"
    assert "Authorization" not in cdn_request.headers
    assert cdn_request.host.startswith("localhost")


# ---------------------------------------------------------------------------
# Progress as JSON lines
# ---------------------------------------------------------------------------

PROGRESS_KEYS = {"model", "file", "phase", "bytes", "total", "rate", "eta"}


def test_json_progress_reports_every_phase_of_a_download(tmp_path, fake_hub):
    entry = _gguf(tmp_path, sha256=BIG_SHA)
    fake_hub.serve(GGUF_PATH, BIG)
    stream = io.StringIO()
    dl, _ = _downloader(fake_hub, progress=dm.Progress("json", stream))

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert all(set(event) >= PROGRESS_KEYS for event in events)
    assert [e["phase"] for e in events] == ["start", "download", "verify", "done"]
    download = events[1]
    assert (download["bytes"], download["total"]) == (len(BIG), len(BIG))
    assert download["eta"] == 0
    assert events[-1]["sha256"] == BIG_SHA
    assert events[-1]["pinned"] is True
    assert {e["model"] for e in events} == {"tiny"}
    assert {e["file"] for e in events} == {"tiny.gguf"}


def test_json_progress_reports_retries_and_resumes(tmp_path, fake_hub):
    entry = _gguf(tmp_path, sha256=BIG_SHA)
    fake_hub.serve(GGUF_PATH, BIG, truncate=[5000])
    stream = io.StringIO()
    dl, _ = _downloader(fake_hub, progress=dm.Progress("json", stream))

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    phases = [e["phase"] for e in events]
    assert "retry" in phases
    assert "message" in events[phases.index("retry")]
    resume = events[phases.index("resume")]
    assert (resume["bytes"], resume["total"]) == (5000, len(BIG))


def test_main_with_json_progress_keeps_stdout_for_events(tmp_path, capsys):
    target = tmp_path / "tiny.gguf"
    target.write_bytes(PAYLOAD)
    config = tmp_path / "models.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            models:
              - name: tiny
                kind: gguf
                repo_id: example/tiny-gguf
                filename: tiny.gguf
                target_path: {target}
                sha256: "{PAYLOAD_SHA}"
                license: Apache-2.0
            """
        ),
        encoding="utf-8",
    )

    assert dm.main(["download", "--config", str(config), "--progress", "json"]) == 0

    out, err = capsys.readouterr()
    events = [json.loads(line) for line in out.splitlines()]
    assert [e["phase"] for e in events] == ["present"]
    assert "[license]" in err
    assert "already present and verified" in err


# ---------------------------------------------------------------------------
# Ctrl-C: one line, exit code 130, and a .part the next run resumes
# ---------------------------------------------------------------------------


def _tiny_config(tmp_path: Path) -> Path:
    config = tmp_path / "models.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            models:
              - name: tiny
                kind: gguf
                repo_id: example/tiny-gguf
                filename: tiny.gguf
                target_path: {tmp_path / "tiny.gguf"}
                sha256: "{PAYLOAD_SHA}"
                license: Apache-2.0
            """
        ),
        encoding="utf-8",
    )
    return config


def _interrupt_download(monkeypatch) -> None:
    """download_gguf reports a start, then the user presses Ctrl-C."""

    def interrupted(entry, *, downloader, **_):
        downloader.progress.event("start", model=entry.name, file=entry.filename)
        raise KeyboardInterrupt

    monkeypatch.setattr(dm, "download_gguf", interrupted)


def _main_interrupted(argv: list[str]) -> int:
    # An escaping KeyboardInterrupt would end the whole pytest session, not just fail this test.
    try:
        return dm.main(argv)
    except KeyboardInterrupt:
        pytest.fail("main() let KeyboardInterrupt escape (a traceback for the user)")


def test_ctrl_c_prints_one_line_and_exits_130(tmp_path, monkeypatch, capsys):
    _interrupt_download(monkeypatch)

    assert _main_interrupted(["download", "--config", str(_tiny_config(tmp_path))]) == 130

    err = capsys.readouterr().err
    assert "Traceback" not in err
    lines = err.strip().splitlines()
    assert len(lines) == 1, err
    assert "interrupted" in lines[0]
    assert "again" in lines[0]


def test_ctrl_c_with_json_progress_keeps_stdout_for_events(tmp_path, monkeypatch, capsys):
    _interrupt_download(monkeypatch)
    argv = ["download", "--config", str(_tiny_config(tmp_path)), "--progress", "json"]

    assert _main_interrupted(argv) == 130

    out, err = capsys.readouterr()
    events = [json.loads(line) for line in out.splitlines()]
    assert [e["phase"] for e in events] == ["start"]
    assert "interrupted" in err
    assert "Traceback" not in err


def test_ctrl_c_mid_transfer_keeps_a_resumable_part(tmp_path, fake_hub, monkeypatch):
    monkeypatch.setattr(dm, "CHUNK", 4096)  # BIG arrives in four reads, not one
    entry = _gguf(tmp_path, sha256=BIG_SHA)
    fake_hub.serve(GGUF_PATH, BIG)
    progress = dm.Progress()
    reported: list[int] = []

    def ctrl_c(*, done, **_):
        reported.append(done)
        raise KeyboardInterrupt

    progress.transfer = ctrl_c
    dl, _ = _downloader(fake_hub, progress=progress)
    with pytest.raises(KeyboardInterrupt):
        dm.download_gguf(entry, allow_unpinned=False, downloader=dl)

    part = _part(entry)
    assert len(reported) == 1
    assert reported[0] > 0
    assert part.stat().st_size == reported[0]
    record = json.loads(dm.state_path(part).read_text(encoding="utf-8"))
    assert record["total"] == len(BIG)

    fake_hub.requests.clear()
    dl, _ = _downloader(fake_hub)
    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert [seen.headers.get("Range") for seen in fake_hub.requests] == [f"bytes={reported[0]}-"]
    assert entry.target_path.read_bytes() == BIG


# ---------------------------------------------------------------------------
# Per-file hashes of Hugging Face snapshots
# ---------------------------------------------------------------------------


def _files(pins):
    """``files:`` as models.yaml writes it: a list of {path, sha256} items."""
    return [{"path": path, "sha256": digest} for path, digest in pins.items()]


def _pins(tokenizer=TOKENIZER, config=CONFIG):
    return {
        "tokenizer.json": hashlib.sha256(tokenizer).hexdigest(),
        "config.json": hashlib.sha256(config).hexdigest(),
    }


def test_a_pinned_snapshot_is_verified_file_by_file(tmp_path, monkeypatch, fake_hub, capsys):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    entry = _hf(files=_files(_pins()))
    dl, _ = _downloader(fake_hub)

    assert dm.cmd_download([entry], accepted=[], allow_unpinned=False, downloader=dl) == 0
    assert dl.observed == {}
    assert "UNPINNED" not in capsys.readouterr().err
    assert dm.cmd_verify([entry]) == 0


def test_a_snapshot_file_that_misses_its_pin_is_deleted_and_not_installed(
    tmp_path, monkeypatch, fake_hub, capsys
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    entry = _hf(files=_files(_pins(tokenizer=b"what the maintainer pinned")))
    dl, _ = _downloader(fake_hub)

    assert not dm.download_hf(entry, downloader=dl)

    assert "MISMATCH" in capsys.readouterr().err
    snapshot = _snapshot(tmp_path)
    assert not (snapshot / "tokenizer.json").exists()
    assert (snapshot / "config.json").read_bytes() == CONFIG
    assert not (tmp_path / "models--example--model" / "refs" / "main").exists()
    leftovers = list((tmp_path / "models--example--model" / "blobs").glob("*.part*"))
    assert leftovers == []


def test_an_unpinned_snapshot_downloads_with_a_warning_and_the_observed_hashes(
    tmp_path, monkeypatch, fake_hub, capsys
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    dl, _ = _downloader(fake_hub)

    assert dm.cmd_download([_hf()], accepted=[], allow_unpinned=True, downloader=dl) == 0

    err = capsys.readouterr().err
    assert "UNPINNED SNAPSHOT FILES" in err
    assert hashlib.sha256(TOKENIZER).hexdigest() in err
    assert "--write-hashes" in err


def test_verify_checks_the_pinned_hashes_of_a_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    entry = _hf(files=_files(_pins()))
    snapshot = _snapshot(tmp_path)
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer.json").write_bytes(TOKENIZER)
    (snapshot / "config.json").write_bytes(b"swapped")
    dm.record_cache_ref(entry)

    assert dm.cmd_verify([entry]) == 1
    (snapshot / "config.json").write_bytes(CONFIG)
    assert dm.cmd_verify([entry]) == 0


def test_glob_patterns_are_resolved_through_the_repository_listing(tmp_path, monkeypatch, fake_hub):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    listing = {
        "sha": REVISION,
        "siblings": [
            {"rfilename": "config.json"},
            {"rfilename": "tokenizer.json"},
            {"rfilename": "pytorch_model.bin"},
        ],
    }
    api = f"/api/models/example/model/revision/{REVISION}?blobs=true"
    fake_hub.serve(api, json.dumps(listing).encode(), content_type="application/json")
    dl, _ = _downloader(fake_hub)

    assert dm.download_hf(
        _hf(allow_patterns=["*.json"], cache_ref=None), allow_unpinned=True, downloader=dl
    )
    assert fake_hub.paths()[0] == api
    assert sorted(fake_hub.paths()[1:]) == sorted(_hf_paths())


@pytest.mark.parametrize(
    "listing",
    [
        {"sha": REVISION, "siblings": [{"rfilename": "../../outside.json"}]},
        {"sha": REVISION, "siblings": [{"rfilename": "/etc/passwd.json"}]},
        {"sha": REVISION, "siblings": [{"rfilename": "sub\\..\\..\\x.json"}]},
        {"sha": "0" * 40, "siblings": [{"rfilename": "config.json"}]},
    ],
    ids=["dotdot", "absolute", "backslash", "other-revision"],
)
def test_a_suspicious_repository_listing_is_refused(tmp_path, monkeypatch, fake_hub, listing):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    api = f"/api/models/example/model/revision/{REVISION}?blobs=true"
    fake_hub.serve(api, json.dumps(listing).encode(), content_type="application/json")
    dl, _ = _downloader(fake_hub)

    assert not dm.download_hf(
        _hf(allow_patterns=["*.json"], cache_ref=None), allow_unpinned=True, downloader=dl
    )
    assert fake_hub.paths() == [api]
    assert not (tmp_path.parent / "outside.json").exists()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"files": _files({"../escape.json": "a" * 64})}, "plain repository path"),
        ({"files": _files({"tokenizer.json": "abc"})}, "64 hex"),
        ({"files": _files({"tokenizer.json": "a" * 64})}, "no hash for config.json"),
        (
            {
                "files": _files(
                    {"tokenizer.json": "a" * 64, "config.json": "a" * 64, "model.bin": "b" * 64}
                )
            },
            "not selected",
        ),
        ({"files": ["tokenizer.json"]}, "exactly `path` and `sha256`"),
        ({"files": {"tokenizer.json": "a" * 64, "config.json": "a" * 64}}, "must be a list"),
        (
            {"files": [{"path": "config.json", "sha256": "a" * 64, "size": 1}]},
            "exactly `path` and `sha256`",
        ),
        (
            {
                "files": _files({"tokenizer.json": "a" * 64, "config.json": "a" * 64})
                + _files({"config.json": "b" * 64})
            },
            "listed twice",
        ),
        ({"revision": "main", "cache_ref": None}, "40-character commit"),
        ({"repo_id": "../example"}, "namespace/name"),
        ({"allow_patterns": ["../x.json"]}, "plain repository path"),
    ],
)
def test_snapshot_pins_are_validated(overrides, message):
    with pytest.raises(dm.ModelConfigError, match=message):
        _hf(**overrides)


def test_files_apply_to_hf_entries_only():
    with pytest.raises(dm.ModelConfigError, match="hf entries only"):
        dm.parse_entry(_entry(files=_files({"tiny.gguf": PAYLOAD_SHA})), ROOT)
    with pytest.raises(dm.ModelConfigError, match="filename"):
        dm.parse_entry(_entry(filename="../tiny.gguf"), ROOT)


# ---------------------------------------------------------------------------
# --write-hashes: a reviewed copy of models.yaml with the observed hashes
# ---------------------------------------------------------------------------

INVENTORY = f"""\
# Model inventory (a comment that must survive)
models:
  # The tokenizer
  - name: tok
    kind: hf
    repo_id: example/model
    revision: "{REVISION}"
    allow_patterns:
      - tokenizer.json
      - config.json
    sha256: null
    license: MIT

  # Another snapshot that stays as it is
  - name: other
    kind: hf
    repo_id: example/other
    revision: "{REVISION}"
    sha256: null
    license: MIT

superseded:
  hf: []
"""


def test_write_hashes_pins_the_observed_files_in_a_copy(tmp_path):
    config = tmp_path / "models.yaml"
    config.write_text(INVENTORY, encoding="utf-8")
    copy = tmp_path / "models.pinned.yaml"

    dm.write_hashes_copy(config, {"tok": _pins()}, copy)

    assert config.read_text(encoding="utf-8") == INVENTORY, "the original is untouched"
    text = copy.read_text(encoding="utf-8")
    assert "# Model inventory (a comment that must survive)" in text
    assert "  # Another snapshot that stays as it is" in text
    entries = {e.name: e for e in dm.load_entries(copy, ROOT)}
    assert entries["tok"].file_pins == _pins()
    assert entries["other"].files == ()
    assert text.index("files:") > text.index("sha256: null")
    assert text.index("files:") < text.index("license: MIT")


def test_write_hashes_replaces_an_earlier_files_block(tmp_path):
    config = tmp_path / "models.yaml"
    config.write_text(INVENTORY, encoding="utf-8")
    first = tmp_path / "first.yaml"
    dm.write_hashes_copy(config, {"tok": _pins(tokenizer=b"old")}, first)
    second = tmp_path / "second.yaml"

    dm.write_hashes_copy(first, {"tok": _pins()}, second)

    assert second.read_text(encoding="utf-8").count("files:") == 1
    assert {e.name: e for e in dm.load_entries(second, ROOT)}["tok"].file_pins == _pins()


def test_write_hashes_never_overwrites_the_inventory_itself(tmp_path):
    config = tmp_path / "models.yaml"
    config.write_text(INVENTORY, encoding="utf-8")
    with pytest.raises(dm.ModelConfigError, match="copy"):
        dm.write_hashes_copy(config, {"tok": _pins()}, config)


def test_compute_writes_hashes_from_the_local_cache_without_a_network(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    config = tmp_path / "models.yaml"
    config.write_text(INVENTORY, encoding="utf-8")
    snapshot = tmp_path / "hub" / "models--example--model" / "snapshots" / REVISION
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer.json").write_bytes(TOKENIZER)
    (snapshot / "config.json").write_bytes(CONFIG)
    copy = tmp_path / "copy.yaml"

    args = ["compute", "--config", str(config), "--only", "tok", "--write-hashes", str(copy)]
    assert dm.main(args) == 0

    assert {e.name: e for e in dm.load_entries(copy, ROOT)}["tok"].file_pins == _pins()


# ---------------------------------------------------------------------------
# Security review follow-ups
# ---------------------------------------------------------------------------


def test_an_unpinned_snapshot_is_refused_without_the_flag(tmp_path, monkeypatch, fake_hub, capsys):
    """M1: snapshots fail closed like GGUF files."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_snapshot(fake_hub)
    dl, _ = _downloader(fake_hub)

    assert dm.cmd_download([_hf()], accepted=[], allow_unpinned=False, downloader=dl) == 1
    assert "REFUSED, no `files:` hashes" in capsys.readouterr().err
    assert fake_hub.requests == []
    assert not _snapshot(tmp_path).exists()


def test_verify_fails_for_an_unpinned_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    entry = _hf()
    snapshot = _snapshot(tmp_path)
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer.json").write_bytes(TOKENIZER)
    (snapshot / "config.json").write_bytes(CONFIG)
    dm.record_cache_ref(entry)

    assert dm.cmd_verify([entry]) == 1


def test_setup_passes_allow_unpinned_only_when_the_user_does():
    lines = (TOOLS_DIR / "setup.py").read_text(encoding="utf-8").splitlines()
    appends = [n for n, line in enumerate(lines) if 'extra.append("--allow-unpinned")' in line]
    assert appends, "setup forwards the user's flag"
    assert all(lines[n - 1].strip() == "if self.args.allow_unpinned:" for n in appends)
    assert "--allow-unpinned" not in " ".join(
        line for line in lines if "extra +=" in line or "extra = [" in line
    )


def test_every_committed_snapshot_pins_every_file():
    for entry in _committed().values():
        if entry.kind != "hf":
            continue
        assert entry.files, f"{entry.name}: pin `files:` (download-models.py pin)"
        plain = {p for p in entry.allow_patterns if dm.is_plain_pattern(p)}
        assert plain == set(entry.file_pins), entry.name


def test_the_full_bge_m3_snapshot_skips_onnx_and_the_flag_embedding_heads():
    entry = _committed()["bge-m3"]
    assert entry.allow_patterns, "no longer the whole repository"
    assert not any(p.startswith("onnx") or p.endswith(".pt") for p in entry.allow_patterns)
    assert "modules.json" in entry.allow_patterns, "sentence-transformers needs its modules"
    tokenizer = _committed()["bge-m3-tokenizer"]
    for path, digest in tokenizer.files:
        assert entry.file_pins[path] == digest, "the same revision has the same files"


def _listing(*files):
    return {
        "sha": REVISION,
        "siblings": [
            {"rfilename": path, "size": size, **({"lfs": {"sha256": lfs}} if lfs else {})}
            for path, size, lfs in files
        ],
    }


WEIGHTS_SHA = "ab" * 32


def test_pin_takes_lfs_hashes_from_the_listing_and_downloads_only_small_git_files(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    api = f"/api/models/example/model/revision/{REVISION}?blobs=true"
    listing = _listing(
        ("config.json", len(CONFIG), None),
        ("model.safetensors", 10**9, WEIGHTS_SHA),
        ("onnx/model.onnx", 10**9, "cd" * 32),
    )
    fake_hub.serve(api, json.dumps(listing).encode(), content_type="application/json")
    fake_hub.serve(f"/example/model/resolve/{REVISION}/config.json", CONFIG)
    entry = _hf(allow_patterns=["config.json", "model.safetensors"], cache_ref=None)
    dl, _ = _downloader(fake_hub)

    pins = dm.pin_from_listing(dl, entry, tmp_path / "scratch")

    assert pins == {
        "config.json": hashlib.sha256(CONFIG).hexdigest(),
        "model.safetensors": WEIGHTS_SHA,
    }
    assert fake_hub.paths() == [api, f"/example/model/resolve/{REVISION}/config.json"]
    assert not (tmp_path / "hub").exists(), "pinning never fills the cache"
    assert list((tmp_path / "scratch").iterdir()) == []


def test_pin_refuses_a_large_file_stored_in_git(tmp_path, fake_hub):
    api = f"/api/models/example/model/revision/{REVISION}?blobs=true"
    listing = _listing(("config.json", 50 * 1024**2, None))
    fake_hub.serve(api, json.dumps(listing).encode(), content_type="application/json")
    dl, _ = _downloader(fake_hub)

    with pytest.raises(dm.DownloadError, match="stored in Git"):
        dm.pin_from_listing(dl, _hf(allow_patterns=["config.json"]), tmp_path)
    assert fake_hub.paths() == [api]


def test_write_hashes_after_a_download_must_agree_with_the_listed_lfs_hash(tmp_path, fake_hub):
    api = f"/api/models/example/model/revision/{REVISION}?blobs=true"
    listing = _listing(("tokenizer.json", len(TOKENIZER), "ef" * 32), ("config.json", 1, None))
    fake_hub.serve(api, json.dumps(listing).encode(), content_type="application/json")
    dl, _ = _downloader(fake_hub)
    observed = {"tok": _pins()}

    problems = dm.confirm_with_listing(dl, [_hf()], observed)

    assert len(problems) == 1
    assert "tokenizer.json" in problems[0]


@pytest.mark.parametrize(
    "url",
    ["https://[::1/x", "https://huggingface.co:99999/x", "https://huggingface.co:port/x"],
)
def test_a_malformed_url_is_refused_not_raised(url):
    """S2: urlsplit and port errors become HostRefused."""
    with pytest.raises(dm.HostRefused):
        dm.NetworkPolicy().check(url)
    assert not dm.NetworkPolicy().sends_token(url)


def test_a_url_http_client_rejects_is_a_permanent_error(tmp_path, fake_hub):
    dl, sleeps = _downloader(fake_hub)
    with pytest.raises(dm.DownloadError) as caught:
        dl.open(fake_hub.url("/bad\x01path"), {})
    assert not isinstance(caught.value, dm.TransientError)
    assert sleeps == []


@pytest.mark.parametrize("ref", ["../main", "main/../x", "refs/main", "main branch", "ma\nin"])
def test_cache_ref_must_be_a_plain_branch_name(ref):
    """S3."""
    with pytest.raises(dm.ModelConfigError, match="cache_ref"):
        _hf(cache_ref=ref)


@pytest.mark.parametrize(
    "path",
    [
        "con",
        "NUL.txt",
        "sub/com1.json",
        "lpt9",
        "aux.tar.gz",
        "Prn",
        "name.",
        "folder /x.json",
        "a\x7fb.json",
        "a\x85b.json",
        "file‮gnp.json",
        "a‎b.json",
        "é.json",
    ],
)
def test_repository_paths_that_misbehave_on_some_os_are_refused(path):
    """S4: Windows device names, trailing dots and spaces, C1 and bidi controls, non-NFC."""
    with pytest.raises(ValueError):  # noqa: PT011 - one message per rule
        dm.safe_repo_path(path)


@pytest.mark.parametrize(
    "path", ["conf.json", "console.json", "com10.json", "1_Pooling/config.json", "é.json"]
)
def test_ordinary_repository_paths_are_accepted(path):
    assert dm.safe_repo_path(path) == path


def test_no_proxy_bypasses_the_proxy_settings(tmp_path, fake_hub, monkeypatch):
    """S5: proxies=None reads the environment; {} (--no-proxy) connects directly."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.10:3128")
    monkeypatch.setenv("http_proxy", "http://192.0.2.10:3128")
    entry = _gguf(tmp_path)
    fake_hub.serve(GGUF_PATH, PAYLOAD)
    proxied, _ = _downloader(fake_hub, retries=1)
    proxied.proxies = None

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=proxied)
    assert fake_hub.requests == [], "the request went to the (blocked) proxy"

    direct, _ = _downloader(fake_hub)
    assert dm.download_gguf(entry, allow_unpinned=False, downloader=direct)


def test_the_no_proxy_flag_reaches_the_downloader(tmp_path, monkeypatch):
    built = []
    real = dm.Downloader

    def recording(**kwargs):
        built.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(dm, "Downloader", recording)
    config = _inventory(tmp_path)
    dm.main(["compute", "--config", str(config), "--no-proxy"])
    dm.main(["compute", "--config", str(config)])
    assert [kwargs["proxies"] for kwargs in built] == [{}, None]


@posix_only
def test_a_fifo_planted_as_the_part_is_not_opened(tmp_path, fake_hub):
    """N1: opening a FIFO for writing would block; lstat refuses it first."""
    entry = _interrupted(tmp_path, fake_hub)
    _part(entry).unlink()
    os.mkfifo(_part(entry))
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "Range" not in fake_hub.requests[0].headers
    assert entry.target_path.read_bytes() == BIG


def test_a_windows_reparse_point_is_not_a_plain_file():
    """V1: on Windows lstat reports links and junctions with FILE_ATTRIBUTE_REPARSE_POINT."""
    import stat as stat_module
    import types

    regular = types.SimpleNamespace(st_mode=stat_module.S_IFREG | 0o600, st_file_attributes=0)
    reparse = types.SimpleNamespace(
        st_mode=stat_module.S_IFREG | 0o600,
        st_file_attributes=stat_module.FILE_ATTRIBUTE_REPARSE_POINT,
    )
    assert dm._plain_file(regular)
    assert not dm._plain_file(reparse)


def test_a_part_whose_file_id_is_unknown_is_not_resumed(tmp_path, fake_hub, monkeypatch):
    """V1: without a file id (st_ino 0) the identity cannot be checked, so no resume."""
    entry = _interrupted(tmp_path, fake_hub)
    real_lstat = dm.os.lstat

    def no_file_id(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if str(path) == str(_part(entry)):
            values = list(info)
            values[1] = 0  # st_ino
            return os.stat_result(values)
        return info

    monkeypatch.setattr(dm.os, "lstat", no_file_id)
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "Range" not in fake_hub.requests[0].headers


def test_a_file_larger_than_its_size_is_stopped_and_deleted(tmp_path, fake_hub, capsys):
    """N3: models.yaml `size` caps the download, with a Content-Length."""
    entry = _gguf(tmp_path, sha256=BIG_SHA, size=1000)
    fake_hub.serve(GGUF_PATH, BIG)
    dl, sleeps = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "more than the 1000 expected" in capsys.readouterr().err
    assert not _part(entry).exists()
    assert sleeps == []


def test_a_body_without_length_is_capped_too(tmp_path, fake_hub, capsys):
    """N3: and without a Content-Length, while it streams."""
    entry = _gguf(tmp_path, sha256=BIG_SHA, size=1000)
    fake_hub.serve(GGUF_PATH, BIG, no_length=True)
    dl, _ = _downloader(fake_hub)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert "larger than the 1000 bytes expected" in capsys.readouterr().err
    assert not _part(entry).exists()


@posix_only
def test_compute_does_not_follow_a_link_out_of_the_cache(tmp_path, monkeypatch, capsys):
    """N5: a snapshot link to another file on the machine is never hashed or pinned."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    secret = tmp_path / "secret.txt"
    secret.write_text("not a model", encoding="utf-8")
    snapshot = tmp_path / "hub" / "models--example--model" / "snapshots" / REVISION
    snapshot.mkdir(parents=True)
    (snapshot / "tokenizer.json").write_bytes(TOKENIZER)
    (snapshot / "config.json").symlink_to(secret)
    observed: dict[str, dict[str, str]] = {}

    dm.cmd_compute([_hf()], observed)

    assert observed == {"tok": {"tokenizer.json": hashlib.sha256(TOKENIZER).hexdigest()}}
    assert "config.json: MISSING" in capsys.readouterr().err


def test_tools_tests_cannot_reach_the_internet():
    """N7: the autouse fixture in conftest.py blocks every non-loopback connection."""
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(OSError, match="must not connect"),
    ):
        sock.connect(("192.0.2.1", 443))


def _windows_like(monkeypatch):
    """What Windows does differently: identity from lstat, no O_NONBLOCK, files not pipes.

    fstat reports no file id and no attributes (as a Windows handle may), and set_blocking
    fails with WinError 87 on a file, as it does on Windows since Python 3.12.
    """
    real_fstat = os.fstat

    def handle_fstat(fd):
        info = real_fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return info
        values = list(info)
        values[1] = 0  # st_ino
        return os.stat_result(values)

    def file_set_blocking(_fd, _blocking):
        raise OSError(22, "[WinError 87] The parameter is incorrect")

    monkeypatch.setattr(dm, "IS_WINDOWS", True)
    monkeypatch.setattr(dm.os, "fstat", handle_fstat)
    monkeypatch.delattr(dm.os, "O_NONBLOCK", raising=False)
    monkeypatch.setattr(dm.os, "set_blocking", file_set_blocking)


def test_a_download_resumes_with_windows_file_semantics(tmp_path, fake_hub, monkeypatch):
    """V1 on Windows: the identity comes from lstat while the file is open, not from fstat."""
    _windows_like(monkeypatch)
    entry = _interrupted(tmp_path, fake_hub)
    record = json.loads(dm.state_path(_part(entry)).read_text(encoding="utf-8"))
    assert record["ino"] == os.lstat(_part(entry)).st_ino != 0
    fake_hub.serve(GGUF_PATH, BIG)
    dl, _ = _downloader(fake_hub)

    assert dm.download_gguf(entry, allow_unpinned=False, downloader=dl)
    assert [seen.headers.get("Range") for seen in fake_hub.requests] == ["bytes=5000-"]
    assert entry.target_path.read_bytes() == BIG


def test_a_stat_without_windows_attributes_counts_as_plain():
    """A stat_result built from ten fields has st_file_attributes None on Windows."""
    info = os.stat_result((stat.S_IFREG | 0o600, 1, 1, 1, 0, 0, 5, 0, 0, 0))
    assert dm._plain_file(info)


def test_written_pins_never_put_a_file_name_and_its_hash_on_one_line(tmp_path):
    """Secret scanners (gitleaks generic-api-key) flag `tokenizer.json: <hex>` as a token."""
    config = tmp_path / "models.yaml"
    config.write_text(INVENTORY, encoding="utf-8")
    copy = tmp_path / "copy.yaml"
    dm.write_hashes_copy(config, {"tok": _pins()}, copy)

    for text in (copy.read_text(encoding="utf-8"), (TOOLS_DIR / "models.yaml").read_text("utf-8")):
        for line in text.splitlines():
            if re.search(r"[0-9a-f]{64}", line):
                assert re.match(r"^\s*(-\s+)?sha256: \"[0-9a-f]{64}\"$", line), line


# ---------------------------------------------------------------------------
# Free disk space before the download (#279)
# ---------------------------------------------------------------------------


def _usage(free):
    return lambda _path: type("Usage", (), {"total": free * 2, "used": free, "free": free})()


def test_a_download_that_does_not_fit_stops_before_anything_is_fetched(
    tmp_path, monkeypatch, capsys
):
    entry = _gguf(tmp_path, size=5_000_000_000)

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("nothing may be downloaded without the space for it")

    monkeypatch.setattr(dm, "download_gguf", must_not_run)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(1_000_000_000))
    rc = dm.cmd_download([entry], accepted=[], allow_unpinned=False)

    assert rc == 2
    err = capsys.readouterr().err
    assert "not enough free disk space" in err
    assert "5.0 GB" in err
    assert "1.0 GB is free" in err


def test_space_problems_names_the_folder_and_both_figures(tmp_path, monkeypatch):
    entry = _gguf(tmp_path, size=5_000_000_000)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(1_000_000_000))

    [shortfall] = dm.space_shortfalls([entry])

    assert dm.space_problems([entry]) == [f"{shortfall[0]}: the models need 5.0 GB, 1.0 GB is free"]


def test_the_space_check_counts_only_what_is_still_missing(tmp_path, monkeypatch):
    present = _gguf(
        tmp_path,
        name="present",
        target_path="models/present.gguf",
        size=8,
        sha256=hashlib.sha256(b"12345678").hexdigest(),
    )
    present.target_path.parent.mkdir(parents=True)
    present.target_path.write_bytes(b"12345678")
    resumed = _gguf(tmp_path, name="resumed", target_path="models/resumed.gguf", size=100)
    _part(resumed).write_bytes(b"x" * 60)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(40))

    assert dm.space_problems([present, resumed]) == []

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(39))
    assert len(dm.space_problems([present, resumed])) == 1


def test_the_space_check_skips_entries_without_a_size(tmp_path, monkeypatch):
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(0))

    assert dm.space_problems([_gguf(tmp_path)]) == []


def test_the_space_check_counts_a_pinned_file_that_passes_its_hash_as_present(
    tmp_path, monkeypatch
):
    entry = _gguf(tmp_path, size=len(PAYLOAD))
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(PAYLOAD)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(0))

    assert dm.space_problems([entry]) == []


def test_the_space_check_counts_a_file_of_the_right_size_with_another_hash_in_full(
    tmp_path, monkeypatch
):
    """#405: the download fetches it again, and keeps the old file until the new one verifies."""
    entry = _gguf(tmp_path, size=len(PAYLOAD))
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"y" * len(PAYLOAD))
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(len(PAYLOAD)))
    assert dm.space_problems([entry]) == []

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(len(PAYLOAD) - 1))
    assert len(dm.space_problems([entry])) == 1


def test_the_space_check_does_not_count_a_part_file_twice_for_a_wrong_hash_file(
    tmp_path, monkeypatch
):
    entry = _gguf(tmp_path, size=100)
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"y" * 100)
    _part(entry).write_bytes(b"z" * 60)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(40))

    assert dm.space_problems([entry]) == []


def test_the_space_check_does_not_hash_a_file_of_another_size(tmp_path, monkeypatch):
    entry = _gguf(tmp_path, size=100)
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"y" * 30)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(100))
    monkeypatch.setattr(dm, "sha256_of", lambda _path: pytest.fail("a file of another size"))

    assert dm.space_problems([entry]) == []


def test_the_space_check_leaves_out_an_entry_the_download_refuses_for_lack_of_a_pin(
    tmp_path, monkeypatch
):
    entry = _gguf(tmp_path, size=5_000_000_000, sha256=None)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(1))

    assert len(dm.space_problems([entry])) == 1, "counted when unpinned entries are allowed"
    assert dm.space_problems([entry], allow_unpinned=False) == []


@pytest.mark.parametrize(("pin", "on_disk"), [(None, 100), (PAYLOAD_SHA, 30)])
def test_the_space_check_counts_an_unpinned_or_wrong_size_file_in_full(
    tmp_path, monkeypatch, pin, on_disk
):
    entry = _gguf(tmp_path, size=100, sha256=pin)
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"x" * on_disk)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(100))
    assert dm.space_problems([entry]) == []

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(99))
    assert len(dm.space_problems([entry])) == 1


def test_an_existing_file_survives_a_failed_fetch(tmp_path, monkeypatch):
    entry = _gguf(tmp_path, size=len(PAYLOAD))
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"x" * len(PAYLOAD))
    monkeypatch.setattr(dm, "fetch_verified", lambda *_args, **_kwargs: None)

    assert not dm.download_gguf(entry, allow_unpinned=False, downloader=dm.Downloader())
    assert entry.target_path.read_bytes() == b"x" * len(PAYLOAD)


# ---------------------------------------------------------------------------
# Free disk space: Hugging Face snapshots and files fetched again (#405)
# ---------------------------------------------------------------------------

TOKENIZER_SHA = hashlib.sha256(TOKENIZER).hexdigest()
CONFIG_SHA = hashlib.sha256(CONFIG).hexdigest()
LISTING_PATH = f"/api/models/example/model/revision/{REVISION}?blobs=true"


def _serve_listing(hub, sizes):
    """The Hub's file listing, with these (name, size) pairs."""
    listing = _listing(*((name, size, None) for name, size in sizes))
    hub.serve(LISTING_PATH, json.dumps(listing).encode(), content_type="application/json")


def _pinned_hf(**overrides):
    files = [("tokenizer.json", TOKENIZER_SHA), ("config.json", CONFIG_SHA)]
    return _hf(**{"files": [{"path": p, "sha256": d} for p, d in files], **overrides})


def _cache_file(tmp_path, path, content):
    target = _snapshot(tmp_path) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return target


def test_the_space_check_counts_the_files_of_a_snapshot_from_its_listing(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", 600), ("config.json", 400), ("other.bin", 10**9)])
    dl, _ = _downloader(fake_hub)
    entry = _pinned_hf()

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(1000))
    assert dm.space_problems([entry], dl) == []

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(999))
    [shortfall] = dm.space_shortfalls([entry], dl)
    assert shortfall[1:] == (1000, 999)
    assert fake_hub.paths() == [LISTING_PATH, LISTING_PATH], "listing only, never a file"


def test_the_space_check_skips_snapshot_files_that_pass_their_pin(tmp_path, monkeypatch, fake_hub):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", len(TOKENIZER)), ("config.json", 400)])
    _cache_file(tmp_path, "tokenizer.json", TOKENIZER)
    dl, _ = _downloader(fake_hub)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(400))

    assert dm.space_problems([_pinned_hf()], dl) == []

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(399))
    assert len(dm.space_problems([_pinned_hf()], dl)) == 1


def test_the_space_check_counts_a_cached_file_that_fails_its_pin_in_full(
    tmp_path, monkeypatch, fake_hub
):
    """#405: the download hashes the cached file, finds another hash, and fetches it again."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", len(TOKENIZER)), ("config.json", len(CONFIG))])
    _cache_file(tmp_path, "tokenizer.json", b"X" * len(TOKENIZER))  # right size, wrong hash
    _cache_file(tmp_path, "config.json", CONFIG)
    dl, _ = _downloader(fake_hub)

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(len(TOKENIZER)))
    assert dm.space_problems([_pinned_hf()], dl) == []
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(len(TOKENIZER) - 1))
    assert len(dm.space_problems([_pinned_hf()], dl)) == 1


def test_the_space_check_does_not_count_a_snapshot_part_file_twice(tmp_path, monkeypatch, fake_hub):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", 600), ("config.json", 400)])
    entry = _pinned_hf()
    part = dm.hf_part_path(entry, "tokenizer.json")
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x" * 500)
    dl, _ = _downloader(fake_hub)

    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(500))
    assert dm.space_problems([entry], dl) == []
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(499))
    assert len(dm.space_problems([entry], dl)) == 1


def test_the_space_check_counts_an_unpinned_snapshot_only_where_files_are_missing(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", 600), ("config.json", 400)])
    _cache_file(tmp_path, "config.json", b"any content: nothing is pinned")
    dl, _ = _downloader(fake_hub)
    entry = _hf()
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(600))

    assert dm.space_problems([entry], dl) == []
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(599))
    assert len(dm.space_problems([entry], dl)) == 1


def test_the_space_check_leaves_out_a_snapshot_the_download_refuses(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    dl, _ = _downloader(fake_hub)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(0))

    assert dm.space_problems([_hf()], dl, allow_unpinned=False) == []
    assert fake_hub.paths() == [], "no request for an entry that writes nothing"


def test_the_space_check_leaves_the_failure_of_an_unreadable_listing_to_the_download(
    tmp_path, monkeypatch, fake_hub
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    fake_hub.serve(LISTING_PATH, b"not json", content_type="application/json")
    dl, _ = _downloader(fake_hub)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(0))

    assert dm.space_problems([_pinned_hf()], dl) == []


def test_a_snapshot_that_does_not_fit_stops_the_download_before_a_file_is_fetched(
    tmp_path, monkeypatch, fake_hub, capsys
):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    _serve_listing(fake_hub, [("tokenizer.json", 600), ("config.json", 400)])
    _serve_snapshot(fake_hub)
    dl, _ = _downloader(fake_hub)
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(10))

    rc = dm.cmd_download([_pinned_hf()], accepted=[], allow_unpinned=False, downloader=dl)

    assert rc == 2
    assert "not enough free disk space" in capsys.readouterr().err
    assert fake_hub.paths() == [LISTING_PATH], "the listing, and no file"
    assert not _snapshot(tmp_path).exists()


def test_the_download_counts_a_gguf_of_the_right_size_with_another_hash(
    tmp_path, monkeypatch, capsys
):
    entry = _gguf(tmp_path, size=len(PAYLOAD))
    entry.target_path.parent.mkdir(parents=True)
    entry.target_path.write_bytes(b"y" * len(PAYLOAD))
    monkeypatch.setattr(dm.shutil, "disk_usage", _usage(len(PAYLOAD) - 1))
    monkeypatch.setattr(dm, "download_gguf", lambda *_a, **_k: pytest.fail("no room"))

    assert dm.cmd_download([entry], accepted=[], allow_unpinned=False) == 2
    assert "not enough free disk space" in capsys.readouterr().err
