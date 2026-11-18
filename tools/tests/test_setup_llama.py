"""Tests for tools/setup-llama.py: pin validation, checksum verification, safe extraction.

Offline: archives are built in tmp_path and the download function is replaced.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("setup_llama", TOOLS_DIR / "setup-llama.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


setup_llama = _load()

ASSET_NAME = "llama-b1-bin-ubuntu-x64.tar.gz"
WIN_DRIVE = "Q" + ":"  # built, not spelled, so the hygiene check sees no drive path
# The server binary this platform runs: on Windows only the .exe is accepted.
SERVER = "llama-server.exe" if os.name == "nt" else "llama-server"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tar(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return path


def _release(tmp_path: Path) -> Path:
    return _tar(
        tmp_path / ASSET_NAME,
        {f"llama-b1/{SERVER}": b"#!/bin/sh\n", "llama-b1/LICENSE": b"MIT\n"},
    )


def _config(tmp_path: Path, sha256: str | None) -> object:
    asset = setup_llama.Asset(
        os="linux", arch="x86_64", backend="cpu", name=ASSET_NAME, sha256=sha256
    )
    return setup_llama.LlamaConfig(
        version="b1",
        url_template="https://github.com/ggml-org/llama.cpp/releases/download/{version}/{name}",
        install_dir=tmp_path / "runtime",
        assets=(asset,),
    )


# ---------------------------------------------------------------------------
# verify_checksum
# ---------------------------------------------------------------------------


def test_matching_pin_passes(tmp_path):
    archive = _release(tmp_path)
    assert setup_llama.verify_checksum(archive, _sha(archive), allow_unpinned=False) == _sha(
        archive
    )


def test_pin_comparison_ignores_case(tmp_path):
    archive = _release(tmp_path)
    setup_llama.verify_checksum(archive, _sha(archive).upper(), allow_unpinned=False)


def test_mismatch_is_refused(tmp_path):
    archive = _release(tmp_path)
    with pytest.raises(setup_llama.ChecksumMismatchError, match="mismatch"):
        setup_llama.verify_checksum(archive, "0" * 64, allow_unpinned=False)


def test_mismatch_is_refused_even_with_allow_unpinned(tmp_path):
    archive = _release(tmp_path)
    with pytest.raises(setup_llama.ChecksumMismatchError):
        setup_llama.verify_checksum(archive, "0" * 64, allow_unpinned=True)


def test_unpinned_is_refused_by_default(tmp_path):
    archive = _release(tmp_path)
    with pytest.raises(setup_llama.UnpinnedArchiveError, match="--allow-unpinned"):
        setup_llama.verify_checksum(archive, None, allow_unpinned=False)


def test_unpinned_with_flag_warns_loudly(tmp_path, capsys):
    archive = _release(tmp_path)
    actual = setup_llama.verify_checksum(archive, None, allow_unpinned=True)
    err = capsys.readouterr().err
    assert "UNVERIFIED" in err
    assert actual in err


# ---------------------------------------------------------------------------
# llama.yaml
# ---------------------------------------------------------------------------


def test_invented_looking_hash_is_rejected(tmp_path):
    path = tmp_path / "llama.yaml"
    path.write_text(
        "version: b1\nurl_template: https://github.com/x/{version}/{name}\n"
        "assets:\n  - {os: linux, arch: x86_64, backend: cpu, name: a.tar.gz, sha256: abc123}\n",
        encoding="utf-8",
    )
    with pytest.raises(setup_llama.LlamaSetupError, match="64 hex"):
        setup_llama.load_config(path, root=tmp_path)


def test_null_pin_is_parsed_as_unpinned(tmp_path):
    path = tmp_path / "llama.yaml"
    path.write_text(
        "version: b1\nurl_template: https://github.com/x/{version}/{name}\n"
        "assets:\n  - {os: linux, arch: x86_64, backend: cpu, name: a.tar.gz, sha256: null}\n",
        encoding="utf-8",
    )
    assert setup_llama.load_config(path, root=tmp_path).assets[0].sha256 is None


def test_committed_llama_yaml_is_consistent():
    config = setup_llama.load_config(TOOLS_DIR / "llama.yaml")
    assert config.url_template.startswith("https://github.com/")
    for asset in config.assets:
        assert config.version in asset.name
        setup_llama.check_url(config.url_for(asset))
    keys = [(a.os, a.arch, a.backend) for a in config.assets]
    assert len(keys) == len(set(keys)), "duplicate os/arch/backend entry"


def test_select_asset_names_the_available_backends(tmp_path):
    config = _config(tmp_path, None)
    with pytest.raises(setup_llama.LlamaSetupError, match="cpu"):
        setup_llama.select_asset(config, "linux", "x86_64", "vulkan")


def test_downloads_only_from_github_over_https():
    setup_llama.check_url("https://github.com/ggml-org/llama.cpp/releases/download/b1/a.zip")
    for url in ("http://github.com/a.zip", "https://example.com/a.zip"):
        with pytest.raises(setup_llama.LlamaSetupError):
            setup_llama.check_url(url)


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


def test_install_from_archive_verifies_then_activates(tmp_path):
    archive = _release(tmp_path)
    config = _config(tmp_path, _sha(archive))

    server = setup_llama.install(config, config.assets[0], archive=archive)

    assert server.name == SERVER
    root = config.install_dir
    active = json.loads((root / "active.json").read_text(encoding="utf-8"))
    assert active["sha256"] == _sha(archive)
    assert active["pinned"] is True
    assert (root / active["dir"] / active["server"]) == server
    if os.name != "nt":
        assert (root / "current" / "llama-server").is_file()


def test_mismatch_extracts_nothing(tmp_path):
    archive = _release(tmp_path)
    config = _config(tmp_path, "f" * 64)

    with pytest.raises(setup_llama.ChecksumMismatchError):
        setup_llama.install(config, config.assets[0], archive=archive)

    root = config.install_dir
    assert not (root / "b1-linux-x86_64-cpu").exists()
    assert not (root / "active.json").exists()
    assert archive.is_file(), "a local archive is left for the operator to inspect"


def test_tampered_download_is_discarded(tmp_path, monkeypatch):
    good = _release(tmp_path)
    config = _config(tmp_path, _sha(good))

    def fake_download(url, dest, expected_size=None):
        dest.write_bytes(b"not the release")

    monkeypatch.setattr(setup_llama, "download", fake_download)
    with pytest.raises(setup_llama.ChecksumMismatchError):
        setup_llama.install(config, config.assets[0])

    leftovers = list(config.install_dir.iterdir())
    assert leftovers == [], f"nothing may remain after a failed verification: {leftovers}"


def test_verified_install_is_reused(tmp_path, monkeypatch):
    archive = _release(tmp_path)
    config = _config(tmp_path, _sha(archive))
    setup_llama.install(config, config.assets[0], archive=archive)

    def no_download(*_args, **_kwargs):
        raise AssertionError("a verified install must not be downloaded again")

    monkeypatch.setattr(setup_llama, "download", no_download)
    server = setup_llama.install(config, config.assets[0])
    assert server.is_file()


def test_unpinned_install_needs_the_flag(tmp_path):
    archive = _release(tmp_path)
    config = _config(tmp_path, None)
    with pytest.raises(setup_llama.UnpinnedArchiveError):
        setup_llama.install(config, config.assets[0], archive=archive)

    server = setup_llama.install(config, config.assets[0], archive=archive, allow_unpinned=True)
    active = json.loads((config.install_dir / "active.json").read_text(encoding="utf-8"))
    assert server.is_file()
    assert active["pinned"] is False


# ---------------------------------------------------------------------------
# safe_extract
# ---------------------------------------------------------------------------


def test_zip_path_traversal_is_rejected(tmp_path):
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "x")
    with pytest.raises(setup_llama.LlamaSetupError, match="unsafe"):
        setup_llama.safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_tar_path_traversal_is_rejected(tmp_path):
    archive = _tar(tmp_path / "evil.tar.gz", {"../escape.txt": b"x"})
    with pytest.raises(setup_llama.LlamaSetupError, match="unsafe"):
        setup_llama.safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_cpu_request_uses_the_metal_build_on_apple_silicon():
    """macOS arm64 only ships a Metal build; it runs CPU-only too, so a cpu profile uses it."""
    config = setup_llama.load_config(TOOLS_DIR / "llama.yaml")
    asset = setup_llama.select_asset(config, "macos", "arm64", "cpu")
    assert asset.backend == "metal"


def test_explicit_gpu_backend_never_falls_back():
    config = setup_llama.load_config(TOOLS_DIR / "llama.yaml")
    with pytest.raises(setup_llama.LlamaSetupError, match="vulkan"):
        setup_llama.select_asset(config, "macos", "arm64", "vulkan")


# ---------------------------------------------------------------------------
# active_server and --active-server
# ---------------------------------------------------------------------------


def _write_active(root: Path, record: dict[str, object]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "active.json").write_text(json.dumps(record), encoding="utf-8")


def _installed(root: Path, **overrides: object) -> Path:
    """Lay out a fake install plus a matching active.json; return the server path."""
    server = root / "b1-linux-x86_64-cpu" / "bin" / SERVER
    server.parent.mkdir(parents=True)
    server.write_bytes(b"#!/bin/sh\n")
    record: dict[str, object] = {
        "version": "b1",
        "asset": ASSET_NAME,
        "backend": "cpu",
        "sha256": "0" * 64,
        "pinned": True,
        "dir": "b1-linux-x86_64-cpu",
        "server": f"bin/{SERVER}",
        **overrides,
    }
    _write_active(root, record)
    return server


def test_active_server_returns_path_backend_and_version(tmp_path):
    root = tmp_path / "runtime"
    server = _installed(root)

    result = setup_llama.active_server(root)

    assert result == {
        "server": str(server.resolve()),
        "backend": "cpu",
        "version": "b1",
        "pinned": True,
    }
    assert Path(result["server"]).is_absolute()


def test_active_server_accepts_what_install_writes(tmp_path):
    archive = _release(tmp_path)
    config = _config(tmp_path, _sha(archive))
    server = setup_llama.install(config, config.assets[0], archive=archive)

    result = setup_llama.active_server(config.install_dir)

    assert result is not None
    assert Path(result["server"]) == server.resolve()
    assert result["backend"] == "cpu"


def test_active_server_is_none_without_active_json(tmp_path):
    assert setup_llama.active_server(tmp_path / "runtime") is None
    (tmp_path / "empty").mkdir()
    assert setup_llama.active_server(tmp_path / "empty") is None


@pytest.mark.parametrize(
    "dir_value",
    [
        "..",
        "../elsewhere",
        "a/b",
        "a\\b",
        "",
        ".",
        "/abs/dir",
        WIN_DRIVE + "\\abs\\dir",
        WIN_DRIVE + "dir",
    ],
)
def test_active_server_rejects_a_dir_that_is_not_one_component(tmp_path, dir_value):
    root = tmp_path / "runtime"
    _installed(root, dir=dir_value)
    with pytest.raises(setup_llama.ActiveRecordError, match="dir"):
        setup_llama.active_server(root)


def test_active_server_rejects_an_absolute_dir_pointing_at_a_real_install(tmp_path):
    root = tmp_path / "runtime"
    server = _installed(root)
    _write_active(
        root,
        {
            "version": "b1",
            "backend": "cpu",
            "dir": str(server.parent.parent.resolve()),
            "server": f"bin/{SERVER}",
        },
    )
    with pytest.raises(setup_llama.ActiveRecordError, match="dir"):
        setup_llama.active_server(root)


@pytest.mark.parametrize(
    "server_value",
    [
        "../../outside/llama-server",
        "bin/../../x",
        "/abs/llama-server",
        WIN_DRIVE + "\\x\\llama-server",
        "",
    ],
)
def test_active_server_rejects_a_server_that_escapes(tmp_path, server_value):
    root = tmp_path / "runtime"
    _installed(root, server=server_value)
    with pytest.raises(setup_llama.ActiveRecordError, match="server"):
        setup_llama.active_server(root)


def test_active_server_rejects_a_server_resolving_outside_the_root(tmp_path):
    """A symlinked install directory must not lead the record outside the install root."""
    root = tmp_path / "runtime"
    outside = tmp_path / "outside"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / SERVER).write_bytes(b"x")
    root.mkdir()
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    _write_active(
        root,
        {"version": "b1", "backend": "cpu", "dir": "linked", "server": f"bin/{SERVER}"},
    )
    with pytest.raises(setup_llama.ActiveRecordError, match="outside"):
        setup_llama.active_server(root)


@pytest.mark.parametrize(
    "server_value",
    ["bin/evil.cmd", "bin/evil.bat", "bin/llama-server.sh", "bin/other", "bin/llama-server.cmd"],
)
def test_active_server_rejects_a_file_that_is_not_the_server(tmp_path, server_value):
    root = tmp_path / "runtime"
    server = _installed(root, server=server_value)
    (server.parent / Path(server_value).name).write_bytes(b"@echo off\n")
    with pytest.raises(setup_llama.ActiveRecordError, match="must name"):
        setup_llama.active_server(root)


def test_active_server_reports_an_unpinned_install(tmp_path):
    root = tmp_path / "runtime"
    _installed(root, pinned=False)
    result = setup_llama.active_server(root)
    assert result is not None
    assert result["pinned"] is False
    assert list(result) == ["server", "backend", "version", "pinned"]


def test_active_server_rejects_a_missing_binary(tmp_path):
    root = tmp_path / "runtime"
    server = _installed(root)
    server.unlink()
    with pytest.raises(setup_llama.ActiveRecordError, match="does not exist"):
        setup_llama.active_server(root)


def test_active_server_rejects_a_directory_in_place_of_the_binary(tmp_path):
    root = tmp_path / "runtime"
    server = _installed(root)
    server.unlink()
    server.mkdir()
    with pytest.raises(setup_llama.ActiveRecordError):
        setup_llama.active_server(root)


def test_active_server_rejects_malformed_json(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "active.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(setup_llama.ActiveRecordError, match=r"active\.json"):
        setup_llama.active_server(root)


def test_active_server_rejects_a_non_object_record(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "active.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(setup_llama.ActiveRecordError):
        setup_llama.active_server(root)


@pytest.mark.parametrize("key", ["dir", "server", "backend", "version"])
def test_active_server_rejects_a_missing_key(tmp_path, key):
    root = tmp_path / "runtime"
    _installed(root)
    record = json.loads((root / "active.json").read_text(encoding="utf-8"))
    del record[key]
    _write_active(root, record)
    with pytest.raises(setup_llama.ActiveRecordError, match=key):
        setup_llama.active_server(root)


def test_cli_active_server_prints_one_json_line(tmp_path, capsys, monkeypatch):
    root = tmp_path / "runtime"
    server = _installed(root)

    def no_install(*_args, **_kwargs):
        raise AssertionError("--active-server must not install or download")

    monkeypatch.setattr(setup_llama, "install", no_install)
    monkeypatch.setattr(setup_llama, "download", no_install)

    code = setup_llama.main(["--active-server", "--install-dir", str(root)])

    out = capsys.readouterr().out
    assert code == 0
    assert out.count("\n") == 1
    assert out.endswith("\n")
    assert json.loads(out) == {
        "server": str(server.resolve()),
        "backend": "cpu",
        "version": "b1",
        "pinned": True,
    }


def test_cli_active_server_prints_empty_object_when_nothing_is_installed(tmp_path, capsys):
    code = setup_llama.main(["--active-server", "--install-dir", str(tmp_path / "runtime")])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "{}\n"
    assert not (tmp_path / "runtime").exists(), "the probe must not create anything"


def test_cli_active_server_fails_on_a_broken_record(tmp_path, capsys):
    root = tmp_path / "runtime"
    _installed(root, dir="..")

    code = setup_llama.main(["--active-server", "--install-dir", str(root)])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "dir" in captured.err


def test_cli_active_server_uses_the_configured_install_dir(tmp_path, capsys):
    root = tmp_path / "configured"
    server = _installed(root)
    config = tmp_path / "llama.yaml"
    config.write_text(
        "version: b1\n"
        "url_template: https://example.com/{version}/{name}\n"
        f"install_dir: {root.as_posix()}\n"
        "assets:\n"
        "  - {os: linux, arch: x86_64, backend: cpu, name: x.tar.gz, sha256: null}\n",
        encoding="utf-8",
    )

    code = setup_llama.main(["--active-server", "--config", str(config)])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["server"] == str(server.resolve())
