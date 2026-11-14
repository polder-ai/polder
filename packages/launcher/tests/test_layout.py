"""Tests for finding the installation and the launcher's view of the data directory.

uv run pytest packages/launcher/tests/test_layout.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

from polder_launcher import layout
from polder_launcher.layout import LauncherError, find_root, load_installation

REPO = Path(__file__).resolve().parents[3]


def _checkout(path: Path) -> Path:
    (path / "tools").mkdir(parents=True)
    (path / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    return path


def _outside(root: Path) -> Path:
    """A module location with no installation above it (the package is installed elsewhere)."""
    folder = root.parent / "site-packages" / "polder_launcher"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "layout.py"


def test_polder_root_wins(tmp_path):
    root = _checkout(tmp_path / "elsewhere")
    nowhere = tmp_path / "empty"
    nowhere.mkdir()

    assert find_root({"POLDER_ROOT": str(root)}, cwd=nowhere, module_file=nowhere / "x.py") == root


def test_a_polder_root_without_run_all_is_an_error(tmp_path):
    with pytest.raises(LauncherError, match="POLDER_ROOT"):
        find_root({"POLDER_ROOT": str(tmp_path)}, cwd=tmp_path, module_file=tmp_path / "x.py")


def test_the_working_directory_or_a_parent_is_found(tmp_path):
    root = _checkout(tmp_path / "polder")
    inside = root / "docs" / "operations"
    inside.mkdir(parents=True)

    assert find_root({}, cwd=inside, module_file=tmp_path / "x.py") == root


def test_the_installation_the_package_lives_in_wins_over_the_working_directory(tmp_path):
    root = _checkout(tmp_path / "polder")
    module = root / "packages" / "launcher" / "src" / "polder_launcher" / "layout.py"
    # A folder that also holds a tools/run-all.py, for example an untrusted download.
    other = _checkout(tmp_path / "downloads" / "other")

    assert find_root({}, cwd=other, module_file=module) == root


def test_the_dot_env_is_parsed_without_running_anything(tmp_path):
    root = _checkout(tmp_path / "polder")
    marker = tmp_path / "executed"
    (root / "tools" / "bootstrap_helpers.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    (root / ".env").write_text(
        f"# comment\nexport POLDER_DATA_DIR='{tmp_path / 'd'}'\nPOLDER_DATA_DIR=/second\n",
        encoding="utf-8",
    )

    installation = load_installation({}, cwd=root, module_file=_outside(root))

    assert installation.data_dir == tmp_path / "d"
    assert not marker.exists()


def test_no_installation_says_where_to_run(tmp_path):
    with pytest.raises(LauncherError, match="inside the Polder folder"):
        find_root({}, cwd=tmp_path, module_file=tmp_path / "x.py")


def test_without_a_data_dir_run_file_and_logs_stay_in_the_checkout(tmp_path):
    root = _checkout(tmp_path / "polder")

    installation = load_installation({}, cwd=root, module_file=_outside(root))

    assert installation.run_file == root / "data" / "run.json"
    assert installation.log_dir == root / "data" / "logs" / "run-all"


def test_the_data_dir_from_dot_env_counts_like_for_run_all(tmp_path):
    root = _checkout(tmp_path / "polder")
    data = tmp_path / "Zoë" / "Polder"
    (root / ".env").write_text(f'POLDER_DATA_DIR="{data}"\nOTHER=1\n', encoding="utf-8")

    installation = load_installation({}, cwd=root, module_file=_outside(root))

    assert installation.run_file == data / "run.json"
    assert installation.log_dir == data / "logs" / "run-all"
    assert "OTHER" not in installation.env, "run-all loads the rest of .env itself"


def test_the_shell_wins_over_dot_env(tmp_path):
    root = _checkout(tmp_path / "polder")
    (root / ".env").write_text(f"POLDER_DATA_DIR={tmp_path / 'from-env-file'}\n", encoding="utf-8")
    shell = tmp_path / "from-shell"

    installation = load_installation(
        {"POLDER_DATA_DIR": str(shell)}, cwd=root, module_file=_outside(root)
    )

    assert installation.run_file == shell / "run.json"


def test_a_relative_data_dir_is_refused(tmp_path):
    root = _checkout(tmp_path / "polder")

    with pytest.raises(LauncherError, match="absolute"):
        load_installation({"POLDER_DATA_DIR": "relative"}, cwd=root, module_file=_outside(root))


def test_the_installation_does_not_show_its_environment(tmp_path):
    root = _checkout(tmp_path / "polder")
    installation = load_installation(
        {"SECRET_TOKEN": "s3cret"}, cwd=root, module_file=_outside(root)
    )

    assert "s3cret" not in repr(installation)
    assert installation.run_all == root / layout.RUN_ALL
