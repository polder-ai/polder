"""Tests for tools/build-bundle.py and the ``--bundle`` option of tools/third_party_licenses.py.

Offline: pins are parsed from strings, downloads are replaced by a function that writes bytes,
and every tree, ZIP, and node_modules folder is built in tmp_path. Nothing is downloaded and no
runtime is unpacked.

    uv run pytest tools/tests/test_build_bundle.py -q
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from polder_sdk.bundle import detect_bundle

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
REPO_ICON = REPO_ROOT / "deploy" / "bundle" / "polder.ico"


def _load(name: str, filename: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOLS_DIR / filename)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


bb = _load("build_bundle", "build-bundle.py")
tpl = _load("polder_third_party_licenses", "third_party_licenses.py")

SHA_A = "a" * 64
#: npm's dist.integrity format: "sha512-" and the base64 SHA-512.
PNPM_INTEGRITY = "sha512-" + base64.b64encode(hashlib.sha512(b"pnpm").digest()).decode()


def _ocr_block() -> dict[str, Any]:
    """A minimal valid ``ocr`` block."""

    def source(version: str) -> dict[str, Any]:
        return {
            "version": version,
            "license": "MIT",
            "homepage": "https://example.com",
            "repository": "o/r",
            "commit": "c" * 40,
            "sha256": SHA_A,
            "license_file": "docs/LICENSE.txt",
            "options": ["WITH_TOOLS=OFF"],
        }

    versions = {"zlib": "1.4", "libpng": "1.6.59", "leptonica": "1.87.0", "tesseract": "5.5.6"}
    return {
        "archive_url_template": "https://github.com/{repository}/archive/{commit}.tar.gz",
        "macos_deployment_target": "14.0",
        "sources": {name: source(version) for name, version in versions.items()},
        "language_data": {
            "version": "4.1.0",
            "license": "Apache-2.0",
            "homepage": "https://example.com",
            "repository": "o/data",
            "commit": "d" * 40,
            "url_template": "https://github.com/{repository}/raw/{commit}/{name}",
            "files": {"eng": {"sha256": SHA_A}, "nld": {"sha256": SHA_A}},
        },
    }


def _config(**overrides: Any) -> dict[str, Any]:
    """A minimal valid bundle.yaml as a dict."""
    asset = {"name": "python.tar.gz", "size": 3, "sha256": SHA_A}
    raw: dict[str, Any] = {
        "allowed_hosts": ["github.com", "nodejs.org", "registry.npmjs.org"],
        "python": {
            "version": "3.13.1",
            "release": "20990101",
            "url_template": "https://github.com/o/r/releases/download/{release}/{name}",
            "assets": {"windows-x86_64": dict(asset), "macos-arm64": dict(asset)},
        },
        "node": {
            "version": "24.0.0",
            "url_template": "https://nodejs.org/dist/v{version}/{name}",
            "assets": {
                "windows-x86_64": {**asset, "name": "node.zip"},
                "macos-arm64": {**asset, "name": "node.tar.gz"},
            },
        },
        "pnpm": {
            "version": "11.0.0",
            "license": "MIT",
            "url_template": "https://registry.npmjs.org/pnpm/-/{name}",
            "name": "pnpm-11.0.0.tgz",
            "size": 4,
            "integrity": PNPM_INTEGRITY,
        },
        "ocr": _ocr_block(),
        "targets": {
            "windows-x86_64": {
                "os": "win32",
                "arch": "x86_64",
                "llama_backends": ["cpu", "vulkan"],
                "python_extras": ["model"],
            },
            "macos-arm64": {
                "os": "darwin",
                "arch": "arm64",
                "llama_backends": ["metal"],
                "python_extras": [],
            },
        },
    }
    raw.update(overrides)
    return raw


def _target(key: str = "windows-x86_64") -> Any:
    return bb.parse_config(_config()).targets[key]


def _pin(body: bytes, *, size: int | None = None, name: str = "a.tar.gz") -> Any:
    return bb.Pin(
        name=name,
        url="https://github.com/o/r/releases/download/1/" + name,
        sha256=hashlib.sha256(body).hexdigest(),
        size=len(body) if size is None else size,
    )


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Pins
# ---------------------------------------------------------------------------


def test_the_shipped_pins_parse_and_cover_windows_and_macos() -> None:
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    assert {"windows-x86_64", "macos-arm64"} <= set(config.targets)
    assert config.targets["windows-x86_64"].os == "win32"
    assert config.targets["macos-arm64"].os == "darwin"
    for runtime in (config.python, config.node):
        for pin in runtime.assets.values():
            assert bb.SHA256_RE.match(pin.sha256)
            assert pin.url.startswith("https://")
            assert pin.size is not None
            assert pin.size > 0
    # The "+" in python-build-standalone names is quoted, as the GitHub asset URL has it.
    assert "%2B" in config.python.assets["windows-x86_64"].url
    # pnpm is pinned by npm's SHA-512 alone.
    assert re.fullmatch(r"[0-9a-f]{128}", config.pnpm.pin.sha512)
    assert config.pnpm.pin.sha256 == ""
    assert config.pnpm.license == "MIT"


def test_the_pnpm_pin_equals_package_manager() -> None:
    manifest = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    name, _, version = str(manifest["packageManager"]).partition("@")
    version = version.split("+", 1)[0]
    assert name == "pnpm"
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    assert config.pnpm.version == version
    pin = config.pnpm.pin
    assert pin.name == f"pnpm-{version}.tgz"
    assert pin.url == f"https://registry.npmjs.org/pnpm/-/pnpm-{version}.tgz"
    assert len(pin.sha512) == 128
    assert pin.size is not None
    assert pin.size > 0


def test_every_target_names_pinned_llama_builds() -> None:
    setup_llama = _load("setup_llama_for_bundle", "setup-llama.py")
    llama = setup_llama.load_config(TOOLS_DIR / "llama.yaml", REPO_ROOT)
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    for target in config.targets.values():
        for backend in target.llama_backends:
            asset = setup_llama.select_asset(llama, target.llama_os, target.arch, backend)
            assert asset.backend == backend
            assert asset.sha256, f"{asset.name} is not pinned"
    assert config.targets["windows-x86_64"].llama_backends[0] == "cpu"
    assert "vulkan" in config.targets["windows-x86_64"].llama_backends


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda raw: raw["python"]["assets"]["windows-x86_64"].pop("sha256"), "sha256"),
        (lambda raw: raw["python"]["assets"]["windows-x86_64"].update(sha256="ab12"), "sha256"),
        (lambda raw: raw["node"].update(url_template="http://nodejs.org/{name}"), "https"),
        (
            lambda raw: raw["node"].update(url_template="https://mirror.example.com/{name}"),
            "only https",
        ),
        (lambda raw: raw["node"]["assets"].pop("macos-arm64"), "no asset for target"),
        (
            lambda raw: raw["targets"]["windows-x86_64"].update(
                python_extras=["pdf-fallback-agpl"]
            ),
            "AGPL",
        ),
        (lambda raw: raw["targets"]["macos-arm64"].update(os="beos"), "unknown os"),
        (lambda raw: raw["targets"]["macos-arm64"].update(llama_backends=[]), "llama"),
        (lambda raw: raw["python"]["assets"]["windows-x86_64"].update(name="a/b"), "plain"),
        (lambda raw: raw.pop("pnpm"), "pnpm: the block is required"),
        (lambda raw: raw["pnpm"].pop("integrity"), "integrity"),
        (
            lambda raw: raw["pnpm"].update(
                integrity="sha256-" + base64.b64encode(hashlib.sha256(b"pnpm").digest()).decode()
            ),
            "integrity",
        ),
        (
            lambda raw: raw["pnpm"].update(
                integrity="sha1-" + base64.b64encode(hashlib.sha1(b"pnpm").digest()).decode()
            ),
            "integrity",
        ),
        (lambda raw: raw["pnpm"].update(integrity="sha512-abc"), "integrity"),
        (
            lambda raw: raw["pnpm"].update(
                integrity="sha512-" + base64.b64encode(hashlib.sha256(b"pnpm").digest()).decode()
            ),
            "32 bytes, not 64",
        ),
        (
            lambda raw: raw["pnpm"].update(
                url_template="https://registry.npmmirror.example.test/pnpm/-/{name}"
            ),
            "only https",
        ),
        (lambda raw: raw["pnpm"].update(name="../pnpm.tgz"), "plain"),
        (lambda raw: raw["pnpm"].update(version=""), "version"),
        # A bumped version next to the old tarball name (and its integrity) is stale.
        (lambda raw: raw["pnpm"].update(version="11.0.1"), r"pnpm-11\.0\.1\.tgz"),
        (lambda raw: raw["pnpm"].update(name="pnpm.tgz"), r"pnpm-11\.0\.0\.tgz"),
        (lambda raw: raw.pop("ocr"), "ocr: the block is required"),
        # A branch or a tag can move; only a commit cannot.
        (lambda raw: raw["ocr"]["sources"]["zlib"].update(commit="main"), "full commit id"),
        (lambda raw: raw["ocr"]["language_data"].update(commit="4.1.0"), "full commit id"),
        (
            lambda raw: raw["ocr"].update(
                archive_url_template="https://github.com/{repository}/archive/main.tar.gz"
            ),
            "must contain {commit}",
        ),
        (
            lambda raw: raw["ocr"].update(
                archive_url_template="https://mirror.example.com/{repository}/{commit}.tar.gz"
            ),
            "only https",
        ),
        (lambda raw: raw["ocr"]["sources"]["tesseract"].pop("sha256"), "sha256"),
        (lambda raw: raw["ocr"]["language_data"]["files"]["nld"].pop("sha256"), "sha256"),
        (lambda raw: raw["ocr"]["sources"]["libpng"].pop("license_file"), "license_file"),
        (lambda raw: raw["ocr"]["sources"]["libpng"].update(options=["-DX"]), "NAME=VALUE"),
        (lambda raw: raw["ocr"]["sources"].pop("zlib"), "in that order"),
        (lambda raw: raw["ocr"]["language_data"].update(files={}), "at least one language"),
        (
            lambda raw: raw["ocr"]["language_data"]["files"].update({"../x": {"sha256": SHA_A}}),
            "not a Tesseract language code",
        ),
        (lambda raw: raw["ocr"].update(macos_deployment_target=14), "macos_deployment_target"),
    ],
)
def test_parse_config_refuses_unsafe_or_incomplete_pins(change: Any, message: str) -> None:
    raw = _config()
    change(raw)
    with pytest.raises(bb.BuildError, match=message):
        bb.parse_config(raw)


def test_the_llama_license_pin_matches_the_llama_cpp_version() -> None:
    setup_llama = _load("setup_llama_for_bundle", "setup-llama.py")
    llama = setup_llama.load_config(TOOLS_DIR / "llama.yaml", REPO_ROOT)
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    assert config.llama.license_pin is not None
    assert config.llama.license_version == llama.version
    assert f"/{llama.version}/" in config.llama.license_pin.url
    assert "LICENSE" in config.llama.license_files


def test_a_stale_llama_license_pin_stops_the_build(tmp_path: Path) -> None:
    license_file = {
        "version": "b1",
        "name": "llama.cpp-b1-LICENSE",
        "url": "https://github.com/ggml-org/llama.cpp/raw/b1/LICENSE",
        "sha256": SHA_A,
    }
    config = bb.parse_config(_config(llama_cpp={"license_file": license_file}))
    assert config.llama.license_pin is not None
    assert config.llama.license_pin.sha256 == SHA_A
    build = bb.Build(REPO_ROOT, config, config.targets["windows-x86_64"], "0", tmp_path)
    with pytest.raises(bb.BuildError, match=r"update llama_cpp.license_file"):
        build.llama_license_pin()


@pytest.mark.parametrize("suffix", ["", "+sha512.0123abcd"])
def test_a_stale_pnpm_pin_stops_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    config = bb.parse_config(_config())
    root = tmp_path / "repo"
    manifest = root / "package.json"
    _write(manifest, json.dumps({"packageManager": f"pnpm@11.0.0{suffix}"}))
    build = bb.Build(root, config, config.targets["windows-x86_64"], "0", tmp_path / "out")
    assert build.pnpm_pin() == config.pnpm.pin
    _write(manifest, json.dumps({"packageManager": f"pnpm@11.9.0{suffix}"}))
    with pytest.raises(bb.BuildError, match=r"pnpm 11\.0\.0.*pnpm 11\.9\.0.*update `pnpm`"):
        build.pnpm_pin()
    # fetch_all (and so --fetch-only) stops before any download.
    fetched: list[Any] = []
    monkeypatch.setattr(bb, "fetch", lambda pin, *_args, **_kw: fetched.append(pin))
    with pytest.raises(bb.BuildError, match="update `pnpm`"):
        build.fetch_all()
    assert fetched == []


@pytest.mark.parametrize("value", ["npm@10.0.0", "pnpm@", "", "yarn@4.0.0+sha512.ab"])
def test_package_manager_pnpm_refuses_anything_but_pnpm(tmp_path: Path, value: str) -> None:
    _write(tmp_path / "package.json", json.dumps({"packageManager": value}))
    with pytest.raises(bb.BuildError, match="packageManager"):
        bb.package_manager_pnpm(tmp_path)


def test_the_llama_license_pin_needs_a_hash_and_an_allowed_host() -> None:
    unhashed = {"version": "b1", "name": "L", "url": "https://github.com/x/LICENSE"}
    with pytest.raises(bb.BuildError, match="sha256"):
        bb.parse_config(_config(llama_cpp={"license_file": unhashed}))
    elsewhere = {**unhashed, "sha256": SHA_A, "url": "https://example.com/LICENSE"}
    with pytest.raises(bb.BuildError, match="only https"):
        bb.parse_config(_config(llama_cpp={"license_file": elsewhere}))


def test_check_url_accepts_only_https_from_the_allowed_hosts() -> None:
    bb.check_url("https://nodejs.org/dist/v1/node.zip", {"nodejs.org"})
    for url in (
        "http://nodejs.org/dist/node.zip",
        "https://nodejs.org.example.com/node.zip",
        "file:///etc/passwd",
    ):
        with pytest.raises(bb.BuildError):
            bb.check_url(url, {"nodejs.org"})


# ---------------------------------------------------------------------------
# Downloads: verified before use, fail closed
# ---------------------------------------------------------------------------


def _downloader(body: bytes, calls: list[str]) -> Any:
    def fake(url: str, dest: Path, _hosts: Any) -> None:
        calls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)

    return fake


def test_fetch_downloads_and_verifies(tmp_path: Path) -> None:
    pin, calls = _pin(b"archive"), []
    path = bb.fetch(pin, tmp_path, {"github.com"}, _downloader(b"archive", calls))
    assert path.read_bytes() == b"archive"
    assert calls == [pin.url]


def test_fetch_refuses_a_hash_mismatch_and_leaves_no_file(tmp_path: Path) -> None:
    pin, calls = _pin(b"archive"), []
    with pytest.raises(bb.ChecksumMismatchError, match="SHA-256 mismatch"):
        bb.fetch(pin, tmp_path, {"github.com"}, _downloader(b"archivX", calls))
    assert not (tmp_path / pin.name).exists()


def test_fetch_refuses_a_size_mismatch(tmp_path: Path) -> None:
    pin = _pin(b"archive", size=99)
    with pytest.raises(bb.ChecksumMismatchError, match="bytes"):
        bb.fetch(pin, tmp_path, {"github.com"}, _downloader(b"archive", []))
    assert not (tmp_path / pin.name).exists()


def test_fetch_reuses_a_verified_cache_and_replaces_a_corrupt_one(tmp_path: Path) -> None:
    pin, calls = _pin(b"archive"), []
    (tmp_path / pin.name).write_bytes(b"archive")
    bb.fetch(pin, tmp_path, {"github.com"}, _downloader(b"archive", calls))
    assert calls == []
    (tmp_path / pin.name).write_bytes(b"corrupt")
    bb.fetch(pin, tmp_path, {"github.com"}, _downloader(b"archive", calls))
    assert calls == [pin.url]
    assert (tmp_path / pin.name).read_bytes() == b"archive"


REGISTRY = "registry.example.test"


def _sha512_pin(body: bytes, *, name: str = "pnpm-1.0.0.tgz") -> Any:
    return bb.Pin(
        name=name,
        url=f"https://{REGISTRY}/pnpm/-/" + name,
        sha256="",
        size=len(body),
        sha512=hashlib.sha512(body).hexdigest(),
    )


def test_fetch_verifies_a_sha512_pin(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pin, calls = _sha512_pin(b"tarball"), []
    path = bb.fetch(pin, tmp_path, {REGISTRY}, _downloader(b"tarball", calls))
    assert path.read_bytes() == b"tarball"
    assert calls == [pin.url]
    assert "SHA-512 verified against the pin" in capsys.readouterr().out
    # The next build takes it from the cache, checked the same way.
    bb.fetch(pin, tmp_path, {REGISTRY}, _downloader(b"tarball", calls))
    assert calls == [pin.url]
    assert "cached, SHA-512 verified" in capsys.readouterr().out


def test_fetch_refuses_a_sha512_mismatch_and_leaves_no_file(tmp_path: Path) -> None:
    pin = _sha512_pin(b"tarball")
    with pytest.raises(bb.ChecksumMismatchError, match="SHA-512 mismatch"):
        bb.fetch(pin, tmp_path, {REGISTRY}, _downloader(b"tarbalX", []))
    assert not (tmp_path / pin.name).exists()


@pytest.mark.parametrize(
    ("digests", "message"),
    [
        ({"sha256": ""}, "no SHA-256 or SHA-512 pin"),
        ({"sha256": SHA_A, "sha512": "b" * 128}, "both a SHA-256 and a SHA-512"),
    ],
)
def test_a_pin_without_exactly_one_digest_is_refused(
    tmp_path: Path, digests: dict[str, str], message: str
) -> None:
    pin = bb.Pin(name="a.tgz", url=f"https://{REGISTRY}/a/-/a.tgz", size=1, **digests)
    calls: list[str] = []
    # Refused before the cache is read or changed and before anything is downloaded.
    cached = _write(tmp_path / pin.name, "a")
    with pytest.raises(bb.ChecksumMismatchError, match=message):
        bb.fetch(pin, tmp_path, {REGISTRY}, _downloader(b"a", calls))
    assert calls == []
    assert cached.read_text(encoding="utf-8") == "a"
    with pytest.raises(bb.ChecksumMismatchError, match=message):
        bb.verify_file(cached, pin)


def test_download_refuses_a_host_that_is_not_allowed(tmp_path: Path) -> None:
    with pytest.raises(bb.BuildError, match="only https"):
        bb.download("https://example.com/a.zip", tmp_path / "a.zip", {"github.com"})
    assert not (tmp_path / "a.zip").exists()


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def test_tools_closure_follows_imports_and_named_scripts(tmp_path: Path) -> None:
    _write(tmp_path / "entry.py", "import helper\nfrom other import x\nRUN = 'run-me.py'\n")
    _write(tmp_path / "helper.py", "import json\nimport deep\n")
    _write(tmp_path / "deep.py")
    _write(tmp_path / "other.py")
    _write(tmp_path / "run-me.py")
    _write(tmp_path / "unrelated.py")
    assert bb.tools_closure(tmp_path, ("entry.py",)) == [
        "deep.py",
        "entry.py",
        "helper.py",
        "other.py",
        "run-me.py",
    ]


def test_tools_closure_of_the_real_tools_has_what_run_all_imports() -> None:
    closure = set(bb.tools_closure(TOOLS_DIR))
    assert {
        "run-all.py",
        "setup.py",
        "admin-url.py",
        "diagnostics.py",
        "llama_install.py",
        "bootstrap_helpers.py",
        "log_sink.py",
        "win_supervision.py",
        "control_channel.py",
    } <= closure
    assert "build-bundle.py" not in closure
    assert "check_public_hygiene.py" not in closure


@pytest.mark.parametrize(
    ("key", "launcher", "other"),
    [("windows-x86_64", "Polder.cmd", "Polder.command"), ("macos-arm64", "Polder.command", "")],
)
def test_project_manifest_of_the_repository(key: str, launcher: str, other: str) -> None:
    dests = [entry.dest for entry in bb.project_manifest(REPO_ROOT, _target(key))]
    assert dests == sorted(dests)
    for expected in (
        launcher,
        "LICENSE",
        "NOTICE",
        "polder.example.yaml",
        "tools/run-all.py",
        "tools/run-all.yaml",
        "tools/llama.yaml",
        "tools/models.yaml",
        "tools/setup.py",
        "tools/control_channel.py",
        # `polder diagnostics` and the icon's "Collect diagnostics" load these (#283).
        "tools/diagnostics.py",
        "tools/diagnostics.yaml",
        "profiles/cpu-16gb.yaml",
        "profiles/schema.json",
        "agents/filesystem/agent.yaml",
        "agents/filesystem/config.example.yaml",
        "agents/filesystem/domains.example.yaml",
        "agents/jira/agent.yaml",
        "agents/jira/config.example.yaml",
        "examples/corpus/expense-policy.md",
    ):
        assert expected in dests
    if other:
        assert other not in dests
    assert not [d for d in dests if d.startswith("agents/") and d.endswith("/config.yaml")]
    assert all(bb.forbidden_reason(dest) is None for dest in dests)


def _fake_root(root: Path) -> Path:
    for name in ("LICENSE", "NOTICE", "polder.example.yaml"):
        _write(root / name)
    _write(root / "deploy/bundle/Polder.cmd", "@echo off\r\n")
    _write(root / "deploy/bundle/Polder.command", "#!/bin/sh\n")
    (root / bb.WINDOWS_ICON).write_bytes(REPO_ICON.read_bytes())
    for name in bb.TOOLS_ENTRIES:
        _write(root / "tools" / name)
    for name in bb.TOOLS_DATA:
        _write(root / "tools" / name)
    _write(root / "tools/__pycache__/setup.cpython-313.pyc")
    _write(root / "profiles/cpu-16gb.yaml")
    _write(root / "profiles/.env", "SECRET=1")
    _write(root / "examples/corpus/a.md")
    _write(root / "examples/corpus/notes.db")
    _write(root / "agents/filesystem/agent.yaml")
    _write(root / "agents/filesystem/config.example.yaml")
    _write(root / "agents/filesystem/domains.example.yaml")
    _write(root / "agents/filesystem/sub/agent.yaml")
    _write(root / "agents/filesystem/eval/labels.example.yaml")
    _write(root / "agents/filesystem/README.md")
    _write(root / "agents/filesystem/config.yaml", "private")
    _write(root / "agents/filesystem/data/index.faiss")
    _write(root / "models/model.gguf")
    _write(root / "data/state.json")
    return root


def test_a_windows_bundle_ships_the_start_menu_icon(tmp_path: Path) -> None:
    """``polder.ico`` sits next to Polder.cmd, where the shortcut looks for it (#234)."""
    from polder_launcher.shortcut import ICON_NAME

    root = _fake_root(tmp_path)
    windows = [e.dest for e in bb.project_manifest(root, _target("windows-x86_64"), tracked=None)]
    linux = bb.load_config(TOOLS_DIR / "bundle.yaml").targets["linux-x86_64"]
    other = [e.dest for e in bb.project_manifest(root, linux, tracked=None)]
    assert ICON_NAME in windows
    assert ICON_NAME not in other


def test_the_committed_icon_holds_png_images_from_16_px_up() -> None:
    """An ICO header with PNG payloads (Windows Vista and later): no image library needed."""
    data = REPO_ICON.read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind) == (0, 1)
    sizes = []
    for index in range(count):
        width, _h, _c, _r, _p, _b, size, offset = struct.unpack_from(
            "<BBBBHHII", data, 6 + 16 * index
        )
        assert data[offset : offset + 8] == b"\x89PNG\r\n\x1a\n"
        assert offset + size <= len(data)
        sizes.append(width or 256)
    assert {16, 32, 48} <= set(sizes)


