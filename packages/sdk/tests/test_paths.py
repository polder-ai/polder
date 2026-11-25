"""Tests for polder_sdk.paths: the checkout and data-directory layouts.

Every test passes its own environment or sets it on a monkeypatched os.environ, so none reads
or writes the real home directory.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from polder_sdk import paths
from polder_sdk.platform_config import (
    PlatformConfigError,
    configured_models_dir,
    platform_config_path,
)

#: A data directory with a space and non-ASCII characters, like a real Windows profile.
AWKWARD = "Zoë Müller/App Data/Polder"
#: The Windows profile folder of such a user; the drive letter is the point of these tests.
WIN_PROFILE = r"C:\Users\Zoë Müller"  # hygiene: allow


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("POLDER_CONFIG", paths.ENV_DATA_DIR, paths.ENV_HF_HOME):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path / "repo"))
    (tmp_path / "repo").mkdir()


# ---- OS defaults -------------------------------------------------------------------------


def test_default_on_windows_uses_localappdata_with_spaces_and_umlauts() -> None:
    local = WIN_PROFILE + r"\AppData\Local"
    got = paths.default_data_dir_for("win32", {"LOCALAPPDATA": local}, WIN_PROFILE)
    assert got == PureWindowsPath(WIN_PROFILE, "AppData", "Local", "Polder")
    assert str(got) == WIN_PROFILE + r"\AppData\Local\Polder"


def test_default_on_windows_without_localappdata_falls_back_to_the_profile() -> None:
    got = paths.default_data_dir_for("win32", {}, WIN_PROFILE)
    assert got == PureWindowsPath(WIN_PROFILE, "AppData", "Local", "Polder")


def test_default_on_macos() -> None:
    got = paths.default_data_dir_for("darwin", {"XDG_DATA_HOME": "/ignored"}, "/Users/zoë")
    assert got == PurePosixPath("/Users/zoë/Library/Application Support/Polder")


@pytest.mark.parametrize(
    ("xdg", "expected"),
    [
        ("", "/home/zoë/.local/share/polder"),
        ("/srv/xdg data", "/srv/xdg data/polder"),
        ("relative/xdg", "/home/zoë/.local/share/polder"),  # the XDG spec ignores relative
    ],
)
def test_default_on_linux_follows_xdg(xdg: str, expected: str) -> None:
    got = paths.default_data_dir_for("linux", {"XDG_DATA_HOME": xdg}, "/home/zoë")
    assert got == PurePosixPath(expected)


def test_default_data_dir_never_depends_on_the_variable(tmp_path: Path) -> None:
    env = {paths.ENV_DATA_DIR: str(tmp_path / "elsewhere")}
    got = paths.default_data_dir(env=env, home=tmp_path)
    assert got != tmp_path / "elsewhere"
    assert got.is_relative_to(tmp_path)
    assert got.name in (paths.APP_DIR_NAME, paths.APP_DIR_NAME_LINUX)


# ---- checkout mode -----------------------------------------------------------------------


def test_checkout_mode_has_no_data_dir() -> None:
    for env in ({}, {paths.ENV_DATA_DIR: ""}, {paths.ENV_DATA_DIR: "   "}):
        assert paths.data_dir(env) is None
        assert paths.config_dir(env) is None
        assert paths.platform_config_file(env) is None
        assert paths.agent_config_file("filesystem", env) is None
        assert paths.config_file_for("agents/filesystem/config.yaml", env) is None
        assert paths.agent_index_dir("filesystem", env) is None
        assert paths.db_dir(env) is None
        assert paths.logs_dir("api", env) is None
        assert paths.branding_dir(env) is None
        assert paths.relocated_models_dir(None, env) is None
        assert paths.hf_home(None, env) is None


def test_checkout_mode_models_stay_in_the_repository(tmp_path: Path) -> None:
    assert paths.models_dir(tmp_path, None, {}) == tmp_path / "models"


@pytest.mark.parametrize(
    "value",
    ["data/filesystem.db", "data", "logs/filesystem.log", "exports", "../x/y.db", "./data/m"],
)
def test_relocate_in_checkout_mode_is_the_old_anchor(tmp_path: Path, value: str) -> None:
    """Byte-for-byte what the agents' `_anchor` and run-all's `REPO_ROOT / model` produced."""
    base = tmp_path / "agents" / "filesystem"
    got = paths.relocate(value, checkout_base=base, target=None, folder="data")
    assert got == str(base / Path(value))


@pytest.mark.parametrize("value", ["", ":memory:"])
def test_relocate_passes_special_values_through(tmp_path: Path, value: str) -> None:
    assert paths.relocate(value, checkout_base=tmp_path, target=tmp_path / "t", folder="data") == (
        value
    )


def test_relocate_keeps_absolute_paths(tmp_path: Path) -> None:
    absolute = str(tmp_path / "abs" / "x.db")
    assert (
        paths.relocate(absolute, checkout_base=tmp_path, target=tmp_path / "t", folder="data")
        == absolute
    )


# ---- data-directory mode -----------------------------------------------------------------


def test_data_mode_layout(tmp_path: Path) -> None:
    data = tmp_path / AWKWARD
    env = {paths.ENV_DATA_DIR: str(data)}

    assert paths.data_dir(env) == data
    assert paths.config_dir(env) == data / "config"
    assert paths.platform_config_file(env) == data / "config" / "polder.yaml"
    assert paths.agent_config_file("jira", env) == data / "config" / "agents" / "jira" / (
        "config.yaml"
    )
    assert paths.config_file_for("agents/jira/config.yaml", env) == paths.agent_config_file(
        "jira", env
    )
    assert paths.agent_index_dir("jira", env) == data / "index" / "jira"
    assert paths.db_dir(env) == data / "db"
    assert paths.logs_dir(None, env) == data / "logs"
    assert paths.logs_dir("api", env) == data / "logs" / "api"
    assert paths.branding_dir(env) == data / "branding"
    assert paths.models_dir(tmp_path / "repo", None, env) == data / "models"
    assert paths.hf_home(None, env) == data / "models" / "huggingface"


def test_relative_data_dir_is_refused() -> None:
    with pytest.raises(paths.DataDirError, match="absolute"):
        paths.data_dir({paths.ENV_DATA_DIR: "relative/polder"})


def test_the_index_state_file_sits_next_to_state_json(tmp_path: Path) -> None:
    data = tmp_path / AWKWARD
    assert paths.index_state_file({paths.ENV_DATA_DIR: str(data)}) == data / "index-state.json"
    assert paths.index_state_file({}, root=tmp_path) == tmp_path / "data" / "index-state.json"
    # Without a root, the checkout is POLDER_ROOT (as for state.json).
    assert paths.index_state_file({}) == tmp_path / "repo" / "data" / "index-state.json"
    with pytest.raises(paths.DataDirError, match="absolute"):
        paths.index_state_file({paths.ENV_DATA_DIR: "relative/polder"})


@pytest.mark.parametrize(
    ("value", "folder", "rest"),
    [
        ("data/filesystem.db", "data", ("filesystem.db",)),
        ("data", "data", ()),
        ("./data/media", "data", ("media",)),
        ("exports", "data", ("exports",)),
        ("logs/potential-domains.csv", "logs", ("potential-domains.csv",)),
        ("models/Qwen.gguf", "models", ("Qwen.gguf",)),
        ("custom/x.db", "data", ("custom", "x.db")),
    ],
)
def test_relocate_in_data_mode(
    tmp_path: Path, value: str, folder: str, rest: tuple[str, ...]
) -> None:
    target = tmp_path / AWKWARD / "index" / "filesystem"
    got = paths.relocate(value, checkout_base=tmp_path / "repo", target=target, folder=folder)
    assert got == str(target.joinpath(*rest))


def test_models_dir_override_wins_in_both_modes(tmp_path: Path) -> None:
    override = tmp_path / "Große Platte" / "models"
    for env in ({}, {paths.ENV_DATA_DIR: str(tmp_path / AWKWARD)}):
        assert paths.models_dir(tmp_path / "repo", str(override), env) == override
        assert paths.hf_home(str(override), env) == override / "huggingface"


def test_relative_models_dir_override_is_refused(tmp_path: Path) -> None:
    with pytest.raises(paths.DataDirError, match="modelsDir"):
        paths.relocated_models_dir("models", {})


# ---- polder.yaml lookup and paths.modelsDir ----------------------------------------------


def test_platform_config_in_data_dir_comes_before_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "polder.yaml").write_text("language: en\n", encoding="utf-8")
    (repo / "polder.example.yaml").write_text("language: en\n", encoding="utf-8")
    data = tmp_path / AWKWARD
    monkeypatch.setenv(paths.ENV_DATA_DIR, str(data))

    # Not there yet: the repository's own lookup order still applies.
    assert platform_config_path() == repo / "polder.yaml"
    (repo / "polder.yaml").unlink()
    assert platform_config_path() == repo / "polder.example.yaml"

    (data / "config").mkdir(parents=True)
    (data / "config" / "polder.yaml").write_text("language: nl\n", encoding="utf-8")
    assert platform_config_path() == data / "config" / "polder.yaml"

    # POLDER_CONFIG still wins over everything.
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("language: en\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(explicit))
    assert platform_config_path() == explicit


def test_checkout_mode_ignores_a_config_dir_it_was_not_pointed_at(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "polder.example.yaml").write_text("language: en\n", encoding="utf-8")
    assert platform_config_path() == repo / "polder.example.yaml"


def test_configured_models_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    config = repo / "polder.yaml"
    config.write_text("language: en\n", encoding="utf-8")
    assert configured_models_dir() is None

    monkeypatch.setenv(paths.ENV_DATA_DIR, str(tmp_path / AWKWARD))
    assert configured_models_dir() == tmp_path / AWKWARD / "models"

    target = tmp_path / "Große Platte" / "models"
    config.write_text(f"paths:\n  modelsDir: '{target}'\n", encoding="utf-8")
    assert configured_models_dir() == target
    monkeypatch.delenv(paths.ENV_DATA_DIR)
    assert configured_models_dir() == target


@pytest.mark.parametrize("value", ["models", "42", "[a]"])
def test_configured_models_dir_rejects_bad_values(tmp_path: Path, value: str) -> None:
    (tmp_path / "repo" / "polder.yaml").write_text(
        f"paths:\n  modelsDir: {value}\n", encoding="utf-8"
    )
    with pytest.raises(PlatformConfigError, match="modelsDir"):
        configured_models_dir()


def test_the_example_config_relocates_nothing() -> None:
    example = Path(__file__).resolve().parents[3] / "polder.example.yaml"
    assert configured_models_dir(example) is None


# ---- cases shared with the gateway (apps/api/src/config/data-dir.spec.ts) ------------------

CASES = json.loads((Path(__file__).parent / "path_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES["dirValues"], ids=lambda c: c["value"])
@pytest.mark.parametrize("platform", ["posix", "win32"])
def test_shared_absolute_dir_cases(case: dict[str, str], platform: str) -> None:
    windows = platform == "win32"
    if case[platform] == "ok":
        paths.absolute_dir_value(case["value"], "X", windows=windows)
    else:
        with pytest.raises(paths.DataDirError, match="absolute"):
            paths.absolute_dir_value(case["value"], "X", windows=windows)


@pytest.mark.parametrize("case", CASES["relocate"], ids=lambda c: c["value"])
def test_shared_relocate_cases(tmp_path: Path, case: dict[str, object]) -> None:
    target = tmp_path / AWKWARD / "index" / "filesystem"
    value, folder, result = str(case["value"]), str(case["folder"]), case["result"]
    if result is None:
        with pytest.raises(paths.DataDirError, match="use an absolute path"):
            paths.relocate(value, checkout_base=tmp_path, target=target, folder=folder)
    else:
        assert isinstance(result, list)
        got = paths.relocate(value, checkout_base=tmp_path, target=target, folder=folder)
        assert got == str(target.joinpath(*result))


def test_checkout_mode_still_allows_climbing_out(tmp_path: Path) -> None:
    """Escapes are refused only in data-directory mode; a checkout keeps its old anchoring."""
    got = paths.relocate("data/../../../x", checkout_base=tmp_path, target=None, folder="data")
    assert got == str(tmp_path / "data/../../../x")


def test_a_data_dir_relocate_refusal_reaches_model_path(tmp_path: Path) -> None:
    with pytest.raises(paths.DataDirError):
        paths.model_path("models/../../evil.gguf", root=tmp_path, models=tmp_path / "m")


# ---- home expansion ------------------------------------------------------------------------


def test_only_the_own_home_expands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert paths.data_dir({paths.ENV_DATA_DIR: "~/Polder"}) == tmp_path / "Polder"
    assert paths.data_dir({paths.ENV_DATA_DIR: "~"}) == tmp_path
    with pytest.raises(paths.DataDirError, match="absolute"):
        paths.data_dir({paths.ENV_DATA_DIR: "~root/Polder"})


def test_an_unknown_home_is_a_data_dir_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_home() -> Path:
        raise RuntimeError("no home directory")

    monkeypatch.setattr(paths.Path, "home", staticmethod(no_home))
    with pytest.raises(paths.DataDirError, match="cannot expand"):
        paths.data_dir({paths.ENV_DATA_DIR: "~/Polder"})


# ---- owner-only folders --------------------------------------------------------------------

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and owners")


@posix_only
def test_the_data_dir_and_its_folders_are_created_owner_only(tmp_path: Path) -> None:
    data = tmp_path / AWKWARD
    old = os.umask(0o022)
    try:
        assert paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)}) == data
    finally:
        os.umask(old)
    for folder in (data, data.parent, *(data / name for name in paths.TOP_LEVEL_DIRS)):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder
    assert paths.private_dir_problems(data / "config") == []


def test_checkout_mode_creates_nothing(tmp_path: Path) -> None:
    assert paths.ensure_data_dir({}) is None


@posix_only
def test_an_existing_folder_keeps_its_mode_and_is_reported(tmp_path: Path) -> None:
    shared = tmp_path / "shared models"
    shared.mkdir()
    shared.chmod(0o777)
    paths.ensure_private_dir(shared)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o777
    assert any("writable by other users" in p for p in paths.private_dir_problems(shared))


def test_a_missing_folder_has_no_problems(tmp_path: Path) -> None:
    assert paths.private_dir_problems(tmp_path / "missing") == []
