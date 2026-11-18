"""Which llama-server run-all and diagnostics pick, by the profile's llama.backend (#78, #69).

A bundle ships several llama.cpp builds (cpu and vulkan on Windows) with active.json naming the
CPU one. run-all must start the build the profile asks for, the hardware job must probe the most
capable build, and an unsafe active.json must be refused, never followed and never replaced by
PATH. Offline: every install is a fake folder in tmp_path; nothing is run.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))


def _load(name: str, filename: str):
    # Reuse a module another test file loaded, so all tests share one module state.
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOLS_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


run_all = _load("run_all", "run-all.py")
bb = _load("build_bundle", "build-bundle.py")
import diagnostics  # noqa: E402
import llama_install  # noqa: E402

BIN = "llama-server.exe" if run_all.IS_WINDOWS else "llama-server"
LLAMA_YAML = """\
version: b1
url_template: "https://github.com/ggml-org/llama.cpp/releases/download/{version}/{name}"
install_dir: runtime/llama.cpp
assets:
  - {os: linux, arch: x86_64, backend: cpu, name: a.tar.gz, sha256: null}
  - {os: linux, arch: x86_64, backend: vulkan, name: b.tar.gz, sha256: null}
  - {os: macos, arch: arm64, backend: metal, name: c.tar.gz, sha256: null}