def test_project_manifest_leaves_out_local_and_private_files(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    dests = [entry.dest for entry in bb.project_manifest(root, _target(), tracked=None)]
    assert dests == [
        "LICENSE",
        "NOTICE",
        "Polder.cmd",
        "agents/filesystem/agent.yaml",
        "agents/filesystem/config.example.yaml",
        "agents/filesystem/domains.example.yaml",
        "examples/corpus/a.md",
        "polder.example.yaml",
        "polder.ico",
        "profiles/cpu-16gb.yaml",
        "tools/admin-url.py",
        "tools/diagnostics.py",
        "tools/diagnostics.yaml",
        "tools/llama.yaml",
        "tools/models.yaml",
        "tools/run-all.py",
        "tools/run-all.yaml",
        "tools/setup.py",
    ]


def _tracked(root: Path, *untracked: str) -> set[str]:
    every = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    return every - set(untracked)


def test_project_manifest_ships_only_tracked_files(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    _write(root / "examples/corpus/private-notes.md", "not for a bundle")
    _write(root / "tools/run-all.workstation.yaml")
    tracked = _tracked(root, "examples/corpus/private-notes.md", "tools/run-all.workstation.yaml")
    dests = [entry.dest for entry in bb.project_manifest(root, _target(), tracked=tracked)]
    assert "examples/corpus/a.md" in dests
    assert "examples/corpus/private-notes.md" not in dests
    assert "tools/run-all.workstation.yaml" not in dests


def test_project_manifest_refuses_an_untracked_required_file(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    with pytest.raises(bb.BuildError, match="not tracked by git"):
        bb.project_manifest(root, _target(), tracked=_tracked(root, "tools/run-all.py"))


def test_git_tracked_lists_what_git_tracks(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    assert bb.git_tracked(tmp_path) is None
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path / "examples/corpus/a.md")
    _write(tmp_path / "examples/corpus/untracked.md")
    subprocess.run(["git", "add", "examples/corpus/a.md"], cwd=tmp_path, check=True)
    assert bb.git_tracked(tmp_path) == {"examples/corpus/a.md"}


def test_project_manifest_fails_on_a_missing_required_file(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    (root / "tools" / "llama.yaml").unlink()
    with pytest.raises(bb.BuildError, match=r"llama\.yaml is missing"):
        bb.project_manifest(root, _target(), tracked=None)


def _launcher_allowlist() -> set[str]:
    """The names ``only_bundle_files`` in Polder.command accepts at the top of its folder."""
    return set(bb.launcher_allowlist((REPO_ROOT / bb.POSIX_LAUNCHER).read_text(encoding="utf-8")))


def test_the_macos_launcher_knows_the_top_level_of_every_posix_bundle() -> None:
    # Polder.command prints the command that removes the quarantine mark only when its folder
    # holds nothing but these names. Offline, without a build: Polder's own files from the
    # manifest, plus the paths Build.run writes (runtimes, apps, marker, licenses).
    written = (
        bb.MARKER_NAME, bb.SOURCES_FILE, bb.LICENSES_FILE, bb.PYTHON_DIR, bb.CPYTHON_LICENSES_DIR,
        bb.NODE_DIR, bb.LLAMA_DIR, bb.TESSERACT_DIR, bb.API_DIR, bb.WEB_BUILD,
    )  # fmt: skip
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    posix = [target for target in config.targets.values() if not target.is_windows]
    assert posix, "no macOS or Linux target in bundle.yaml"
    top_level: set[str] = set()
    for target in posix:
        dests = [entry.dest for entry in bb.project_manifest(REPO_ROOT, target)]
        top_level |= {PurePosixPath(path).parts[0] for path in (*dests, *written)}

    allowed = _launcher_allowlist()

    assert "Polder.command" in top_level
    assert top_level <= allowed, f"add to Polder.command: {sorted(top_level - allowed)}"
    # A name no bundle ships would let the command reach a file that is not Polder's.
    stale = allowed - top_level - {".DS_Store"}
    assert not stale, f"remove from Polder.command: {sorted(stale)}"


def test_the_allowlist_is_the_multi_line_case_and_not_the_finder_one_liners() -> None:
    allowed = _launcher_allowlist()
    assert {"Polder.command", "bundle.json", "runtime", ".DS_Store"} <= allowed
    assert "._?*" not in allowed


def _tree_build(tmp_path: Path, key: str) -> Any:
    """A Build whose bundle folder holds the real Polder.command, bundle.json and a Python."""
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets[key], "0", tmp_path)
    build.bundle.mkdir(parents=True)
    launcher = build.bundle / PurePosixPath(bb.POSIX_LAUNCHER).name
    shutil.copyfile(REPO_ROOT / bb.POSIX_LAUNCHER, launcher)
    bb.write_json(build.bundle / bb.MARKER_NAME, bb.bundle_marker("0", build.target))
    _write(build.bundle / "runtime" / "python" / "bin" / "python3", "#!/bin/sh\n")
    return build


def test_check_tree_accepts_a_posix_bundle_the_launcher_knows(tmp_path: Path) -> None:
    _tree_build(tmp_path, "macos-arm64").check_tree()


@pytest.mark.parametrize("extra", ["notes.txt", ".extra"])
def test_check_tree_refuses_a_top_level_name_the_launcher_does_not_know(
    tmp_path: Path, extra: str
) -> None:
    # Polder.command would call every such bundle "not in a folder of its own".
    build = _tree_build(tmp_path, "macos-arm64")
    _write(build.bundle / extra)
    with pytest.raises(bb.BuildError, match=re.escape(f"only_bundle_files): {extra}")):
        build.check_tree()


def test_check_tree_refuses_a_posix_bundle_without_its_launcher(tmp_path: Path) -> None:
    build = _tree_build(tmp_path, "macos-arm64")
    (build.bundle / "Polder.command").unlink()
    with pytest.raises(bb.BuildError, match=r"the bundle has no Polder\.command"):
        build.check_tree()


def test_check_tree_leaves_a_windows_bundle_to_its_own_launcher(tmp_path: Path) -> None:
    build = _tree_build(tmp_path, "windows-x86_64")
    _write(build.bundle / "notes.txt")
    build.check_tree()


APP_FILES = [
    "Polder.app/Contents/Info.plist",
    "Polder.app/Contents/MacOS/Polder",
    "Polder.app/Contents/Resources/Polder.icns",
]


@pytest.mark.parametrize(
    ("key", "expected"),
    [("macos-arm64", APP_FILES), ("windows-x86_64", []), ("linux-x86_64", [])],
)
def test_only_a_macos_bundle_ships_polder_app(key: str, expected: list[str]) -> None:
    target = bb.load_config(TOOLS_DIR / "bundle.yaml").targets[key]
    dests = [entry.dest for entry in bb.project_manifest(REPO_ROOT, target)]
    assert [dest for dest in dests if dest.startswith("Polder.app/")] == expected


def test_polder_app_in_a_macos_zip_has_its_keys_modes_and_launcher(tmp_path: Path) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0.1.0b4+4fee473", tmp_path)
    _write(build.bundle / "runtime" / "tesseract" / "tesseract")  # build_tesseract ran before
    build.add_project_files()
    archive, _checksum = build.write_archive()

    with zipfile.ZipFile(archive) as zf:
        modes = {entry.filename: stat.S_IMODE(entry.external_attr >> 16) for entry in zf.infolist()}
        plist = plistlib.loads(zf.read("Polder.app/Contents/Info.plist"))
        script = zf.read("Polder.app/Contents/MacOS/Polder")
        icon = zf.read("Polder.app/Contents/Resources/Polder.icns")

    assert plist["CFBundleName"] == "Polder"
    assert plist["CFBundlePackageType"] == "APPL"
    assert plist["CFBundleIdentifier"] == "io.github.polder-ai.polder"
    assert plist["CFBundleExecutable"] == "Polder"
    assert plist["CFBundleIconFile"] == "Polder.icns"
    assert plist["LSArchitecturePriority"] == ["arm64"]
    assert plist["CFBundleShortVersionString"] == "0.1.0"
    assert plist["CFBundleVersion"] == "0.1.204"
    assert [modes[name] for name in APP_FILES] == [0o644, 0o755, 0o644]
    assert modes["Polder.command"] == 0o755
    assert modes["runtime/tesseract/tesseract"] == 0o755
    assert icon.startswith(b"icns")
    assert int.from_bytes(icon[4:8], "big") == len(icon)
    # A CR would break the shebang line; the launcher is found from the script's own folder.
    assert script.startswith(b"#!/bin/sh\n")
    assert b"\r" not in script
    assert b'cd -- "$here/../../.."' in script
    assert b'command="$folder/Polder.command"' in script


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("0.1.0", "0.1.0"),
        ("0.1.0-beta.4", "0.1.0"),
        ("0.1.0b4", "0.1.0"),
        ("0.1.0b4+4fee473", "0.1.0"),
        ("2.10", "2.10.0"),
        ("3", "3.0.0"),
        ("1.2.3.4", "1.2.3"),
    ],
)
def test_app_version_is_numeric_dotted(release: str, expected: str) -> None:
    assert bb.app_version(release) == expected


@pytest.mark.parametrize("release", ["", "dev", "v0.1.0"])
def test_app_version_refuses_a_name_without_a_number(release: str) -> None:
    with pytest.raises(bb.BuildError, match="numeric version"):
        bb.app_version(release)


@pytest.mark.parametrize(
    ("release", "expected"),
    [
        ("0.1.0.dev3", "0.1.3"),
        ("0.1.0a2", "0.1.102"),
        ("0.1.0-alpha.2", "0.1.102"),
        ("0.1.0b4", "0.1.204"),
        ("0.1.0-beta.4", "0.1.204"),
        ("0.1.0b4+4fee473", "0.1.204"),
        ("0.1.0rc1", "0.1.301"),
        ("0.1.0-rc.1", "0.1.301"),
        ("0.1.0b", "0.1.200"),
        ("0.1.0", "0.1.900"),
        ("0.1.0+4fee473", "0.1.900"),
        ("0.1.0.post1", "0.1.900"),
        ("0.1.1b1", "0.1.1201"),
        ("2.10", "2.10.900"),
        ("3", "3.0.900"),
        ("1.2.3.4", "1.2.3900"),
    ],
)
def test_app_build_encodes_the_prerelease(release: str, expected: str) -> None:
    assert bb.app_build(release) == expected


def test_app_build_is_up_to_three_integers_and_rises_with_the_release() -> None:
    # Apple compares CFBundleVersion integer by integer; Polder's releases must sort in order.
    releases = [
        "0.1.0.dev1",
        "0.1.0a1",
        "0.1.0a2",
        "0.1.0b1",
        "0.1.0b4",
        "0.1.0b99",
        "0.1.0rc1",
        "0.1.0rc2",
        "0.1.0",
        "0.1.1a1",
        "0.1.1",
        "0.2.0b1",
        "0.2.0",
        "1.0.0rc1",
        "1.0.0",
    ]
    builds = [bb.app_build(release) for release in releases]

    assert all(re.fullmatch(r"\d+(\.\d+){0,2}", build) for build in builds)
    keys = [tuple(int(part) for part in build.split(".")) for build in builds]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)


