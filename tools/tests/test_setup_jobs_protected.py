"""The filesystem-root step refuses Polder's own folders as a corpus (#53).

A folder that is, contains, or lies inside the data directory or the installation would put
Polder's configs and tokens into the index. Folders are temporary, or paths of this checkout
that are only compared, never read.

    uv run pytest tools/tests/test_setup_jobs_protected.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import setup_jobs
from setup_jobs import JobError

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.fixture
def data(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "Polder"
    (folder / "config").mkdir(parents=True)
    monkeypatch.setenv("POLDER_DATA_DIR", str(folder))
    return folder


def test_the_data_directory_itself_is_refused(data):
    with pytest.raises(JobError, match="inside Polder's data directory"):
        setup_jobs.check_folder(str(data))


def test_a_folder_inside_the_data_directory_is_refused(data):
    with pytest.raises(JobError, match="inside Polder's data directory"):
        setup_jobs.check_folder(str(data / "config"))


def test_a_folder_that_contains_the_data_directory_is_refused(data):
    with pytest.raises(JobError, match="contains Polder's data directory"):
        setup_jobs.check_folder(str(data.parent))


def test_a_neighbour_that_only_shares_the_name_prefix_is_fine(data):
    neighbour = data.parent / "Polder-documents"
    neighbour.mkdir()

    with pytest.raises(JobError):
        setup_jobs.check_folder(str(data / "config"))
    assert setup_jobs.check_folder(str(neighbour)) == []


def test_the_installation_and_what_holds_or_lies_in_it_is_refused(monkeypatch):
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)

    with pytest.raises(JobError, match="inside the Polder installation"):
        setup_jobs.check_folder(str(REPO_ROOT))
    with pytest.raises(JobError, match="inside the Polder installation"):
        setup_jobs.check_folder(str(REPO_ROOT / "agents"))
    with pytest.raises(JobError, match="contains the Polder installation"):
        setup_jobs.check_folder(str(REPO_ROOT.parent))


def test_a_link_into_the_data_directory_is_refused_after_resolving(data, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(setup_jobs, "_resolved", lambda path: str(data / "config"))

    with pytest.raises(JobError, match="inside Polder's data directory"):
        setup_jobs.check_folder(str(elsewhere))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths are case-insensitive")
def test_the_comparison_ignores_case_on_windows(data):
    with pytest.raises(JobError, match="inside Polder's data directory"):
        setup_jobs.check_folder(str(data.parent / "POLDER" / "CONFIG"))
