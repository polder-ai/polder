"""Static checks that every Node.js pin in the repository names the same major line (#162, #163).

Offline: only files are read. `.node-version` decides the major. The bundle pin, the type
packages, the `engines` range, and the CI jobs must agree with it, so a move to a new LTS line
cannot leave one of them behind.

    uv run pytest tools/tests/test_node_line.py -q
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
NODE_VERSION_FILE = REPO_ROOT / ".node-version"
BUNDLE_YAML = REPO_ROOT / "tools" / "bundle.yaml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ROOT_PACKAGE = REPO_ROOT / "package.json"
TYPES_PACKAGES = (
    REPO_ROOT / "apps" / "api" / "package.json",
    REPO_ROOT / "apps" / "web" / "package.json",
)

#: One release keeps testing the previous LTS line, which is two majors back.
PREVIOUS_LTS_STEP = 2


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def major() -> int:
    text = NODE_VERSION_FILE.read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9]+", text), f".node-version must be a bare major, found {text!r}"
    return int(text)


@pytest.fixture(scope="module")
def ci_jobs() -> dict[str, dict[str, Any]]:
    jobs = _load_yaml(CI_WORKFLOW)["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _setup_node_options(job: dict[str, Any]) -> dict[str, Any]:
    found = [
        step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/setup-node@")
    ]
    assert len(found) == 1
    options = found[0]["with"]
    assert isinstance(options, dict)
    return options


def test_node_version_file_is_a_bare_even_major(major: int) -> None:
    # Odd majors are never LTS lines.
    assert major % 2 == 0


def test_bundle_pins_a_node_release_of_that_major(major: int) -> None:
    node = _load_yaml(BUNDLE_YAML)["node"]
    version = str(node["version"])
    assert version.split(".")[0] == str(major), f"bundle.yaml node.version {version}"
    assets = node["assets"]
    assert assets
    for target, asset in assets.items():
        assert str(asset["name"]).startswith(f"node-v{version}-"), f"{target}: {asset['name']}"


@pytest.mark.parametrize("path", TYPES_PACKAGES, ids=lambda p: p.parent.name)
def test_types_node_follows_the_major(path: Path, major: int) -> None:
    pinned = _load_json(path)["devDependencies"]["@types/node"]
    assert str(pinned).startswith(f"^{major}."), f"{path.name}: @types/node {pinned}"


def test_engines_range_does_not_exclude_the_major(major: int) -> None:
    node_range = str(_load_json(ROOT_PACKAGE)["engines"]["node"])
    floors = re.findall(r">=\s*([0-9]+)\.[0-9]+", node_range)
    assert floors, f"no >=X.Y clause in engines.node {node_range!r}"
    assert int(floors[-1]) <= major


@pytest.mark.parametrize("job_id", ["typescript", "typescript-os"])
def test_ci_jobs_read_the_node_version_file(
    ci_jobs: dict[str, dict[str, Any]], job_id: str
) -> None:
    options = _setup_node_options(ci_jobs[job_id])
    assert options["node-version-file"] == ".node-version"
    assert "node-version" not in options


def test_previous_lts_job_tests_two_majors_back(
    ci_jobs: dict[str, dict[str, Any]], major: int
) -> None:
    if "typescript-previous-lts" not in ci_jobs:
        pytest.skip("the previous-LTS job was removed")
    options = _setup_node_options(ci_jobs["typescript-previous-lts"])
    assert str(options["node-version"]) == str(major - PREVIOUS_LTS_STEP)