def test_every_beta_of_a_release_gets_its_own_build_but_one_short_version() -> None:
    names = ["0.1.0b1", "0.1.0b2", "0.1.0-beta.3", "0.1.0b4+4fee473"]

    assert {bb.app_version(name) for name in names} == {"0.1.0"}
    assert len({bb.app_build(name) for name in names}) == len(names)


@pytest.mark.parametrize("release", ["0.1.0b100", "0.1.0-foo", "0.1.0beta4x"])
def test_app_build_refuses_what_it_cannot_order(release: str) -> None:
    with pytest.raises(bb.BuildError):
        bb.app_build(release)


@pytest.mark.parametrize("release", ["", "dev", "v0.1.0"])
def test_app_build_refuses_a_name_without_a_number(release: str) -> None:
    with pytest.raises(bb.BuildError, match="numeric version"):
        bb.app_build(release)


def test_stamp_app_version_sets_the_short_version_and_the_build(tmp_path: Path) -> None:
    plist = tmp_path / "Info.plist"
    plist.write_bytes(plistlib.dumps({"CFBundleName": "Polder"}))

    bb.stamp_app_version(plist, "0.1.0-beta.4")

    data = plistlib.loads(plist.read_bytes())
    assert data["CFBundleName"] == "Polder"
    assert data["CFBundleShortVersionString"] == "0.1.0"
    assert data["CFBundleVersion"] == "0.1.204"


def test_the_source_plist_keeps_valid_placeholder_versions() -> None:
    plist = plistlib.loads((REPO_ROOT / bb.MACOS_APP / bb.MACOS_APP_PLIST).read_bytes())
    assert plist["CFBundleShortVersionString"] == "0.0.0"
    assert plist["CFBundleVersion"] == "0.0.0"


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("#!/bin/sh\n", "no only_bundle_files function"),
        ("only_bundle_files() {\n  return 0\n}\n", r"no `case \$name in` list"),
        (
            "only_bundle_files() {\n  case $name in\n    runtime | *.txt) ;;\n  esac\n}\n",
            "plain names",
        ),
        ("only_bundle_files() {\n  case $name in\n    runtime | ) ;;\n  esac\n}\n", "plain names"),
        # The lazy match runs on to the next arm: a name must not swallow `) return 1 ;;`.
        (
            "only_bundle_files() {\n  case $name in\n    foo | bar) return 1 ;;\n"
            "    runtime) ;;\n  esac\n}\n",
            "plain names",
        ),
    ],
    ids=["no-function", "no-case", "pattern", "empty", "arm-with-action"],
)
def test_launcher_allowlist_refuses_another_shape(script: str, message: str) -> None:
    with pytest.raises(bb.BuildError, match=message):
        bb.launcher_allowlist(script)


# ---------------------------------------------------------------------------
# The exclude list
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "tools/.env.local",
        "admin-token",
        "runtime/python/Lib/site-packages/pkg/.npmrc",
        "models/qwen.gguf",
        "data/polder.db",
        "exports/a.json",
        "logs/run-all.log",
        "node_modules/x/index.js",
        "build/x",
        "apps/api/data.sqlite",
        "apps/api/node_modules/x/model.safetensors",
        "apps/api/node_modules/.cache/x.json",
        "runtime/python/.git/config",
        "agents/filesystem/config.yaml",
        "agents/filesystem/domains.yaml",
        "agents/filesystem/eval/labels.example.yaml",
        "agents/filesystem/sub/agent.yaml",
        "agents/filesystem/data/agent.yaml",
        "agents/agent.yaml",
        "Agents/filesystem/Agent.yaml/x",
        "agents/filesystem/README.md",
        "agents/filesystem/data/x.txt",
        "agents/jira/exports/x.json",
        "tools/__pycache__/setup.cpython-313.pyc",
        "tools/key.pem",
        "profiles/site.local.yaml",
        "examples/corpus/index.faiss",
        "polder.yaml",
        "state.json",
        "a/b/token",
        "runtime/llama.cpp/server.log",
        "exports/chunks.pkl",
        "tools/cache.pkl",
        "apps/api/node_modules/pkg/.vscode/settings.json",
        "apps/api/node_modules/pkg/.claude/settings.local.json",
        # Polder's own packages inside the bundled Python follow the project rules.
        "runtime/python/Lib/site-packages/polder_sdk/cache.pkl",
        "runtime/python/Lib/site-packages/polder_agent_filesystem/dev.key",
        "runtime/python/Lib/site-packages/polder_sdk-0.1.0.dist-info/cert.pem",
        "runtime/python/lib/python3.13/site-packages/polder_fusion/site.local.yaml",
        # Names are compared without regard to case.
        ".ENV",
        "tools/.Env.Local",
        "Admin-Token",
        "apps/api/node_modules/pkg/.DS_Store",
        "profiles/State.JSON",
        "Models/qwen.GGUF",
        "runtime/python/.GIT/config",
        "Agents/filesystem/Config.yaml",
        "tools/Cache.PKL",
    ],
)
def test_forbidden_reason_rejects(path: str) -> None:
    assert bb.forbidden_reason(path) is not None


@pytest.mark.parametrize(
    "path",
    [
        "bundle.json",
        "Polder.cmd",
        "THIRD-PARTY-LICENSES.md",
        "tools/.env.example",
        "agents/filesystem/agent.yaml",
        "agents/filesystem/Agent.yaml",
        "agents/filesystem/config.example.yaml",
        "agents/filesystem/domains.example.yaml",
        "runtime/python/Lib/site-packages/certifi/cacert.pem",
        "runtime/python/Lib/site-packages/yaml/__pycache__/x.cpython-313.pyc",
        "runtime/python/Lib/site-packages/polder_sdk/__pycache__/bundle.cpython-313.pyc",
        "runtime/python/Lib/site-packages/polder_sdk/bundle.py",
        "runtime/python/Lib/site-packages/polder_sdk-0.1.0.dist-info/RECORD",
        "runtime/python/licenses/openssl-3.5.9/LICENSE",
        "runtime/python/Lib/site-packages/pkg/data/table.json",
        "runtime/llama.cpp/active.json",
        "apps/api/node_modules/pkg/data/x.json",
        "apps/api/dist/main.js",
        "examples/corpus/product-faq.txt",
        "runtime/python/Lib/site-packages/joblib/test/data/joblib_pickle_py35.pkl",
    ],
)
def test_forbidden_reason_allows(path: str) -> None:
    assert bb.forbidden_reason(path) is None


def test_verify_tree_reports_everything_forbidden(tmp_path: Path) -> None:
    _write(tmp_path / "bundle.json", "{}")
    _write(tmp_path / ".env", "SECRET=1")
    _write(tmp_path / "models/m.gguf")
    _write(tmp_path / "apps/api/node_modules/.cache/x")
    problems = bb.verify_tree(tmp_path)
    assert [line.split(":", 1)[0] for line in problems] == [
        ".env",
        "apps/api/node_modules/.cache/x",
        "models/m.gguf",
    ]


def test_build_path_leaks_reads_every_file_binary_safe(tmp_path: Path) -> None:
    bundle, checkout = tmp_path / "bundle", tmp_path / "checkout"
    checkout.mkdir()
    _write(bundle / "a.json", json.dumps({"url": checkout.as_uri()}))
    _write(bundle / "b.json", json.dumps({"path": str(checkout)}))
    _write(bundle / "c.json", '{"path": "elsewhere"}')
    (bundle / "d.bin").write_bytes(b"\x00\x01" + str(checkout).upper().encode() + b"\xff")
    (bundle / "e.dll").write_bytes(b"MZ" + str(checkout).encode("utf-16-le"))
    (bundle / "big.bin").write_bytes(str(checkout).encode() + b"\x00" * 2048)  # over the limit
    found = bb.build_path_leaks(bundle, [checkout], max_size=1024)
    assert found == ["a.json", "b.json", "d.bin", "e.dll"]


def _module(directory: Path) -> Path:
    source = directory / "runtime" / "python" / "Lib" / "site-packages" / "mod.py"
    _write(source, "def where():\n    return __file__\n")
    return source


def test_bytecode_of_an_install_leaks_the_build_folder(tmp_path: Path) -> None:
    import py_compile

    bundle = tmp_path / "bundle"
    py_compile.compile(str(_module(bundle)), doraise=True)
    assert [p.suffix for p in (bundle / "runtime").rglob("*.pyc")] == [".pyc"]
    assert any(leak.endswith(".pyc") for leak in bb.build_path_leaks(bundle, [tmp_path]))


