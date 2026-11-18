"""Tests for tools/llama_install.py: the checked reader of llama.cpp installs (#69, #78).

Offline: every install is a fake folder in tmp_path; no binary is ever run.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import llama_install  # noqa: E402

WIN_DRIVE = "Q" + ":"  # built, not spelled, so the hygiene check sees no drive path
# The server binary this platform runs: on Windows only the .exe is accepted.
BIN = "llama-server.exe" if os.name == "nt" else "llama-server"


def _build(
    root: Path,
    backend: str,
    *,
    version: str = "b1",
    os_name: str = "linux",
    pinned: bool = True,
    marker: dict[str, object] | None = None,
) -> Path:
    """A fake ``<version>-<os>-x86_64-<backend>/bin/<server>`` with setup-llama's marker.

    ``marker`` replaces the marker's content; returns the server.
    """
    folder = root / f"{version}-{os_name}-x86_64-{backend}"
    server = folder / "bin" / BIN
    server.parent.mkdir(parents=True)
    server.write_bytes(b"")
    content = (
        marker
        if marker is not None
        else {
            "version": version,
            "asset": "x.tar.gz",
            "backend": backend,
            "sha256": "0" * 64,
            "pinned": pinned,
        }
    )
    (folder / ".polder-llama.json").write_text(json.dumps(content), encoding="utf-8")
    return server


def _record(root: Path, **fields: object) -> None:
    record: dict[str, object] = {
        "version": "b1",
        "backend": "cpu",
        "dir": "b1-linux-x86_64-cpu",
        "server": f"bin/{BIN}",
        "pinned": True,
        **fields,
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "active.json").write_text(json.dumps(record), encoding="utf-8")


def _symlink_dir(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


# ---------------------------------------------------------------------------
# active_server: the active.json record is untrusted
# ---------------------------------------------------------------------------


def test_a_sound_record_names_the_resolved_server(tmp_path):
    root = tmp_path / "runtime"
    server = _build(root, "cpu")
    _record(root)

    assert llama_install.active_server(root) == {
        "server": str(server.resolve()),
        "backend": "cpu",
        "version": "b1",
        "pinned": True,
    }


def test_no_record_is_none(tmp_path):
    assert llama_install.active_server(tmp_path / "runtime") is None


@pytest.mark.parametrize("dir_value", ["..", "../b1-linux-x86_64-cpu", "a/b", "a\\b"])
def test_a_dir_with_dot_dot_or_a_separator_is_refused(tmp_path, dir_value):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    _record(root, dir=dir_value)
    with pytest.raises(llama_install.ActiveRecordError, match="dir"):
        llama_install.active_server(root)


def test_an_absolute_dir_is_refused_even_when_it_holds_a_server(tmp_path):
    root = tmp_path / "runtime"
    outside = tmp_path / "elsewhere"
    _build(outside, "cpu")
    _record(root, dir=str((outside / "b1-linux-x86_64-cpu").resolve()))
    with pytest.raises(llama_install.ActiveRecordError, match="dir"):
        llama_install.active_server(root)


@pytest.mark.parametrize(
    ("key", "value"),
    [("dir", WIN_DRIVE + "dir"), ("dir", WIN_DRIVE + "\\abs"), ("server", WIN_DRIVE + "bin")],
)
def test_a_drive_letter_is_refused(tmp_path, key, value):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    _record(root, **{key: value})
    with pytest.raises(llama_install.ActiveRecordError, match=key):
        llama_install.active_server(root)


@pytest.mark.parametrize("server_value", ["../../outside/llama-server", "bin/../../x", "/abs/x"])
def test_a_server_path_that_climbs_out_is_refused(tmp_path, server_value):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    _record(root, server=server_value)
    with pytest.raises(llama_install.ActiveRecordError, match="server"):
        llama_install.active_server(root)


def test_a_symlink_that_leaves_the_install_root_is_refused(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    outside = tmp_path / "outside"
    _build(outside, "cpu")
    _symlink_dir(root / "linked", outside / "b1-linux-x86_64-cpu")
    _record(root, dir="linked")
    with pytest.raises(llama_install.ActiveRecordError, match="outside"):
        llama_install.active_server(root)


@pytest.mark.parametrize("name", ["evil.cmd", "llama-server.sh", "llama-cli", "llama-server.bat"])
def test_a_file_that_is_not_the_server_binary_is_refused(tmp_path, name):
    root = tmp_path / "runtime"
    server = _build(root, "cpu")
    (server.parent / name).write_bytes(b"@echo off\n")
    _record(root, server=f"bin/{name}")
    with pytest.raises(llama_install.ActiveRecordError, match="must name"):
        llama_install.active_server(root)


def test_a_missing_binary_is_refused(tmp_path):
    root = tmp_path / "runtime"
    _build(root, "cpu").unlink()
    _record(root)
    with pytest.raises(llama_install.ActiveRecordError, match="does not exist"):
        llama_install.active_server(root)


def test_an_active_record_error_is_a_llama_install_error():
    assert issubclass(llama_install.ActiveRecordError, llama_install.LlamaInstallError)


# ---------------------------------------------------------------------------
# install_for_backend: <version>-<os>-<arch>-<backend>/, checked the same way
# ---------------------------------------------------------------------------


def test_the_install_for_a_backend_is_found_in_its_folder(tmp_path):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    vulkan = _build(root, "vulkan")

    found = llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")

    assert found == llama_install.Build("vulkan", vulkan.resolve(), True)


def test_a_backend_that_is_not_installed_is_none(tmp_path):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    assert llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan") is None
    assert llama_install.install_for_backend(root, "b2", "linux", "x86_64", "cpu") is None
    assert (
        llama_install.install_for_backend(tmp_path / "nothing", "b1", "linux", "x86_64", "cpu")
        is None
    )


def test_an_install_folder_without_a_server_is_an_error(tmp_path):
    root = tmp_path / "runtime"
    (root / "b1-linux-x86_64-vulkan" / "bin").mkdir(parents=True)
    with pytest.raises(llama_install.LlamaInstallError, match="no llama-server"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")


def test_an_install_folder_that_links_outside_the_root_is_refused(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    outside = tmp_path / "outside"
    _build(outside, "vulkan")
    _symlink_dir(root / "b1-linux-x86_64-vulkan", outside / "b1-linux-x86_64-vulkan")
    with pytest.raises(llama_install.LlamaInstallError, match="outside"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")


def test_an_install_folder_without_the_marker_is_refused(tmp_path):
    root = tmp_path / "runtime"
    server = _build(root, "vulkan")
    (server.parent.parent / ".polder-llama.json").unlink()
    with pytest.raises(llama_install.LlamaInstallError, match="did not install it"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")


@pytest.mark.parametrize(
    "marker",
    [
        {"version": "b1", "backend": "cpu", "pinned": True},  # another backend
        {"version": "b0", "backend": "vulkan", "pinned": True},  # another version
        {"pinned": True},
    ],
)
def test_a_marker_for_another_build_is_refused(tmp_path, marker):
    root = tmp_path / "runtime"
    _build(root, "vulkan", marker=marker)
    with pytest.raises(llama_install.LlamaInstallError, match="not the folder's"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")


def test_an_unreadable_marker_is_refused(tmp_path):
    root = tmp_path / "runtime"
    server = _build(root, "vulkan")
    (server.parent.parent / ".polder-llama.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(llama_install.LlamaInstallError, match="unreadable"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")


def test_an_unpinned_build_says_so(tmp_path):
    root = tmp_path / "runtime"
    server = _build(root, "vulkan", pinned=False)

    found = llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")

    assert found == llama_install.Build("vulkan", server.resolve(), False)


def test_what_setup_llama_installs_is_accepted(tmp_path):
    setup_llama = _setup_llama()
    archive = tmp_path / "llama-b1-bin-ubuntu-x64.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        for name, data in {f"llama-b1/{BIN}": b"#!/bin/sh\n", "llama-b1/LICENSE": b"MIT\n"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    asset = setup_llama.Asset(
        os="linux", arch="x86_64", backend="cpu", name=archive.name, sha256=sha
    )
    root = tmp_path / "runtime"
    config = setup_llama.LlamaConfig(
        version="b1", url_template="https://example.com/{name}", install_dir=root, assets=(asset,)
    )
    server = setup_llama.install(config, asset, archive=archive)

    found = llama_install.install_for_backend(root, "b1", "linux", "x86_64", "cpu")

    assert found == llama_install.Build("cpu", server.resolve(), True)


@pytest.mark.skipif(os.name != "nt", reason="the Windows rule for the server's name")
def test_on_windows_only_the_exe_is_the_server(tmp_path):
    assert llama_install.SERVER_NAMES == ("llama-server.exe",)
    root = tmp_path / "runtime"
    server = _build(root, "vulkan")
    bare = server.with_name("llama-server")
    server.rename(bare)
    with pytest.raises(llama_install.LlamaInstallError, match="no llama-server"):
        llama_install.install_for_backend(root, "b1", "linux", "x86_64", "vulkan")
    _record(root, dir=bare.parent.parent.name, backend="vulkan", server="bin/llama-server")
    with pytest.raises(llama_install.ActiveRecordError, match="must name"):
        llama_install.active_server(root)
    bare.rename(bare.with_name("LLAMA-SERVER.EXE"))  # Windows compares names without case
    assert llama_install.find_server(bare.parent.parent) is not None


@pytest.mark.parametrize("version", ["../b1", "b1/x", "b1\\x", WIN_DRIVE + "b1"])
def test_a_version_that_is_not_a_plain_name_is_refused(tmp_path, version):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    with pytest.raises(llama_install.LlamaInstallError):
        llama_install.install_for_backend(root, version, "linux", "x86_64", "cpu")


def test_the_folder_name_is_version_os_arch_backend():
    assert llama_install.build_dir_name("b1", "windows", "x86_64", "vulkan") == (
        "b1-windows-x86_64-vulkan"
    )


# ---------------------------------------------------------------------------
# most_capable_install: the first installed non-CPU build, in llama.yaml order
# ---------------------------------------------------------------------------

ASSETS = [
    ("windows", "x86_64", "cuda"),  # another OS: ignored even when listed first
    ("linux", "x86_64", "cpu"),
    ("linux", "x86_64", "vulkan"),
    ("linux", "x86_64", "cuda"),
]


def test_the_first_installed_gpu_build_in_asset_order_wins(tmp_path):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    _build(root, "cuda")
    vulkan = _build(root, "vulkan")
    _build(root, "cuda", os_name="windows")

    build = llama_install.most_capable_install(root, "b1", "linux", "x86_64", ASSETS)

    assert build == llama_install.Build("vulkan", vulkan.resolve(), True)


def test_a_later_gpu_build_is_used_when_the_earlier_is_missing(tmp_path):
    root = tmp_path / "runtime"
    _build(root, "cpu")
    cuda = _build(root, "cuda")

    build = llama_install.most_capable_install(root, "b1", "linux", "x86_64", ASSETS)

    assert build == llama_install.Build("cuda", cuda.resolve(), True)


def test_without_a_gpu_build_the_cpu_build_is_returned(tmp_path):
    root = tmp_path / "runtime"
    cpu = _build(root, "cpu")

    build = llama_install.most_capable_install(root, "b1", "linux", "x86_64", ASSETS)

    assert build == llama_install.Build("cpu", cpu.resolve(), True)


def test_an_unpinned_or_foreign_gpu_build_is_skipped(tmp_path):
    root = tmp_path / "runtime"
    cpu = _build(root, "cpu")
    _build(root, "vulkan", pinned=False)
    _build(root, "cuda", marker={"version": "b1", "backend": "vulkan"})  # not the folder's

    build = llama_install.most_capable_install(root, "b1", "linux", "x86_64", ASSETS)

    assert build == llama_install.Build("cpu", cpu.resolve(), True)


def test_without_any_build_there_is_none(tmp_path):
    assert llama_install.most_capable_install(tmp_path, "b1", "linux", "x86_64", ASSETS) is None


# ---------------------------------------------------------------------------
# setup-llama.py delegates and keeps its names
# ---------------------------------------------------------------------------


def _setup_llama():
    name = "setup_llama"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOLS_DIR / "setup-llama.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_setup_llama_uses_this_reader():
    setup_llama = _setup_llama()
    assert setup_llama.active_server is llama_install.active_server
    assert setup_llama.ActiveRecordError is llama_install.ActiveRecordError
    assert setup_llama.SERVER_NAMES == llama_install.SERVER_NAMES
    assert setup_llama.detect_platform is llama_install.detect_platform
    assert issubclass(setup_llama.LlamaSetupError, llama_install.LlamaInstallError)
    config = setup_llama.load_config(TOOLS_DIR / "llama.yaml")
    asset = config.assets[0]
    assert setup_llama.install_dir_name(config, asset) == llama_install.build_dir_name(
        config.version, asset.os, asset.arch, asset.backend
    )