"""


@pytest.fixture
def checkout(monkeypatch, tmp_path):
    """A repository with tools/llama.yaml, no profile, nothing on PATH; returns the install root.

    The platform is linux/x86_64, whatever this machine is.
    """
    monkeypatch.setattr(run_all, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all.shutil, "which", lambda name: None)
    monkeypatch.setattr(llama_install, "detect_platform", lambda: ("linux", "x86_64"))
    monkeypatch.setattr(run_all, "_LLAMA_WARNED", set(), raising=False)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "llama.yaml").write_text(LLAMA_YAML, encoding="utf-8")
    root = tmp_path / "runtime" / "llama.cpp"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def warnings(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(run_all, "warn", seen.append)
    return seen


def _build(
    root: Path,
    backend: str,
    os_name: str = "linux",
    arch: str = "x86_64",
    *,
    pinned: bool = True,
    marker: bool = True,
) -> Path:
    """A fake build folder as setup-llama.py leaves it (with its marker); returns the server."""
    folder = root / f"b1-{os_name}-{arch}-{backend}"
    server = folder / "bin" / BIN
    server.parent.mkdir(parents=True)
    server.write_bytes(b"")
    if marker:
        content = {"version": "b1", "backend": backend, "pinned": pinned}
        (folder / ".polder-llama.json").write_text(json.dumps(content), encoding="utf-8")
    return server


def _activate(root: Path, backend: str, os_name: str = "linux", arch: str = "x86_64") -> None:
    record = {
        "version": "b1",
        "backend": backend,
        "dir": f"b1-{os_name}-{arch}-{backend}",
        "server": f"bin/{BIN}",
    }
    (root / "active.json").write_text(json.dumps(record), encoding="utf-8")


def _profile(monkeypatch, backend: str) -> None:
    profile = run_all.Profile(
        id="example-gpu", role="serving", runtime={"llama": {"backend": backend}}
    )
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)


# -- run-all: the profile's backend ----------------------------------------------------------


def test_the_profile_backend_wins_over_the_cpu_build_active_json_names(
    checkout, monkeypatch, warnings
):
    _build(checkout, "cpu")
    vulkan = _build(checkout, "vulkan")
    _activate(checkout, "cpu")
    _profile(monkeypatch, "vulkan")

    assert run_all.find_llama_server().resolve() == vulkan.resolve()
    assert warnings == []


def test_a_profile_backend_that_is_not_installed_falls_back_to_active_json_with_a_warning(
    checkout, monkeypatch, warnings
):
    cpu = _build(checkout, "cpu")
    _activate(checkout, "cpu")
    _profile(monkeypatch, "vulkan")

    assert run_all.find_llama_server().resolve() == cpu.resolve()
    assert run_all.find_llama_server().resolve() == cpu.resolve()

    assert len(warnings) == 1, "warned once, not on every lookup"
    assert "vulkan" in warnings[0]
    assert "setup-llama.py" in warnings[0]


def test_no_warning_when_active_json_already_has_the_profile_backend(
    checkout, monkeypatch, warnings
):
    # Another version than llama.yaml pins, but the backend the profile asks for.
    server = checkout / "b0-linux-x86_64-vulkan" / "bin" / BIN
    server.parent.mkdir(parents=True)
    server.write_bytes(b"")
    record = {"version": "b0", "backend": "vulkan", "dir": server.parent.parent.name}
    (checkout / "active.json").write_text(
        json.dumps({**record, "server": f"bin/{BIN}"}), encoding="utf-8"
    )
    _profile(monkeypatch, "vulkan")

    assert run_all.find_llama_server().resolve() == server.resolve()
    assert warnings == []


def test_cpu_where_no_separate_cpu_build_exists_uses_active_json_quietly(
    checkout, monkeypatch, warnings
):
    monkeypatch.setattr(llama_install, "detect_platform", lambda: ("macos", "arm64"))
    metal = _build(checkout, "metal", "macos", "arm64")
    _activate(checkout, "metal", "macos", "arm64")
    _profile(monkeypatch, "cpu")

    assert run_all.find_llama_server().resolve() == metal.resolve()
    assert warnings == []


def test_without_a_profile_active_json_decides_as_before(checkout, warnings):
    cpu = _build(checkout, "cpu")
    _build(checkout, "vulkan")
    _activate(checkout, "cpu")

    assert run_all.find_llama_server().resolve() == cpu.resolve()
    assert warnings == []


def test_a_broken_install_of_the_profile_backend_is_an_error_not_a_fallback(checkout, monkeypatch):
    _build(checkout, "cpu")
    _activate(checkout, "cpu")
    (checkout / "b1-linux-x86_64-vulkan" / "bin").mkdir(parents=True)  # no binary
    _profile(monkeypatch, "vulkan")

    with pytest.raises(FileNotFoundError, match="setup-llama"):
        run_all.find_llama_server()


def test_a_build_folder_setup_llama_did_not_make_is_an_error(checkout, monkeypatch):
    _build(checkout, "cpu")
    _activate(checkout, "cpu")
    _build(checkout, "vulkan", marker=False)  # a llama-server, but no marker
    _profile(monkeypatch, "vulkan")

    with pytest.raises(FileNotFoundError, match="did not install it"):
        run_all.find_llama_server()


def test_an_unpinned_build_of_the_profile_backend_is_used_with_one_warning(
    checkout, monkeypatch, warnings
):
    vulkan = _build(checkout, "vulkan", pinned=False)
    _profile(monkeypatch, "vulkan")

    assert run_all.find_llama_server() == vulkan.resolve()
    assert run_all.find_llama_server() == vulkan.resolve()

    assert len(warnings) == 1
    assert "--allow-unpinned" in warnings[0]


@pytest.mark.parametrize("fallback", ["current", "PATH"])
def test_a_missing_profile_backend_warns_before_current_and_path_too(
    checkout, monkeypatch, warnings, fallback
):
    _profile(monkeypatch, "vulkan")
    if fallback == "current":
        expected = checkout / "current" / BIN
        expected.parent.mkdir()
        expected.write_bytes(b"")
    else:
        expected = Path("/usr/bin/llama-server")
        monkeypatch.setattr(run_all.shutil, "which", lambda name: str(expected))

    assert run_all.find_llama_server() == expected

    assert len(warnings) == 1
    assert "vulkan" in warnings[0]
    assert "setup-llama.py" in warnings[0]


def test_active_json_yields_the_path_that_was_checked(checkout, tmp_path):
    (tmp_path / "tools" / "llama.yaml").write_text(
        LLAMA_YAML.replace("install_dir: runtime/llama.cpp", "install_dir: runtime/x/../llama.cpp"),
        encoding="utf-8",
    )
    (checkout.parent / "x").mkdir()
    cpu = _build(checkout, "cpu")
    _activate(checkout, "cpu")

    found = run_all.find_llama_server()

    assert ".." not in found.parts, "the resolved path, not the joined one"
    assert found == cpu.resolve()


# -- run-all: an unsafe active.json (#69) ------------------------------------------------------


@pytest.mark.parametrize(
    "record",
    [
        {"dir": "..", "server": f"outside/{BIN}"},
        {"dir": "b1-linux-x86_64-cpu", "server": f"../../outside/{BIN}"},
        {"dir": "b1-linux-x86_64-cpu", "server": "bin/evil.cmd"},
    ],
)
def test_an_unsafe_active_json_is_refused_and_path_is_not_tried(checkout, monkeypatch, record):
    outside = checkout.parent / "outside"
    outside.mkdir()
    (outside / BIN).write_bytes(b"")
    cpu = _build(checkout, "cpu")
    (cpu.parent / "evil.cmd").write_bytes(b"@echo off\n")
    (checkout / "active.json").write_text(
        json.dumps({"version": "b1", "backend": "cpu", **record}), encoding="utf-8"
    )
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/llama-server")

    with pytest.raises(FileNotFoundError, match="setup-llama"):
        run_all.find_llama_server()


def test_an_unsafe_active_json_is_refused_with_a_profile_backend_missing_too(checkout, monkeypatch):
    _build(checkout, "cpu")
    (checkout / "active.json").write_text(
        json.dumps({"version": "b1", "backend": "cpu", "dir": "..", "server": f"x/{BIN}"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(run_all.shutil, "which", lambda name: "/usr/bin/llama-server")
    _profile(monkeypatch, "vulkan")

    with pytest.raises(FileNotFoundError, match="dir"):
        run_all.find_llama_server()


# -- run-all: the hardware job's probe ----------------------------------------------------------


def test_the_hardware_probe_asks_the_gpu_build_not_the_active_cpu_build(checkout):
    _build(checkout, "cpu")
    vulkan = _build(checkout, "vulkan")
    _activate(checkout, "cpu")

    server = run_all._installed_llama_server()
    assert server is not None
    assert server.resolve() == vulkan.resolve()


def test_the_hardware_probe_never_asks_a_cpu_only_build(checkout):
    _build(checkout, "cpu")
    _activate(checkout, "cpu")

    assert run_all._installed_llama_server() is None


def test_the_hardware_probe_without_any_build_or_with_a_broken_one_is_none(checkout):
    assert run_all._installed_llama_server() is None
    (checkout / "b1-linux-x86_64-vulkan").mkdir()  # no binary inside
    assert run_all._installed_llama_server() is None


@pytest.mark.parametrize("kind", ["unpinned", "no marker"])
def test_the_hardware_probe_skips_an_unpinned_or_foreign_gpu_build(checkout, kind):
    _build(checkout, "cpu")
    _build(checkout, "vulkan", pinned=kind != "unpinned", marker=kind != "no marker")

    assert run_all._installed_llama_server() is None


# -- the bundle ships the module ----------------------------------------------------------------


def test_the_bundle_ships_llama_install_with_run_all():
    assert "llama_install.py" in bb.tools_closure(TOOLS_DIR)


# -- diagnostics uses the checked reader (#69) --------------------------------------------------


def _diagnostics_root(tmp_path: Path) -> tuple[types.SimpleNamespace, Path]:
    (tmp_path / "tools").mkdir()
    root = tmp_path / "runtime" / "llama.cpp"
    root.mkdir(parents=True)
    return types.SimpleNamespace(root=tmp_path, env={}, errors=[]), root


@pytest.mark.parametrize(
    "record",
    [
        {"dir": "..", "server": f"outside/{BIN}"},
        {"dir": "b1-linux-x86_64-cpu", "server": f"../../outside/{BIN}"},
        {"dir": "b1-linux-x86_64-cpu", "server": "bin/evil.cmd"},
    ],
)
def test_diagnostics_refuses_an_unsafe_active_json(tmp_path, monkeypatch, record):
    ctx, root = _diagnostics_root(tmp_path)
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / BIN).write_bytes(b"")
    cpu = _build(root, "cpu")
    (cpu.parent / "evil.cmd").write_bytes(b"@echo off\n")
    (root / "active.json").write_text(
        json.dumps({"version": "b1", "backend": "cpu", "asset": "a.zip", **record}),
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/usr/bin/llama-server")

    server, source, recorded = diagnostics.find_llama_server(ctx, None)

    assert server is None
    assert source.startswith("active.json")
    assert recorded == {"version": "b1", "backend": "cpu", "asset": "a.zip"}


def test_diagnostics_reports_a_sound_active_json(tmp_path):
    ctx, root = _diagnostics_root(tmp_path)
    cpu = _build(root, "cpu")
    _activate(root, "cpu")

    server, source, _recorded = diagnostics.find_llama_server(ctx, None)

    assert server is not None
    assert server.resolve() == cpu.resolve()
    assert source == "active.json"


def test_diagnostics_reports_the_build_of_the_profile_backend(tmp_path, monkeypatch):
    ctx, root = _diagnostics_root(tmp_path)
    monkeypatch.setattr(llama_install, "detect_platform", lambda: ("linux", "x86_64"))
    (tmp_path / "tools" / "llama.yaml").write_text(LLAMA_YAML, encoding="utf-8")
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "example-gpu.yaml").write_text(
        "profile:\n  id: example-gpu\n  role: serving\n  llama:\n    backend: vulkan\n",
        encoding="utf-8",
    )
    _build(root, "cpu")
    vulkan = _build(root, "vulkan")
    _activate(root, "cpu")

    server, source, recorded = diagnostics.find_llama_server(ctx, "example-gpu")

    assert server == vulkan.resolve(), "the binary run-all would start"
    assert source == "profile backend"
    assert recorded == {"version": "b1", "backend": "vulkan"}

    (vulkan.parent.parent / ".polder-llama.json").unlink()  # not setup-llama's any more
    server, source, _recorded = diagnostics.find_llama_server(ctx, "example-gpu")
    assert server is None
    assert source.startswith("profile backend (refused")