def test_bytecode_as_the_build_compiles_it_names_no_build_folder(tmp_path: Path) -> None:
    import compileall
    import py_compile

    bundle = tmp_path / "bundle"
    _module(bundle)
    python_dir = bundle / bb.PYTHON_DIR
    assert compileall.compile_dir(
        str(python_dir),
        quiet=1,
        force=True,
        stripdir=str(python_dir),
        prependdir=bb.PYTHON_DIR,
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    pyc = next((bundle / "runtime").rglob("*.pyc"))
    assert pyc.read_bytes()[4:8] == (1).to_bytes(4, "little")  # hash-based, unchecked
    assert bb.build_path_leaks(bundle, [tmp_path, bundle]) == []


@pytest.mark.parametrize(
    ("env", "home_checked"),
    [
        ({}, True),
        ({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}, False),
        ({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}, True),
        ({"RUNNER_ENVIRONMENT": "github-hosted"}, True),
    ],
)
def test_leak_folders_skip_home_only_on_a_github_hosted_runner(
    tmp_path: Path, env: dict[str, str], home_checked: bool
) -> None:
    # A GitHub-hosted runner's home (runneradmin, runner) is the account upstream wheels and
    # llama.cpp were built under, so their binaries name it; anywhere else home stays checked.
    root, out, home = tmp_path / "checkout", tmp_path / "out", tmp_path / "home"
    folders = bb.leak_folders(root, out, home=home, env=env)
    assert folders[:2] == [root, out]
    assert (home in folders) is home_checked


def test_a_hosted_runner_still_refuses_the_checkout_path(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    checkout = tmp_path / "checkout"
    (bundle / "leak.txt").write_text(f"built in {checkout}", encoding="utf-8")
    hosted = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}
    folders = bb.leak_folders(checkout, tmp_path / "out", home=tmp_path / "home", env=hosted)
    assert bb.build_path_leaks(bundle, folders) == ["leak.txt"]


def test_leak_needles_cover_slashes_escapes_and_utf16() -> None:
    folder = Path("/home/builder/checkout")
    needles = bb.leak_needles([folder])
    assert str(folder).lower().encode() in needles
    assert str(folder).lower().encode("utf-16-le") in needles


def test_wheel_requirements_pin_each_wheel_to_its_hash(tmp_path: Path) -> None:
    wheel = tmp_path / "polder_sdk-1-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    text = bb.wheel_requirements([wheel])
    digest = hashlib.sha256(b"wheel").hexdigest()
    assert text == f"{wheel.resolve().as_uri()} --hash=sha256:{digest}\n"


def test_scrub_direct_urls_drops_local_file_records_only(tmp_path: Path) -> None:
    local = tmp_path / "polder_sdk-1.dist-info"
    remote = tmp_path / "httpx-1.dist-info"
    for dist, url in ((local, "file:///build/wheels/polder_sdk-1.whl"), (remote, "https://x")):
        _write(dist / "direct_url.json", json.dumps({"url": url}))
        _write(
            dist / "RECORD",
            f"{dist.name}/METADATA,sha256=x,1\n{dist.name}/direct_url.json,sha256=y,2\n",
        )
    assert bb.scrub_direct_urls(tmp_path) == [local.name]
    assert not (local / "direct_url.json").exists()
    assert "direct_url.json" not in (local / "RECORD").read_text(encoding="utf-8")
    assert (remote / "direct_url.json").exists()


@pytest.mark.parametrize(
    ("target", "folder"),
    [
        (_target("windows-x86_64"), "Scripts"),
        (_target("macos-arm64"), "bin"),
        (bb.Target("linux-x86_64", "linux", "x86_64", ("cpu",), ()), "bin"),
    ],
    ids=["windows-x86_64", "macos-arm64", "linux-x86_64"],
)
def test_python_scripts_dir_matches_the_install_layout(target: Any, folder: str) -> None:
    python_dir = Path("runtime") / "python"
    scripts = bb.python_scripts_dir(python_dir, target)
    assert scripts == python_dir / folder
    interpreter_folder = bb.python_executable(python_dir, target).parent
    if target.is_windows:
        assert scripts == interpreter_folder / "Scripts"
    else:
        assert scripts == interpreter_folder


def _install_build(tmp_path: Path, key: str) -> tuple[Any, Path, Path]:
    """A Build with an unpacked interpreter folder, and the interpreter and scripts folder."""
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets[key], "0", tmp_path)
    python_dir = build.bundle / bb.PYTHON_DIR
    python = _write(bb.python_executable(python_dir, build.target))
    packages = python_dir / ("Lib" if build.target.is_windows else "lib/python3.13")
    _write(packages / "site-packages" / ".keep")
    build.work.mkdir(parents=True)
    # Where the install puts launchers: next to python.exe in Scripts, or in the bin folder.
    scripts = python.parent / "Scripts" if build.target.is_windows else python.parent
    return build, python, scripts


def _fake_uv(
    monkeypatch: pytest.MonkeyPatch,
    python: Path,
    scripts: Path,
    *launchers: str,
    calls: list[tuple[list[str], Mapping[str, str] | None]] | None = None,
) -> None:
    """Stand in for uv: write what each step would, and the launchers a package install adds.

    ``calls`` collects every command with the environment it was run with.
    """

    def fake_run(command: list[str], env: Mapping[str, str] | None = None, **_: Any) -> str:
        words = list(command)
        if calls is not None:
            calls.append((words, env))
        if "export" in words:
            _write(Path(words[words.index("--output-file") + 1]), "")
        elif "build" in words:
            _write(Path(words[words.index("--out-dir") + 1]) / "polder_sdk-0-py3-none-any.whl")
        elif "install" in words:
            for name in launchers:
                trampoline = f"#!/bin/sh\n'''exec' '{python}' \"$0\" \"$@\"\n' '''\nimport sys\n"
                _write(scripts / name, trampoline)
        return ""

    monkeypatch.setattr(bb, "_uv", lambda: ["uv"])
    monkeypatch.setattr(bb, "run", fake_run)


@pytest.mark.parametrize("key", ["macos-arm64", "windows-x86_64"])
def test_install_python_packages_removes_the_launchers_it_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    build, python, scripts = _install_build(tmp_path, key)
    _write(scripts / "pip3")  # shipped by the archive
    _fake_uv(monkeypatch, python, scripts, "polder", "jp.py")
    build.install_python_packages(python)
    assert not (scripts / "polder").exists()
    assert not (scripts / "jp.py").exists()
    assert (scripts / "pip3").is_file()
    assert python.is_file()
    assert bb.build_path_leaks(build.bundle, [tmp_path]) == []


def test_install_python_packages_never_lets_uv_compile_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bytecode written during the install names the build folder, and check_tree refuses it.
    monkeypatch.setenv("UV_COMPILE_BYTECODE", "1")
    build, python, scripts = _install_build(tmp_path, "macos-arm64")
    calls: list[tuple[list[str], Mapping[str, str] | None]] = []
    _fake_uv(monkeypatch, python, scripts, "polder", calls=calls)
    build.install_python_packages(python)
    assert calls
    for command, env in calls:
        assert env is not None, command
        # uv 0.11.22 stops with "'--no-compile-bytecode' cannot be used with
        # '--compile-bytecode'" when the variable is set to any value, "0" included.
        assert "UV_COMPILE_BYTECODE" not in {name.upper() for name in env}, command
        assert env["UV_PYTHON_DOWNLOADS"] == "never", command
    installs = [command for command, _ in calls if "pip" in command and "install" in command]
    assert len(installs) == 2
    # The flag wins over a uv config `compile-bytecode`.
    for command in installs:
        assert "--no-compile-bytecode" in command, command
    # The build machine's own environment is left alone.
    assert os.environ["UV_COMPILE_BYTECODE"] == "1"


def test_install_python_packages_refuses_a_missing_scripts_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build, python, scripts = _install_build(tmp_path, "windows-x86_64")
    assert not scripts.exists()
    _fake_uv(monkeypatch, python, scripts)
    with pytest.raises(bb.BuildError, match="after the install"):
        build.install_python_packages(python)


def _pnpm_package(base: Path, bins: Any, *files: str) -> Path:
    """An unpacked pnpm tarball: ``package/package.json`` with ``bins`` and the given files."""
    package = base / "package"
    _write(package / "package.json", json.dumps({"name": "pnpm", "bin": bins}))
    for name in files:
        _write(package / name, "// pnpm")
    return package


def test_pnpm_script_follows_the_bin_field(tmp_path: Path) -> None:
    # pnpm 11 is ESM: its bin is a .mjs, and the field, not a fixed path, says where.
    bins = {"pn": "bin/pnpm.mjs", "pnpm": "bin/pnpm.mjs", "pnpx": "bin/pnpx.mjs"}
    package = _pnpm_package(tmp_path / "dict", bins, "bin/pnpm.mjs", "bin/pnpx.mjs")
    assert bb.pnpm_script(package) == (package / "bin" / "pnpm.mjs").resolve()
    package = _pnpm_package(tmp_path / "string", "./bin/pnpm.cjs", "bin/pnpm.cjs")
    assert bb.pnpm_script(package) == (package / "bin" / "pnpm.cjs").resolve()


@pytest.mark.parametrize(
    ("bins", "message"),
    [
        ({"pnpm": "../escape.mjs"}, "leaves the package folder"),
        ("../escape.mjs", "leaves the package folder"),
        ({"pnpm": "."}, "not a file"),
        ({"pnpm": "bin/missing.mjs"}, "not a file"),
        ({"pnpm": "bin"}, "not a file"),
        ({"pnpx": "bin/pnpx.mjs"}, "names no `bin`"),
        (None, "names no `bin`"),
        ({"pnpm": 1}, "names no `bin`"),
    ],
)
def test_pnpm_script_refuses_a_bin_outside_the_package_or_missing(
    tmp_path: Path, bins: Any, message: str
) -> None:
    _write(tmp_path / "escape.mjs", "// outside the package")
    package = _pnpm_package(tmp_path, bins, "bin/pnpx.mjs")
    with pytest.raises(bb.BuildError, match=message):
        bb.pnpm_script(package)


def test_pnpm_script_refuses_an_absolute_bin(tmp_path: Path) -> None:
    outside = _write(tmp_path / "elsewhere" / "pnpm.mjs")
    package = _pnpm_package(tmp_path / "pnpm", {"pnpm": str(outside.resolve())})
    with pytest.raises(bb.BuildError, match="leaves the package folder"):
        bb.pnpm_script(package)


def _pnpm_tarball(path: Path, manifest: dict[str, Any]) -> Path:
    """A .tgz shaped like npm's: everything under ``package/``."""
    source = path.parent / "tarball-source" / "package"
    _write(source / "package.json", json.dumps(manifest))
    _write(source / "bin" / "pnpm.mjs", "// pnpm")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        tf.add(source, arcname="package")
    return path


def test_unpack_pnpm_checks_the_unpacked_release(tmp_path: Path) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0", tmp_path / "out")
    pin = config.pnpm.pin
    good = {"name": "pnpm", "version": "11.0.0", "bin": {"pnpm": "bin/pnpm.mjs"}}
    archive = _pnpm_tarball(tmp_path / "good" / pin.name, good)
    package = build.unpack_pnpm({pin.name: archive})
    assert package == build.work / "unpack-pnpm" / "package"
    assert bb.pnpm_script(package) == (package / "bin" / "pnpm.mjs").resolve()
    # The verified bytes are another release than bundle.yaml says: a stale integrity.
    stale = _pnpm_tarball(tmp_path / "stale" / pin.name, {**good, "version": "10.0.0"})
    with pytest.raises(bb.BuildError, match=r"holds 'pnpm' '10\.0\.0', not pnpm 11\.0\.0"):
        build.unpack_pnpm({pin.name: stale})


@pytest.mark.parametrize(
    "manifest",
    [{"name": "pnpm", "version": "1.0.1"}, {"name": "not-pnpm", "version": "1.0.0"}, {}],
)
def test_check_pnpm_package_refuses_another_package(
    tmp_path: Path, manifest: dict[str, Any]
) -> None:
    _write(tmp_path / "package.json", json.dumps(manifest))
    with pytest.raises(bb.BuildError, match=r"not pnpm 1\.0\.0"):
        bb.check_pnpm_package(tmp_path, "1.0.0")
    _write(tmp_path / "package.json", json.dumps({"name": "pnpm", "version": "1.0.0"}))
    bb.check_pnpm_package(tmp_path, "1.0.0")


@pytest.mark.parametrize("key", ["macos-arm64", "windows-x86_64"])
def test_build_node_apps_runs_the_pinned_pnpm_with_the_bundled_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    for name in [name for name in os.environ if "corepack" in name.lower()]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", str(tmp_path / "system-bin"))
    # A build machine that would let pnpm switch versions, or check for updates.
    monkeypatch.setenv("PNPM_CONFIG_PM_ON_FAIL", "download")
    monkeypatch.setenv("PNPM_CONFIG_UPDATE_NOTIFIER", "true")
    root = tmp_path / "repo"
    index = _write(root / bb.WEB_BUILD / "index.html", "<!doctype html>")
    os.utime(index, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
    config = bb.parse_config(_config())
    build = bb.Build(root, config, config.targets[key], "0", tmp_path / "out")
    build_node = tmp_path / "work" / "node"
    node = _write(bb.node_executable(build_node, build.target))
    package = _pnpm_package(tmp_path / "work" / "unpack-pnpm", {"pnpm": "bin/pnpm.mjs"})
    script = _write(package / "bin" / "pnpm.mjs", "// pnpm").resolve()
    calls: list[tuple[list[str], Mapping[str, str] | None]] = []

    def fake_run(command: list[str], env: Mapping[str, str] | None = None, **_: Any) -> str:
        calls.append((list(command), env))
        return "v24.0.0\n" if command[-1] == "--version" else ""

    monkeypatch.setattr(bb, "run", fake_run)
    monkeypatch.setattr(bb.Build, "assemble_api", lambda self, deployed: None)
    build.build_node_apps(build_node, package)

    check = [str(node), str(root / bb.WEB_PRECOMPRESS_SCRIPT), "--check"]
    check += [str(build.bundle / bb.WEB_BUILD)]
    # The compressed variants are verified last, on the copied folder, with the build's Node.
    assert calls[-1][0] == check
    pnpm_calls = [command for command, _env in calls[:-1] if command[-1] != "--version"]
    assert pnpm_calls
    assert pnpm_calls[0][:4] == [str(node), str(script), "install", "--frozen-lockfile"]
    assert all(command[:2] == [str(node), str(script)] for command in pnpm_calls)
    deploys = [command for command in pnpm_calls if "deploy" in command]
    assert len(deploys) == 1
    assert "--frozen-lockfile" in deploys[0]
    for command, env in calls:
        assert env is not None
        assert env["PATH"].split(os.pathsep)[0] == str(node.parent)
        assert not [arg for arg in command if "corepack" in arg.lower()], command
        assert not [k for k, v in env.items() if "corepack" in f"{k}={v}".lower()], command
        # pnpm refuses another packageManager version instead of downloading it, and does not
        # ask the registry for a newer pnpm; the build machine's own setting does not count.
        settings = {k: v for k, v in env.items() if k.lower().startswith("pnpm_config_")}
        assert settings == {
            "pnpm_config_pm_on_fail": "error",
            "pnpm_config_update_notifier": "false",
        }, command
    copied = build.bundle / bb.WEB_BUILD / "index.html"
    assert copied.stat().st_mtime_ns == index.stat().st_mtime_ns


def test_copy_tree_keeps_mtimes_only_when_asked(tmp_path: Path) -> None:
    source = tmp_path / "src"
    stamp = 1_700_000_000_123_456_789
    for name in ("app.js", "app.js.br", "app.js.gz"):
        path = _write(source / name, name)
        os.utime(path, ns=(stamp, stamp))
    kept = tmp_path / "kept"
    assert bb.copy_tree(source, kept, keep_mtime=True) == 3
    assert {(kept / n).stat().st_mtime_ns for n in ("app.js", "app.js.br", "app.js.gz")} == {
        source.joinpath("app.js").stat().st_mtime_ns
    }
    # The default stays as it was: a copy is stamped when it is written.
    plain = tmp_path / "plain"
    bb.copy_tree(source, plain)
    assert (plain / "app.js").stat().st_mtime_ns != stamp


def test_build_node_apps_fails_when_the_compressed_web_files_do_not_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    _write(root / bb.WEB_BUILD / "index.html", "<!doctype html>")
    config = bb.parse_config(_config())
    build = bb.Build(root, config, config.targets["macos-arm64"], "0", tmp_path / "out")
    build_node = tmp_path / "work" / "node"
    _write(bb.node_executable(build_node, build.target))
    package = _pnpm_package(tmp_path / "work" / "unpack-pnpm", {"pnpm": "bin/pnpm.mjs"})
    _write(package / "bin" / "pnpm.mjs", "// pnpm")

    def fake_run(command: list[str], **_: Any) -> str:
        if "--check" in command:
            raise bb.BuildError("`node precompress.mjs --check` failed (1)")
        return "v24.0.0\n" if command[-1] == "--version" else ""

    monkeypatch.setattr(bb, "run", fake_run)
    monkeypatch.setattr(bb.Build, "assemble_api", lambda self, deployed: None)
    with pytest.raises(bb.BuildError, match="--check"):
        build.build_node_apps(build_node, package)


# ---------------------------------------------------------------------------
# bundle.json and the license section
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "python", "node"),
    [
        ("windows-x86_64", "runtime/python/python.exe", "runtime/node/node.exe"),
        ("macos-arm64", "runtime/python/bin/python3", "runtime/node/bin/node"),
    ],
)
def test_bundle_marker_validates_with_detect_bundle(
    tmp_path: Path, key: str, python: str, node: str
) -> None:
    target = _target(key)
    bb.write_json(tmp_path / "bundle.json", bb.bundle_marker("0.1.0b1", target))
    found = detect_bundle(tmp_path, platform=target.os)
    assert found.problem == ""
    assert found.bundle is not None
    assert found.bundle.release == "0.1.0b1"
    assert found.bundle.python == tmp_path / python
    assert found.bundle.node == tmp_path / node
    assert found.bundle.llama_cpp_dir == tmp_path / "runtime" / "llama.cpp"
    program = "tesseract.exe" if target.is_windows else "tesseract"
    assert found.bundle.tesseract == tmp_path / "runtime" / "tesseract" / program
    app = found.bundle.node_app("@polder-ai/api")
    assert app is not None
    assert app.main == tmp_path / "apps" / "api" / "dist" / "main.js"
    # The paths bundle.py derives are the ones the build fills.
    assert bb.python_executable(tmp_path / bb.PYTHON_DIR, target) == tmp_path / python
    assert bb.node_executable(tmp_path / bb.NODE_DIR, target) == tmp_path / node


def test_runtime_sources_and_the_bundle_license_section(tmp_path: Path) -> None:
    raw = _config(llama_cpp={"license": "MIT", "license_files": ["LICENSE"]})
    raw["node"]["license_files"] = ["LICENSE", "README.md"]
    config = bb.parse_config(raw)
    target = config.targets["windows-x86_64"]
    _write(tmp_path / "runtime/node/LICENSE")
    _write(tmp_path / "runtime/llama.cpp/b1-windows-x86_64-cpu/LICENSE")
    for name in ("tesseract-5.5.6", "zlib-1.4"):
        _write(tmp_path / f"runtime/tesseract/licenses/{name}/LICENSE")
    llama = [("cpu", "b1-windows-x86_64-cpu", _pin(b"llama", name="llama.zip"))]
    library = bb.LibraryLicense(
        name="OpenSSL",
        version="3.5.9",
        license="Apache-2.0",
        targets=("windows-x86_64",),
        file="openssl-3.5.9/LICENSE",
        source="https://github.com/openssl/openssl/raw/openssl-3.5.9/LICENSE.txt",
        sha256=SHA_A,
    )
    build = {"commit": "abc123", "dirty": True}
    sources = bb.runtime_sources(
        tmp_path, config, target, llama, [library], build, ocr_compiler="MSVC 19.50"
    )
    assert sources["build"] == build
    assert sources["cpython_libraries"] == [
        {
            "name": "OpenSSL",
            "version": "3.5.9",
            "license": "Apache-2.0",
            "license_file": "runtime/python/licenses/openssl-3.5.9/LICENSE",
            "source": library.source,
        }
    ]
    assert [c["name"] for c in sources["components"]] == [
        "CPython (python-build-standalone)",
        "Node.js",
        "llama.cpp (cpu)",
        "Tesseract",
        "leptonica (linked into Tesseract)",
        "libpng (linked into Tesseract)",
        "zlib (linked into Tesseract)",
        "Tesseract language data (eng)",
        "Tesseract language data (nld)",
    ]
    by_name = {component["name"]: component for component in sources["components"]}
    tesseract = by_name["Tesseract"]
    assert tesseract["compiled_with"] == "MSVC 19.50"
    assert tesseract["source"] == f"https://github.com/o/r/archive/{'c' * 40}.tar.gz"
    zlib = by_name["zlib (linked into Tesseract)"]
    assert zlib["license_files"] == ["runtime/tesseract/licenses/zlib-1.4/LICENSE"]
    dutch = by_name["Tesseract language data (nld)"]
    assert dutch["path"] == "runtime/tesseract/tessdata/nld.traineddata"
    assert dutch["source"] == f"https://github.com/o/data/raw/{'d' * 40}/nld.traineddata"
    assert dutch["license_files"] == ["runtime/tesseract/licenses/tesseract-5.5.6/LICENSE"]
    assert sources["components"][1]["license_files"] == ["runtime/node/LICENSE"]
    assert sources["components"][2]["version"] == "b1"

    data = json.loads(json.dumps(sources))
    runtimes = tpl.parse_bundle_sources(data)
    libraries = tpl.parse_bundle_libraries(data)
    section = tpl.render_bundle_section(runtimes, libraries, tpl.bundle_build_line(data))
    assert section.startswith("## Bundled runtimes\n")
    assert "| Node.js | 24.0.0 |" in section
    assert "`runtime/llama.cpp/b1-windows-x86_64-cpu/LICENSE`" in section
    assert SHA_A in section
    assert "| zlib (linked into Tesseract) | 1.4 |" in section
    assert "### Libraries linked into CPython" in section
    assert "| OpenSSL | 3.5.9 | Apache-2.0 | `runtime/python/licenses/openssl-3.5.9/LICENSE` |" in (
        section
    )
    assert "Built from commit `abc123` with local changes" in section


def test_parse_bundle_sources_refuses_another_shape() -> None:
    with pytest.raises(ValueError, match="components"):
        tpl.parse_bundle_sources({"runtimes": []})
    with pytest.raises(ValueError, match="name"):
        tpl.parse_bundle_sources({"components": [{"version": "1"}]})


def test_licenses_for_a_bundle_append_the_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle, root = tmp_path / "bundle", tmp_path / "root"
    _write(root / tpl.OUTPUT_NAME, "committed")
    site = bundle / "runtime/python/Lib/site-packages"
    site.mkdir(parents=True)
    sources = {"components": [{"name": "Node.js", "version": "24", "path": "runtime/node"}]}
    _write(bundle / "runtime/sources.json", json.dumps(sources))
    seen: dict[str, Any] = {}

    def fake_generate(root_: Path, paths: Any, *, with_node: bool, previous_text: str) -> str:
        seen.update(root=root_, paths=paths, with_node=with_node, previous=previous_text)
        return "# Third-party licenses\n"

    monkeypatch.setattr(tpl, "generate", fake_generate)
    assert tpl.main(["--root", str(root), "--bundle", str(bundle), "--no-node"]) == 0
    text = (bundle / tpl.OUTPUT_NAME).read_text(encoding="utf-8")
    assert text.startswith("# Third-party licenses\n\n## Bundled runtimes\n")
    assert seen == {
        "root": root.resolve(),
        "paths": [str(site.resolve())],
        "with_node": False,
        "previous": "committed",
    }
    assert (root / tpl.OUTPUT_NAME).read_text(encoding="utf-8") == "committed"


def test_licenses_bundle_option_takes_no_check(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        tpl.main(["--bundle", str(tmp_path), "--check"])
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# The ZIP
# ---------------------------------------------------------------------------


def _tree(root: Path) -> Path:
    _write(root / "Polder.command", "#!/bin/sh\n")
    _write(root / "bundle.json", "{}")
    _write(root / "tools/run-all.py")
    _write(root / "a/B.txt")
    _write(root / "a/a.txt")
    return root


def test_write_zip_is_deterministic_sorted_and_sets_modes(tmp_path: Path) -> None:
    tree = _tree(tmp_path / "tree")
    first, second = tmp_path / "1.zip", tmp_path / "2.zip"
    bb.write_zip(tree, first, epoch=1_700_000_000, executables=("Polder.command",))
    os.utime(tree / "a/a.txt", (1_000_000_000, 1_000_000_000))
    bb.write_zip(tree, second, epoch=1_700_000_000, executables=("Polder.command",))
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as zf:
        names = zf.namelist()
        assert names == sorted(names, key=str.encode)
        assert names == ["Polder.command", "a/B.txt", "a/a.txt", "bundle.json", "tools/run-all.py"]
        for entry in zf.infolist():
            assert entry.create_system == 3
            assert entry.date_time == (2023, 11, 14, 22, 13, 20)
            mode = entry.external_attr >> 16
            assert stat.S_ISREG(mode)
            expected = 0o755 if entry.filename == "Polder.command" else 0o644
            if os.name == "nt" or entry.filename == "Polder.command":
                assert stat.S_IMODE(mode) == expected
    assert bb.write_checksum(first).read_text(encoding="utf-8") == (
        f"{hashlib.sha256(first.read_bytes()).hexdigest()}  1.zip\n"
    )


def test_zip_timestamp_never_predates_1980() -> None:
    assert bb.zip_timestamp(0) == (1980, 1, 1, 0, 0, 0)


def test_source_date_epoch_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    assert bb.source_date_epoch(REPO_ROOT) == 1_700_000_000
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "soon")
    with pytest.raises(bb.BuildError):
        bb.source_date_epoch(REPO_ROOT)


def _symlink_or_skip(link: Path, target: str) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this machine cannot create symlinks")


def test_write_zip_keeps_links_inside_and_refuses_links_outside(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    _write(tree / "runtime/python/bin/python3.13", "binary")
    _symlink_or_skip(tree / "runtime/python/bin/python3", "python3.13")
    archive = tmp_path / "ok.zip"
    bb.write_zip(tree, archive, epoch=1_700_000_000)
    with zipfile.ZipFile(archive) as zf:
        link = zf.getinfo("runtime/python/bin/python3")
        assert stat.S_ISLNK(link.external_attr >> 16)
        assert zf.read(link) == b"python3.13"
    (tree / "runtime/python/bin/escape").symlink_to("../../../../outside")
    with pytest.raises(bb.BuildError, match="links outside"):
        bb.write_zip(tree, tmp_path / "bad.zip", epoch=1_700_000_000)
    assert not (tmp_path / "bad.zip").exists()


def test_long_paths_flags_what_windows_may_not_unpack(tmp_path: Path) -> None:
    fits = "a/" + "b" * (bb.WINDOWS_MAX_RELATIVE - 2)
    too_long = "c/" + "d" * (bb.WINDOWS_MAX_RELATIVE - 1)
    _write(tmp_path / fits)
    try:
        _write(tmp_path / too_long)
    except OSError:
        pytest.skip("this machine cannot create long paths")
    assert bb.long_paths(tmp_path) == [too_long]


def test_the_longest_allowed_path_unpacks_under_the_reserved_prefix(tmp_path: Path) -> None:
    # A path of the budget, unpacked into a folder of the reserved length, stays below MAX_PATH
    # even without long-path support: the arithmetic the Windows check relies on.
    relative = "runtime/" + "n" * (bb.WINDOWS_MAX_RELATIVE - len("runtime/"))
    source = tmp_path / "s"
    _write(source / relative, "x")
    archive = tmp_path / "z.zip"
    bb.write_zip(source, archive, epoch=1_700_000_000)
    base = str(tmp_path / "x")
    padding = bb.WINDOWS_EXTRACT_PREFIX - len(base) - 1  # the separator after the folder
    if padding < 1:
        pytest.skip("the temporary folder is already longer than the reserved prefix")
    folder = Path(base + "p" * padding)
    assert len(str(folder)) + 1 == bb.WINDOWS_EXTRACT_PREFIX
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(folder)
    unpacked = folder / relative
    assert unpacked.read_text(encoding="utf-8") == "x"
    assert len(str(unpacked)) <= bb.WINDOWS_MAX_PATH - 1


# ---------------------------------------------------------------------------
# node_modules
# ---------------------------------------------------------------------------


def _package(directory: Path, name: str, **fields: Any) -> None:
    _write(directory / "package.json", json.dumps({"name": name, "version": "1.0.0", **fields}))


def test_prune_node_modules_keeps_production_and_drops_the_rest(tmp_path: Path) -> None:
    app = tmp_path / "api"
    nm = app / "node_modules"
    _package(
        app,
        "@polder-ai/api",
        dependencies={"a": "1", "@s/b": "1", "orm": "1"},
        optionalDependencies={"missing-optional": "1"},
        devDependencies={"jest": "1", "typescript": "1"},
    )
    _package(nm / "a", "a", dependencies={"c": "1"})
    _package(nm / "c", "c")
    _package(nm / "@s/b", "@s/b", dependencies={"c": "2"}, peerDependencies={"peer": "1"})
    _package(nm / "@s/b/node_modules/c", "c")
    _package(nm / "peer", "peer")
    _package(
        nm / "orm",
        "orm",
        peerDependencies={"ts-node": "1"},
        peerDependenciesMeta={"ts-node": {"optional": True}},
    )
    _package(nm / "ts-node", "ts-node", dependencies={"acorn": "1"})
    _package(nm / "acorn", "acorn")
    _package(nm / "jest", "jest")
    _package(nm / "typescript", "typescript")
    _package(nm / "@dev/only", "@dev/only")
    _write(nm / ".bin/tsc.cmd")
    _write(nm / ".modules.yaml")
    _write(nm / "@s/b/node_modules/.bin/x")

    assert bb.dev_only_dependencies(app) == ["jest", "typescript"]
    removed = bb.prune_node_modules(app)

    assert sorted(removed) == [
        "node_modules/@dev/only",
        "node_modules/acorn",
        "node_modules/jest",
        "node_modules/ts-node",
        "node_modules/typescript",
    ]
    kept = sorted(p.parent.relative_to(nm).as_posix() for p in nm.rglob("package.json"))
    assert kept == ["@s/b", "@s/b/node_modules/c", "a", "c", "orm", "peer"]
    assert not (nm / ".bin").exists()
    assert not (nm / ".modules.yaml").exists()
    assert not (nm / "@s/b/node_modules/.bin").exists()
    assert not (nm / "@dev").exists()
    assert bb.dev_only_dependencies(app) == []


def test_prune_node_modules_fails_on_a_missing_required_package(tmp_path: Path) -> None:
    _package(tmp_path, "app", dependencies={"absent": "1"})
    (tmp_path / "node_modules").mkdir()
    with pytest.raises(bb.BuildError, match="absent"):
        bb.prune_node_modules(tmp_path)


def test_compiled_shared_types_points_at_javascript() -> None:
    manifest = {
        "name": "@polder-ai/shared-types",
        "version": "1",
        "license": "Apache-2.0",
        "type": "module",
        "scripts": {"build": "tsc"},
        "devDependencies": {"typescript": "1"},
        "main": "src/index.ts",
        "types": "src/index.ts",
    }
    assert bb.compiled_shared_types(manifest) == {
        "name": "@polder-ai/shared-types",
        "version": "1",
        "license": "Apache-2.0",
        "type": "module",
        "main": "dist/index.js",
    }


def test_bundled_app_manifest_names_versions_not_build_machine_paths(tmp_path: Path) -> None:
    checkout = "file:///" + "build-machine/checkout/packages/shared-types"
    deployed = {
        "name": "@polder-ai/api",
        "version": "0.1.0",
        "private": True,
        "scripts": {"dev": "nest start --watch", "start": "node dist/main.js"},
        "dependencies": {
            "@polder-ai/shared-types": f"@polder-ai/shared-types@{checkout}",
            "@polder-ai/other": "workspace:*",
            "rxjs": "^7.8.1",
        },
        "devDependencies": {"typescript": "~6.0.3"},
    }
    _package(tmp_path / "node_modules/@polder-ai/shared-types", "@polder-ai/shared-types")
    _package(tmp_path / "node_modules/@polder-ai/other", "@polder-ai/other", version="2.0.0")
    manifest = bb.bundled_app_manifest(deployed, tmp_path)
    assert manifest == {
        "name": "@polder-ai/api",
        "version": "0.1.0",
        "private": True,
        "dependencies": {
            "@polder-ai/shared-types": "1.0.0",
            "@polder-ai/other": "2.0.0",
            "rxjs": "^7.8.1",
        },
    }
    # The dev check still sees the development dependencies of the deployed manifest.
    _package(tmp_path / "node_modules/typescript", "typescript")
    assert bb.dev_only_dependencies(tmp_path, deployed) == ["typescript"]


def test_uv_commands_lists_the_services_and_pipelines_of_run_all() -> None:
    commands = bb.uv_commands(REPO_ROOT)
    assert {"polder-fusion", "polder-rerank", "polder-filesystem-server"} <= set(commands)
    assert "polder-filesystem-pipeline" in commands


def test_main_refuses_to_build_another_target(capsys: pytest.CaptureFixture[str]) -> None:
    other = "macos-arm64" if bb.host_target() != "macos-arm64" else "windows-x86_64"
    assert bb.main(["--target", other]) == 1
    assert f"build the {other} bundle on {other}" in capsys.readouterr().err


def test_the_windows_launcher_pauses_only_after_a_failed_start() -> None:
    # `Polder.cmd status` exits non-zero when Polder is stopped; a terminal must not get a
    # "Press any key" prompt for that. A failed double-click start still keeps its window open.
    script = (REPO_ROOT / "deploy" / "bundle" / "Polder.cmd").read_text(encoding="utf-8")
    pauses = [
        line.strip()
        for line in script.splitlines()
        if re.search(r"\bpause\b", line) and not line.strip().lower().startswith("rem")
    ]
    assert pauses == ["pause", 'if not "%POLDER_EXIT%"=="0" if defined POLDER_COMMAND pause']


def test_default_release_adds_the_short_commit_to_a_local_build() -> None:
    version = bb.default_release(REPO_ROOT)
    assert re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", version)
    commit = "4fee4732e3b1c0ffee00000000000000000000aa"
    assert bb.default_release(REPO_ROOT, commit) == f"{version}+4fee473"


def test_main_stops_before_the_build_without_the_workspace_packages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_find_spec = bb.importlib.util.find_spec

    def find_spec(name: str, *args: Any) -> Any:
        return None if name == "polder_sdk" else real_find_spec(name, *args)

    def no_build(self: Any) -> Any:
        raise AssertionError("the build must not start")

    monkeypatch.setattr(bb.importlib.util, "find_spec", find_spec)
    monkeypatch.setattr(bb.Build, "run", no_build)
    assert bb.main([]) == 1
    err = capsys.readouterr().err
    assert "polder_sdk cannot be imported" in err
    assert "uv run --no-sync python tools/build-bundle.py" in err


# ---------------------------------------------------------------------------
# License texts of CPython's linked libraries
# ---------------------------------------------------------------------------


def test_every_library_of_the_manifest_has_its_text() -> None:
    licenses = bb.load_cpython_licenses()
    assert bb.cpython_license_problems(licenses, bb.CPYTHON_LICENSES.parent) == []
    assert {"windows-x86_64", "macos-arm64"} <= set(licenses.targets)
    for key in ("windows-x86_64", "macos-arm64"):
        names = {library.name for library in licenses.for_target(key)}
        assert {"OpenSSL", "SQLite", "libffi", "bzip2", "xz (liblzma)", "Expat"} <= names
        assert {"mpdecimal", "Tcl", "Tk"} <= names
    for library in licenses.libraries:
        assert library.source.startswith("https://")
        assert (bb.CPYTHON_LICENSES.parent / library.file).read_text(encoding="utf-8").strip()


def test_the_license_manifest_covers_the_pinned_cpython() -> None:
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    licenses = bb.load_cpython_licenses()
    assert (licenses.pbs_release, licenses.cpython) == (
        config.python.release,
        config.python.version,
    )
    for key in ("windows-x86_64", "macos-arm64"):
        libraries = bb.checked_cpython_licenses(config, config.targets[key])
        assert libraries == licenses.for_target(key)


def _license_manifest(base: Path, **overrides: Any) -> Path:
    _write(base / "openssl-3.5.9" / "LICENSE", "Apache License")
    digest = hashlib.sha256(b"Apache License").hexdigest()
    raw: dict[str, Any] = {
        "pbs_release": "20990101",
        "cpython": "3.13.1",
        "targets": ["windows-x86_64"],
        "libraries": [
            {
                "name": "OpenSSL",
                "version": "3.5.9",
                "license": "Apache-2.0",
                "targets": ["windows-x86_64"],
                "file": "openssl-3.5.9/LICENSE",
                "source": "https://github.com/openssl/openssl/raw/openssl-3.5.9/LICENSE.txt",
                "sha256": digest,
            }
        ],
    }
    raw.update(overrides)
    path = base / "manifest.yaml"
    _write(path, json.dumps(raw))  # JSON is YAML
    return path


def test_the_build_refuses_a_missing_or_changed_license_text(tmp_path: Path) -> None:
    config = bb.parse_config(_config())
    target = config.targets["windows-x86_64"]
    path = _license_manifest(tmp_path)
    assert [lib.name for lib in bb.checked_cpython_licenses(config, target, path)] == ["OpenSSL"]
    (tmp_path / "openssl-3.5.9" / "LICENSE").write_text("changed", encoding="utf-8")
    with pytest.raises(bb.BuildError, match="differs from its sha256"):
        bb.checked_cpython_licenses(config, target, path)
    (tmp_path / "openssl-3.5.9" / "LICENSE").unlink()
    with pytest.raises(bb.BuildError, match="missing"):
        bb.checked_cpython_licenses(config, target, path)


def test_the_build_refuses_a_target_or_pin_the_licenses_do_not_cover(tmp_path: Path) -> None:
    config = bb.parse_config(_config())
    path = _license_manifest(tmp_path)
    with pytest.raises(bb.BuildError, match="lists no license texts"):
        bb.checked_cpython_licenses(config, config.targets["macos-arm64"], path)
    stale = _license_manifest(tmp_path, cpython="3.12.0")
    with pytest.raises(bb.BuildError, match="collect the license texts"):
        bb.checked_cpython_licenses(config, config.targets["windows-x86_64"], stale)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda raw: raw["libraries"][0].update(file="../LICENSE"), "file"),
        (lambda raw: raw["libraries"][0].update(file="openssl/COPYING"), "file"),
        (lambda raw: raw["libraries"][0].update(targets=["beos"]), "targets"),
        (lambda raw: raw["libraries"][0].update(sha256="x"), "sha256"),
        (lambda raw: raw["libraries"][0].pop("source"), "required"),
        (lambda raw: raw.update(targets=["windows-x86_64", "macos-arm64"]), "no library"),
    ],
)
def test_parse_cpython_licenses_refuses(change: Any, message: str, tmp_path: Path) -> None:
    raw = json.loads(_license_manifest(tmp_path).read_text(encoding="utf-8"))
    change(raw)
    with pytest.raises(bb.BuildError, match=message):
        bb.parse_cpython_licenses(raw)


# ---------------------------------------------------------------------------
# Build from a commit
# ---------------------------------------------------------------------------


def test_git_state_reports_the_commit_and_local_changes(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    assert bb.git_state(tmp_path) == ("", ["not a git checkout"])
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path / "a.txt")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "a"], cwd=tmp_path, check=True)
    commit, changes = bb.git_state(tmp_path)
    assert len(commit) == 40
    assert changes == []
    _write(tmp_path / "untracked.txt")
    assert bb.git_state(tmp_path)[1] == ["?? untracked.txt"]


def test_main_refuses_a_checkout_with_local_changes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bb, "host_target", lambda: "windows-x86_64")
    monkeypatch.setattr(bb, "git_state", lambda _root: ("abc", [" M tools/run-all.py"]))
    ran: list[Any] = []
    monkeypatch.setattr(bb.Build, "run", lambda self: ran.append(self))
    assert bb.main(["--target", "windows-x86_64"]) == 1
    err = capsys.readouterr().err
    assert "--allow-dirty" in err
    assert "M tools/run-all.py" in err
    assert ran == []


def test_a_dirty_build_says_so_in_its_name(tmp_path: Path) -> None:
    config = bb.parse_config(_config())
    target = config.targets["windows-x86_64"]
    clean = bb.Build(REPO_ROOT, config, target, "0.1", tmp_path, commit="abc")
    dirty = bb.Build(REPO_ROOT, config, target, "0.1", tmp_path, commit="abc", dirty=True)
    assert clean.name == "polder-0.1-windows-x86_64"
    assert dirty.name == "polder-0.1-windows-x86_64-dirty"
    assert dirty.archive.name == "polder-0.1-windows-x86_64-dirty.zip"


def test_the_build_constraints_pin_the_backend_with_hashes() -> None:
    text = bb.BUILD_CONSTRAINTS.read_text(encoding="utf-8")
    pins = [line.split()[0] for line in text.splitlines() if line and line[0].isalpha()]
    assert any(pin.startswith("hatchling==") for pin in pins)
    assert all("==" in pin for pin in pins)
    assert text.count("--hash=sha256:") >= len(pins)


# ---------------------------------------------------------------------------
# Pruning (issue #305): fewer files, and never a license
# ---------------------------------------------------------------------------


def _shipped_prune() -> Any:
    return bb.load_config(TOOLS_DIR / "bundle.yaml").prune


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("torch/include", "torch/include", True),
        ("Torch/Include", "torch/include", True),
        ("torch/include/c10", "torch/include", False),
        ("a/torch/include", "torch/include", False),
        ("lib/python3.13/test", "lib/python3.*/test", True),
        ("lib/python3.13/x/test", "lib/python3.*/test", False),
        ("a/b/date-fns/_lib/test.js", "**/date-fns/_lib/test.*", True),
        ("date-fns/_lib/test.js", "**/date-fns/_lib/test.*", True),
        ("date-fns/_lib/other.js", "**/date-fns/_lib/test.*", False),
        ("a/b", "*", False),
    ],
)
def test_path_matches_anchors_at_the_root_and_stops_at_a_slash(
    path: str, pattern: str, expected: bool
) -> None:
    assert bb.path_matches(path, pattern) is expected


def test_the_shipped_prune_rules_cover_every_folder_and_keep_the_licenses() -> None:
    rules = _shipped_prune()
    for scope in (rules.python, rules.site_packages, rules.node_modules):
        assert not scope.is_empty()
    for name in (
        "LICENSE",
        "LICENSE.md",
        "LICENCE.txt",
        "license.txt",
        "NOTICE",
        "COPYING",
        "Readme.md",
        "AUTHORS",
    ):
        assert bb._name_matches(name, rules.keep), name
    assert rules.smoke_imports
    # What a runtime may still build or compile with is not pruned: triton and the CUDA packages.
    patterns = [*rules.python.dirs, *rules.site_packages.dirs, *rules.site_packages.dir_names]
    assert not [p for p in patterns if "triton" in p or "nvidia" in p]
    # Nothing in Python's or the gateway's own code is named by a rule.
    assert not [p for p in rules.node_modules.files if p.endswith((".js", ".cjs", ".mjs", ".json"))]
    assert not [p for p in rules.site_packages.files if p.endswith((".py", ".so", ".pyd", ".pth"))]


def test_prune_site_packages_drops_headers_tests_and_stubs_and_keeps_the_licenses(
    tmp_path: Path,
) -> None:
    sites = tmp_path / "site-packages"
    for dropped in (
        "torch/include/ATen/ATen.h",
        "torch/include/c10/test/x.cpp",
        "numpy/_core/include/numpy/npy_math.h",
        "numpy/_core/tests/test_a.py",
        "numpy/_core/tests/data/x.npy",
        "scipy/stats/tests/test_b.py",
        "sympy/Tests/test_c.py",
        "attr/__init__.pyi",
        "pkg/py.typed.pyi",
    ):
        _write(sites / dropped)
    kept = {
        "torch/__init__.py",
        "torch/lib/torch_cpu.dll",
        "torch/_C/__init__.cpython-313.so",
        "numpy/_core/_multiarray_umath.pyd",
        "numpy/testing/__init__.py",  # a runtime package, named testing, not test
        "numpy/_core/include_dir_is_not_include/x.py",
        "triton/backends/nvidia/include/cuda.h",  # triton compiles with it
        "nvidia/cu13/include/cuda_runtime.h",
        "pkg/__init__.py",
        "pkg/py.typed",
        "polder_sdk/tests/fixture.pyi",  # Polder's own packages are never pruned
        "polder_sdk/include/x.txt",
        "numpy-2.0.dist-info/METADATA",
        "numpy-2.0.dist-info/tests/inside.pyi",  # metadata folders are never entered
        "numpy-2.0.dist-info/licenses/LICENSE",
        "numpy-2.0.dist-info/licenses/numpy/_core/include/numpy/random/LICENSE.txt",
        # licenses and notices stay even inside a pruned folder
        "torch/include/LICENSE",
        "torch/include/ATen/third_party/NOTICE.txt",
        "numpy/_core/include/numpy/random/LICENSE.txt",
        "scipy/stats/tests/LICENSE.md",
        "scipy/_lib/tests/COPYING",
    }
    for relative in kept:
        _write(sites / relative)
    rules = _shipped_prune()

    report = bb.prune_tree(
        sites, rules.site_packages, rules.keep, protect=bb.site_packages_protected
    )

    assert _files(sites) == kept
    assert report.files == 9
    assert "torch/include" in report.folders
    # Folders that are left empty go; a folder with a license in it stays.
    assert not (sites / "numpy/_core/tests").exists()
    assert not (sites / "torch/include/c10").exists()
    assert (sites / "torch/include/ATen/third_party").is_dir()
    assert not (sites / "torch/include/ATen/ATen.h").exists()


def test_prune_python_install_drops_the_test_suite_and_headers(tmp_path: Path) -> None:
    rules = _shipped_prune()
    for lib in ("Lib", "lib/python3.13"):
        root = tmp_path / lib.replace("/", "_")
        tree = {
            f"{lib}/test/test_os.py": False,
            f"{lib}/test/support/__init__.py": False,
            f"{lib}/test/LICENSE": True,
            f"{lib}/os.py": True,
            f"{lib}/unittest/__init__.py": True,  # the unittest package is not the test suite
            f"{lib}/json/tool.py": True,
            f"{lib}/site-packages/pkg/test/inside.py": True,  # that is the packages' scope
            f"{lib}/idlelib/idle_test/x.py": True,
            "include/Python.h": False,
            "include/cpython/object.h": False,
            "include/python3.13/pyconfig.h": False,  # the layout of a posix install
            f"{lib}/ctypes/include/x.h": True,  # `include` names the top-level folder only
            "LICENSE.txt": True,
            "licenses/openssl-3/LICENSE": True,
        }
        for relative in tree:
            _write(root / relative, "x")
        report = bb.prune_tree(root, rules.python, rules.keep)
        assert _files(root) == {r for r, survives in tree.items() if survives}
        assert report.files == 5
        assert sorted(report.folders) == sorted([f"{lib}/test", "include"])


def test_prune_node_modules_drops_declarations_maps_sources_docs_and_tests(
    tmp_path: Path,
) -> None:
    nm = tmp_path / "node_modules"
    dropped = [
        "a/index.d.ts",
        "a/lib/types.d.mts",
        "a/lib/types.d.cts",
        "a/src/index.ts",
        "a/src/index.mts",
        "a/dist/index.js.map",
        "a/dist/index.mjs.map",
        "a/CHANGELOG",
        "a/Changelog.txt",
        "a/docs/guide.html",
        "a/test/a.test.js",
        "a/tests/b.js",
        "a/__tests__/c.js",
        "@s/b/HISTORY.markdown",
        "@s/b/lib/x.d.ts",
    ]
    kept = [
        "a/package.json",
        "a/index.js",
        "a/dist/index.cjs",
        "a/dist/index.mjs",
        "a/lib/history.js",  # a module called history is code
        "a/lib/changelog.js",
        "a/lib/data.json",
        "a/lib/native.node",
        "a/node_modules/c/index.js",
        "@s/b/package.json",
        "@s/b/index.js",
        # licenses and notices, in any spelling and in any folder
        "a/LICENSE",
        "a/LICENSE.md",
        "a/license.txt",
        "a/LICENCE",
        "a/NOTICE",
        "a/NOTICE.md",
        "a/COPYING",
        "a/docs/LICENSE.md",
        "a/test/fixtures/LICENSE",
        "@s/b/LICENSE-MIT.md",
        "@s/b/PATENTS",
        # a package whose only license notice is its readme (cookie-signature), and authors
        "a/README.md",
        "a/AUTHORS.md",
        # Polder's own package is never pruned
        "@polder-ai/shared-types/package.json",
        "@polder-ai/shared-types/dist/index.js",
        "@polder-ai/shared-types/src/index.ts",
        "@polder-ai/shared-types/README.md",
    ]
    for relative in [*dropped, *kept]:
        _write(nm / relative)
    rules = _shipped_prune()

    report = bb.prune_tree(nm, rules.node_modules, rules.keep, protect=bb.node_modules_protected)

    assert _files(nm) == set(kept)
    assert report.files == len(dropped)
    assert sorted(report.folders) == ["a/__tests__", "a/docs", "a/test", "a/tests"]
    assert not (nm / "a/tests").exists()
    assert (nm / "a/docs/LICENSE.md").is_file()


def test_prune_tree_removes_links_in_a_pruned_folder_and_never_follows_them(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    _write(outside / "precious.txt", "keep me")
    tree = tmp_path / "tree"
    _write(tree / "pkg/tests/a.py")
    _write(tree / "pkg/real.py")
    _symlink_or_skip(tree / "pkg/tests/link", str(outside))
    _symlink_or_skip(tree / "pkg/keepme.py", "real.py")
    scope = bb.PruneScope(dir_names=("tests",))
    report = bb.prune_tree(tree, scope, ["license*"])
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep me"
    assert not (tree / "pkg/tests").exists()
    assert (tree / "pkg/keepme.py").is_symlink()
    assert report.files == 2


def test_prune_tree_does_nothing_without_rules_or_a_folder(tmp_path: Path) -> None:
    _write(tmp_path / "x/tests/a.py")
    assert bb.prune_tree(tmp_path, bb.PruneScope(), ["license*"]).files == 0
    assert bb.prune_tree(tmp_path / "absent", bb.PruneScope(dir_names=("tests",)), []).files == 0
    assert (tmp_path / "x/tests/a.py").is_file()


def test_prune_tree_removes_read_only_files(tmp_path: Path) -> None:
    target = _write(tmp_path / "pkg/tests/a.py")
    target.chmod(stat.S_IREAD)
    bb.prune_tree(tmp_path, bb.PruneScope(dir_names=("tests",)), [])
    assert not (tmp_path / "pkg/tests").exists()


def test_pruned_references_find_a_kept_file_that_needs_a_removed_folder(tmp_path: Path) -> None:
    nm = tmp_path / "node_modules"
    _write(
        nm / "a/index.js", "const x = require('./lib/x');\nconst h = require(\"./helpers/h\");\n"
    )
    _write(nm / "a/lib/x.js", "module.exports = 1;\n")
    _write(nm / "b/index.mjs", "import { t } from '../a/test/util.js';\nexport default t;\n")
    _write(nm / "b/other.cjs", "const t = await import('./tests/fixture');\n")
    _write(
        nm / "b/safe.js", "require('./tests-are-not-test'); require('fs'); require('c/test/x');\n"
    )
    folders = ["a/helpers", "a/test", "b/tests"]
    found = bb.pruned_references(nm, folders)
    assert found == [
        "a/index.js -> ./helpers/h",
        "b/index.mjs -> ../a/test/util.js",
        "b/other.cjs -> ./tests/fixture",
    ]
    assert bb.pruned_references(nm, folders, ["a/**", "b/index.*", "b/other.cjs"]) == []
    assert bb.pruned_references(nm, []) == []


def test_pruned_references_of_the_shipped_rules_tolerate_the_date_fns_test_helper(
    tmp_path: Path,
) -> None:
    nm = tmp_path / "node_modules"
    _write(nm / "date-fns/_lib/test.js", 'import { vi } from "./test/vitest";\n')
    _write(nm / "date-fns/_lib/test/vitest.js")
    rules = _shipped_prune()
    report = bb.prune_tree(nm, rules.node_modules, rules.keep)
    assert report.folders == ["date-fns/_lib/test"]
    assert bb.pruned_references(nm, report.folders)
    assert bb.pruned_references(nm, report.folders, rules.ignore_references) == []


@pytest.mark.parametrize("key", ["macos-arm64", "windows-x86_64"])
def test_prune_python_prunes_the_install_and_its_site_packages(
    tmp_path: Path, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    config = bb.parse_config({**_config(), "prune": _prune_block()})
    build = bb.Build(REPO_ROOT, config, config.targets[key], "0", tmp_path)
    python_dir = build.bundle / bb.PYTHON_DIR
    lib = "Lib" if build.target.is_windows else "lib/python3.13"
    sites = python_dir / lib / "site-packages"
    for relative in (
        f"{lib}/test/test_os.py",
        "include/Python.h",
        f"{lib}/site-packages/torch/include/a.h",
        f"{lib}/site-packages/scipy/tests/t.py",
    ):
        _write(python_dir / relative)
    for relative in (
        f"{lib}/os.py",
        f"{lib}/site-packages/torch/__init__.py",
        f"{lib}/site-packages/torch/include/LICENSE",
        f"{lib}/site-packages/scipy-1.dist-info/licenses/LICENSE",
        "LICENSE.txt",
    ):
        _write(python_dir / relative)

    build.prune_python()

    assert _files(python_dir) == {
        f"{lib}/os.py",
        f"{lib}/site-packages/torch/__init__.py",
        f"{lib}/site-packages/torch/include/LICENSE",
        f"{lib}/site-packages/scipy-1.dist-info/licenses/LICENSE",
        "LICENSE.txt",
    }
    assert sites.is_dir()
    assert "pruned the bundled Python" in capsys.readouterr().out


def _prune_block() -> dict[str, Any]:
    """The shipped ``prune`` block, as the dict ``parse_config`` reads."""
    import yaml

    raw = yaml.safe_load((TOOLS_DIR / "bundle.yaml").read_text(encoding="utf-8"))
    return dict(raw["prune"])


def test_a_bundle_config_without_a_prune_block_prunes_nothing() -> None:
    config = bb.parse_config(_config())
    assert config.prune == bb.PruneRules()
    assert config.prune.python.is_empty()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda b: b.pop("keep"), "`keep` must name the license files"),
        (lambda b: b.update(keep=["*licen[cs]e*", ""]), "list of strings"),
        (lambda b: b["python"].update(dirs=["/include"]), "is not a relative path"),
        (lambda b: b["python"].update(dirs=["../include"]), "is not a relative path"),
        (lambda b: b["python"].update(dirs=["Lib\\test"]), "backslash"),
        (lambda b: b["python"].update(dirs=["a**/b"]), "`**` inside a path component"),
        (lambda b: b["node_modules"].update(dir_names=["a/test"]), "is a name, not a path"),
        (lambda b: b["node_modules"].update(files=["a/*.ts"]), "is a name, not a path"),
        (lambda b: b["site_packages"].update(dirs="torch/include"), "list of strings"),
        (lambda b: b["python"].update(globs=["x"]), "unknown keys"),
        (lambda b: b.update(excludes=["x"]), "unknown keys"),
    ],
)
def test_parse_config_refuses_a_malformed_prune_block(change: Any, message: str) -> None:
    block = _prune_block()
    change(block)
    with pytest.raises(bb.BuildError, match=re.escape(message)):
        bb.parse_config({**_config(), "prune": block})


def test_a_prune_block_without_rules_needs_no_keep_list() -> None:
    config = bb.parse_config({**_config(), "prune": {"smoke_imports": ["json"]}})
    assert config.prune.smoke_imports == ("json",)


def test_check_python_imports_the_listed_modules_after_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bb.parse_config({**_config(), "prune": {"smoke_imports": ["numpy", "scipy"]}})
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0", tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(bb, "uv_commands", lambda _root: ["polder"])
    monkeypatch.setattr(bb, "run", lambda command, **_: calls.append(list(command)) or "")
    build.check_python(Path("python"))
    assert [call[-1] for call in calls] == ["polder", "scipy"]
    smoke = calls[1]
    assert smoke[:3] == ["python", "-I", "-B"]
    assert smoke[-2:] == ["numpy", "scipy"]
    assert "find_spec" in smoke[4]
    # Nothing to import: nothing to run.
    calls.clear()
    plain = bb.parse_config(_config())
    bb.Build(REPO_ROOT, plain, plain.targets["macos-arm64"], "0", tmp_path).check_python(
        Path("python")
    )
    assert len(calls) == 1


def test_check_node_loads_every_production_dependency_of_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0", tmp_path)
    _package(build.bundle / bb.API_DIR, "api", dependencies={"zed": "1", "@s/alpha": "1"})
    calls: list[list[str]] = []
    monkeypatch.setattr(bb, "run", lambda command, **_: calls.append(list(command)) or "")
    build.check_node()
    assert calls[0][-2:] == ["@s/alpha", "zed"]
    assert "process.argv.slice(1)" in calls[0][2]


# ---------------------------------------------------------------------------
# Tesseract (ADR 0029): the pins, the build, and its checks. Nothing is compiled here.
# ---------------------------------------------------------------------------

VERSION_OUTPUT = "tesseract 5.5.6\n leptonica-1.87.0\n  libpng 1.6.59 : zlib 1.4\n Found AVX2\n"


def test_the_shipped_ocr_block_builds_without_network_and_host_cpu_code() -> None:
    config = bb.load_config(TOOLS_DIR / "bundle.yaml")
    assert set(config.ocr.languages) == {"eng", "nld"}
    assert set(config.ocr.languages) == set(bb.OCR_SENTENCES)
    for pin in config.ocr.pins:
        assert bb.SHA256_RE.match(pin.sha256)
        assert pin.size
        assert re.search(r"/[0-9a-f]{40}(/|\.tar\.gz$)", pin.url), pin.url
    options = {source.name: set(source.options) for source in config.ocr.sources}
    assert options["tesseract"] >= {
        "DISABLE_CURL=ON", "DISABLE_ARCHIVE=ON", "DISABLE_TIFF=ON", "GRAPHICS_DISABLED=ON",
        "OPENMP_BUILD=OFF", "ENABLE_NATIVE=OFF", "BUILD_TRAINING_TOOLS=OFF",
    }  # fmt: skip
    assert options["leptonica"] >= {"ENABLE_JPEG=OFF", "ENABLE_TIFF=OFF", "STRICT_CONF=ON"}
    # pytesseract, which starts the program, is in every bundle too.
    for target in config.targets.values():
        assert "ocr" in target.python_extras, target.key


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("windows-x86_64", ()),
        ("linux-x86_64", ("Polder.command", "runtime/tesseract/tesseract")),
        (
            "macos-arm64",
            (
                "Polder.command",
                "runtime/tesseract/tesseract",
                "Polder.app/Contents/MacOS/Polder",
            ),
        ),
    ],
)
def test_the_bundled_tesseract_is_executable_on_posix(key: str, expected: Any) -> None:
    target = bb.load_config(TOOLS_DIR / "bundle.yaml").targets[key]
    assert bb.executables_for(target) == expected


def test_fetch_all_verifies_the_ocr_sources_and_language_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0", tmp_path)
    monkeypatch.setattr(bb.Build, "pnpm_pin", lambda self: self.config.pnpm.pin)
    monkeypatch.setattr(bb, "fetch", lambda pin, *_args, **_kw: tmp_path / pin.name)
    names = set(build.fetch_all())
    assert {
        "zlib-1.4.tar.gz",
        "libpng-1.6.59.tar.gz",
        "leptonica-1.87.0.tar.gz",
        "tesseract-5.5.6.tar.gz",
        "tessdata-4.1.0-eng.traineddata",
        "tessdata-4.1.0-nld.traineddata",
    } <= names


def _tesseract_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> tuple[Any, dict[str, Path], list[tuple[list[str], Mapping[str, str] | None]]]:
    """A Build with source archives, and a CMake that writes what each step would."""
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets[key], "0", tmp_path / "out")
    build.work.mkdir(parents=True)
    archives: dict[str, Path] = {}
    for source in config.ocr.sources:
        tree = tmp_path / "trees" / source.name
        _write(tree / "docs/LICENSE.txt", f"license of {source.name}")
        _write(tree / "tessdata/configs/txt", "tessedit_create_txt 1")
        archives[source.pin.name] = tmp_path / source.pin.name
        with tarfile.open(archives[source.pin.name], "w:gz") as tar:
            tar.add(tree, f"{source.name}-{'c' * 40}")
    for language, pin in config.ocr.languages.items():
        archives[pin.name] = _write(tmp_path / pin.name, f"data {language}")
    windows = build.target.is_windows
    calls: list[tuple[list[str], Mapping[str, str] | None]] = []

    def fake_run(command: list[str], env: Mapping[str, str] | None = None, **_: Any) -> str:
        words = list(command)
        calls.append((words, env))
        prefix = build.work / "ocr" / "prefix"
        if "--install" in words:
            name = Path(words[words.index("--install") + 1]).name
            libraries = {"zlib": "libzs.lib", "libpng": "libpng16_static.lib"}
            if not windows:
                libraries = {"zlib": "libz.a", "libpng": "libpng16.a"}
            _write(prefix / "lib" / libraries.get(name, "liblept.a"))
        elif "--target" in words:
            folder = Path(words[words.index("--build") + 1])
            program = "bin/Release/tesseract.exe" if windows else "bin/tesseract"
            _write(folder / program, "program")
            compiler = 'set(CMAKE_CXX_COMPILER_ID "GNU")\nset(CMAKE_CXX_COMPILER_VERSION "13.3.0")'
            _write(folder / "CMakeFiles/3.28.3/CMakeCXXCompiler.cmake", compiler)
        elif "--version" in words:
            return VERSION_OUTPUT
        return ""

    monkeypatch.setattr(bb, "run", fake_run)
    monkeypatch.setattr(bb, "_cmake", lambda: "cmake")
    monkeypatch.setattr(bb, "shared_libraries", lambda _program, _target: [])
    return build, archives, calls


@pytest.mark.parametrize("key", ["macos-arm64", "windows-x86_64"])
def test_build_tesseract_ships_the_program_its_data_and_the_licenses_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    build, archives, calls = _tesseract_build(tmp_path, monkeypatch, key)
    build.build_tesseract(archives)
    windows = build.target.is_windows
    dest = build.bundle / "runtime" / "tesseract"
    assert _files(dest) == {
        "tesseract.exe" if windows else "tesseract",
        "tessdata/configs/txt",
        "tessdata/eng.traineddata",
        "tessdata/nld.traineddata",
        "licenses/zlib-1.4/LICENSE",
        "licenses/libpng-1.6.59/LICENSE",
        "licenses/leptonica-1.87.0/LICENSE",
        "licenses/tesseract-5.5.6/LICENSE",
    }
    assert (dest / "tessdata/nld.traineddata").read_text(encoding="utf-8") == "data nld"
    text = (dest / "licenses/libpng-1.6.59/LICENSE").read_text(encoding="utf-8")
    assert text == "license of libpng"
    assert build.ocr_compiler == "GNU 13.3.0"

    configured = {Path(c[c.index("-B") + 1]).name: c for c, _env in calls if "-B" in c}
    assert list(configured) == ["zlib", "libpng", "leptonica", "tesseract"]
    for command in configured.values():
        assert "-DBUILD_SHARED_LIBS=OFF" in command
        assert "-DWITH_TOOLS=OFF" in command
        assert ("-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded" in command) is windows
        assert ("-DCMAKE_OSX_DEPLOYMENT_TARGET=14.0" in command) is not windows
    # Leptonica gets this build's zlib and libpng by path, not what CMake would find.
    lib = (build.work / "ocr" / "prefix" / "lib").as_posix()
    names = ("libzs.lib", "libpng16_static.lib") if windows else ("libz.a", "libpng16.a")
    assert f"-DZLIB_LIBRARY={lib}/{names[0]}" in configured["leptonica"]
    assert f"-DPNG_LIBRARY={lib}/{names[1]}" in configured["leptonica"]


@pytest.mark.parametrize("key", ["macos-arm64", "windows-x86_64"])
def test_libpng_never_gets_a_backslash_flag_while_it_uses_awk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """With an AWK, libpng writes CFLAGS unquoted into a CMake script; CMake 4 refuses ``\\a``."""
    build, archives, calls = _tesseract_build(tmp_path, monkeypatch, key)
    build.build_tesseract(archives)
    [(command, env)] = [
        (c, e) for c, e in calls if "-B" in c and Path(c[c.index("-B") + 1]).name == "libpng"
    ]
    assert env is not None
    if build.target.is_windows:
        assert "\\" in env["CFLAGS"]  # the flag that broke the build is still needed
    # An empty value: CMake then neither searches for an AWK nor runs one.
    assert "-DAWK=" in command


@pytest.mark.parametrize(
    ("key", "flag"),
    [("linux-x86_64", "-ffile-prefix-map={}=ocr"), ("windows-x86_64", "/d1trimfile:{}\\")],
)
def test_the_ocr_build_uses_its_own_flags_and_hides_the_build_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str, flag: str
) -> None:
    for name in ("CFLAGS", "CXXFLAGS", "LDFLAGS", "CPATH", "PKG_CONFIG_PATH", "CMAKE_GENERATOR"):
        monkeypatch.setenv(name, "from-the-build-machine")
    target = bb.load_config(TOOLS_DIR / "bundle.yaml").targets[key]
    env = bb.ocr_build_env(target, tmp_path, tmp_path / "prefix")
    assert "from-the-build-machine" not in env.values()
    assert flag.format(tmp_path) in env["CFLAGS"]
    assert env["CXXFLAGS"] == env["CFLAGS"]
    assert env["PKG_CONFIG_LIBDIR"].startswith(str(tmp_path / "prefix"))
    assert "PATH" in {name.upper() for name in env}


@pytest.mark.parametrize(
    ("output", "problems"),
    [
        (VERSION_OUTPUT, []),
        (VERSION_OUTPUT.replace("zlib 1.4", "zlib 1.4.1"), ["it does not report zlib 1.4"]),
        (VERSION_OUTPUT.replace("tesseract 5.5.6", "tesseract v5.5.6"), []),
        (
            VERSION_OUTPUT.replace(
                "libpng 1.6.59", "libjpeg 8d (libjpeg-turbo 2.1) : libpng 1.6.5"
            ),
            ["it does not report libpng 1.6.59", "it reports libjpeg"],
        ),
        (
            VERSION_OUTPUT + " Found libarchive 3.7\n Found libcurl/8.5.0\n Found OpenMP 201511\n",
            ["it reports OpenMP", "it reports libarchive", "it reports libcurl"],
        ),
    ],
)
def test_ocr_version_problems(output: str, problems: list[str]) -> None:
    assert bb.ocr_version_problems(output, bb.parse_config(_config()).ocr) == problems


@pytest.mark.parametrize(
    ("key", "system", "foreign"),
    [
        (
            "windows-x86_64",
            ["KERNEL32.dll", "WS2_32.dll", "api-ms-win-core-synch-l1-2-0.dll"],
            ["MSVCP140.dll", "VCRUNTIME140.dll", "api-ms-win-crt-heap-l1-1-0.dll", "zlib1.dll"],
        ),
        (
            "macos-arm64",
            ["/usr/lib/libc++.1.dylib", "/usr/lib/libSystem.B.dylib"],
            ["/opt/homebrew/opt/libpng/lib/libpng16.16.dylib", "@rpath/libleptonica.6.dylib"],
        ),
        (
            "linux-x86_64",
            ["libc.so.6", "libstdc++.so.6", "libm.so.6", "libgcc_s.so.1"],
            ["libpng16.so.16", "libcurl.so.4", "libz.so.1"],
        ),
    ],
)
def test_foreign_libraries_are_the_ones_a_user_may_lack(
    key: str, system: list[str], foreign: list[str]
) -> None:
    target = bb.load_config(TOOLS_DIR / "bundle.yaml").targets[key]
    assert bb.foreign_libraries([*system, *foreign], target) == foreign


def test_check_tesseract_refuses_a_program_that_needs_more_than_the_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["windows-x86_64"], "0", tmp_path)
    program = _write(tmp_path / "tesseract.exe")
    output = [VERSION_OUTPUT]
    monkeypatch.setattr(bb, "run", lambda *_args, **_kw: output[0])
    monkeypatch.setattr(bb, "shared_libraries", lambda *_args: ["MSVCP140.dll"])
    with pytest.raises(bb.BuildError, match=r"needs libraries a bundle lacks: MSVCP140\.dll"):
        build.check_tesseract(program)
    monkeypatch.setattr(bb, "shared_libraries", lambda *_args: ["KERNEL32.dll"])
    build.check_tesseract(program)
    output[0] = VERSION_OUTPUT + " Found libcurl/8.5.0\n"
    with pytest.raises(bb.BuildError, match="it reports libcurl"):
        build.check_tesseract(program)


def _pe(*dlls: str) -> bytes:
    """A 64-bit Windows program with one section that holds the import table of ``dlls``."""
    base, raw, optional_size = 0x1000, 0x400, 240
    names = b"".join(dll.encode() + b"\0" for dll in dlls)
    table, at = b"", base + 20 * (len(dlls) + 1)
    for dll in dlls:
        table += struct.pack("<12xII", at, 0)
        at += len(dll) + 1
    section = table + bytes(20) + names
    optional = bytearray(optional_size)
    struct.pack_into("<H", optional, 0, 0x20B)
    struct.pack_into("<II", optional, 120, base, len(table) + 20)
    header = b"PE\0\0" + struct.pack("<HH12xHH", 0x8664, 1, optional_size, 0x22) + optional
    header += b".rdata\0\0" + struct.pack("<4I16x", len(section), base, len(section), raw)
    start = b"MZ" + bytes(0x3A) + struct.pack("<I", 0x40)
    return (start + header).ljust(raw, b"\0") + section


def test_pe_imports_reads_the_import_table(tmp_path: Path) -> None:
    program = tmp_path / "tesseract.exe"
    program.write_bytes(_pe("KERNEL32.dll", "MSVCP140.dll"))
    assert bb.pe_imports(program) == ["KERNEL32.dll", "MSVCP140.dll"]
    for damaged, message in (
        (b"\x7fELF" + bytes(200), "not a Windows program"),
        (_pe("KERNEL32.dll")[:0x90], "cannot read the imports"),
    ):
        program.write_bytes(damaged)
        with pytest.raises(bb.BuildError, match=message):
            bb.pe_imports(program)


def test_check_ocr_reads_a_scan_in_every_bundled_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bb.parse_config(_config())
    build = bb.Build(REPO_ROOT, config, config.targets["macos-arm64"], "0", tmp_path)
    build.work.mkdir(parents=True)
    calls: list[list[str]] = []
    monkeypatch.setattr(bb, "run", lambda command, **_: calls.append(list(command)) or "")
    build.check_ocr(Path("python"))
    assert [(call[:3], call[-2]) for call in calls] == [
        (["python", "-I", "-B"], "eng"),
        (["python", "-I", "-B"], "nld"),
    ]
    script = Path(calls[0][3]).read_text(encoding="utf-8")
    compile(script, "read-a-scan.py", "exec")
    assert "extract_document" in script


def test_the_ocr_check_reads_its_page_as_a_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check itself, with an engine that stands in for Tesseract: a page without the sentence,
    or a program outside the bundle, fails the build."""
    from polder_agent_filesystem.processor import ocr
    from polder_sdk import bundle as sdk_bundle

    class Engine:
        languages = ("nld",)
        text = bb.OCR_SENTENCES["nld"]
        command = "bundled"

        def available(self) -> bool:
            return True

        def image_bytes_to_text(self, _data: bytes) -> str:
            return self.text

        image_to_text = image_bytes_to_text

        def _command(self) -> str:
            return self.command

    class FakeBundle:
        tesseract = Path("bundled")

    engine = Engine()
    monkeypatch.setattr(ocr, "_engine", engine)
    monkeypatch.setattr(sdk_bundle, "current_bundle", lambda: FakeBundle())
    monkeypatch.setattr(sys, "argv", ["check", "nld", bb.OCR_SENTENCES["nld"]])
    code = compile(bb.OCR_CHECK, "read-a-scan.py", "exec")
    exec(code, {"__name__": "check"})
    engine.text = "De factuur voor iets anders dat hier niet hoort te staan"
    with pytest.raises(SystemExit, match="was read without"):
        exec(code, {"__name__": "check"})
    engine.text, engine.command = bb.OCR_SENTENCES["nld"], "/usr/bin/tesseract"
    with pytest.raises(SystemExit, match="not read with the Tesseract of the bundle"):
        exec(code, {"__name__": "check"})
