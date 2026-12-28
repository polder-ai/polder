"""Static checks of .github/workflows/bundle.yml: the bundle build on pull requests (#100).

Offline: the workflow file is parsed, never run. These tests pin what the issue promises: the
workflow runs for pull requests that change the bundle build, builds the macOS arm64 bundle with
the actions, pins, and commands of release.yml, ends after the ZIP check, and uploads nothing. It
holds no write permission and no secret, so a pull request from a fork can run it safely.

    uv run pytest tools/tests/test_bundle_workflow.py -q
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "bundle.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"

#: ``owner/name[/path]@<40 hex>``, as ci.yml, security.yml, and release.yml pin their actions.
PINNED_USES = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*\s*$")
SECRET_REF = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)")

#: What the issue names, and what the build reads besides: the bundle build's own inputs.
ISSUE_PATHS = {"tools/build-bundle.py", "tools/bundle.yaml", "tools/llama.yaml", "uv.lock"}
BUILD_COMMAND = 'uv run --no-sync python tools/build-bundle.py --target "$TARGET"'


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    return _load(WORKFLOW)


@pytest.fixture(scope="module")
def release() -> dict[str, Any]:
    return _load(RELEASE_WORKFLOW)


def _jobs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _build_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return _jobs(workflow)["build"]


def _run_text(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _uses(job: dict[str, Any]) -> list[str]:
    return [str(step["uses"]) for step in _steps(job) if "uses" in step]


def _step_using(job: dict[str, Any], action: str) -> dict[str, Any]:
    found = [step for step in _steps(job) if str(step.get("uses", "")).startswith(f"{action}@")]
    assert len(found) == 1, f"expected one {action} step, found {len(found)}"
    return found[0]


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    trigger = workflow.get("on", workflow.get(True))
    assert isinstance(trigger, dict)
    return trigger


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


def test_workflow_parses_with_one_build_job(workflow: dict[str, Any]) -> None:
    assert set(_jobs(workflow)) == {"build"}


def test_runs_on_pull_requests_to_main_and_release_lines_and_by_hand(
    workflow: dict[str, Any],
) -> None:
    trigger = _triggers(workflow)
    assert set(trigger) == {"pull_request", "workflow_dispatch"}
    pull_request = trigger["pull_request"]
    assert set(pull_request) == {"branches", "paths"}
    assert pull_request["branches"] == ["main", "release/**"]
    assert trigger["workflow_dispatch"] is None


def test_never_runs_with_the_target_branch_secrets_or_on_push(
    workflow: dict[str, Any], text: str
) -> None:
    trigger = _triggers(workflow)
    assert "push" not in trigger
    assert "pull_request_target" not in trigger
    assert "pull_request_target" not in text


def test_every_path_filter_names_something_that_exists(workflow: dict[str, Any]) -> None:
    paths = _triggers(workflow)["pull_request"]["paths"]
    assert paths
    assert len(paths) == len(set(paths))
    for entry in paths:
        if "*" in entry.removesuffix("/**"):
            # A single-level glob such as apps/*/package.json must match at least one file.
            assert list(REPO_ROOT.glob(entry)), f"{entry} matches nothing"
            continue
        target = REPO_ROOT / (entry[: -len("/**")] if entry.endswith("/**") else entry)
        if entry.endswith("/**"):
            assert target.is_dir(), f"{entry} is not a folder"
        else:
            assert target.is_file(), f"{entry} is not a file"


def test_path_filter_covers_the_issue_files_and_the_workflow_itself(
    workflow: dict[str, Any],
) -> None:
    paths = set(_triggers(workflow)["pull_request"]["paths"])
    assert paths >= ISSUE_PATHS
    assert ".github/workflows/bundle.yml" in paths
    # An action or pin bump in release.yml builds too; the parity tests tie the two together.
    assert ".github/workflows/release.yml" in paths


def test_path_filter_covers_what_the_ocr_check_runs(workflow: dict[str, Any]) -> None:
    """The build ends with reading a scan through these modules (Build.check_ocr)."""
    paths = set(_triggers(workflow)["pull_request"]["paths"])
    agent = "agents/filesystem/src/polder_agent_filesystem"
    needed = {
        f"{agent}/config.py",
        f"{agent}/processor/ocr.py",
        f"{agent}/processor/parser_registry.py",
        "packages/sdk/src/polder_sdk/bundle.py",
        "packages/sdk/src/polder_sdk/tesseract.py",
    }
    assert paths >= needed
    assert all((REPO_ROOT / path).is_file() for path in needed)


def test_path_filter_covers_the_node_inputs(workflow: dict[str, Any]) -> None:
    # The gateway in the bundle is installed from these files (#163).
    paths = set(_triggers(workflow)["pull_request"]["paths"])
    assert paths >= {
        ".node-version",
        "package.json",
        "apps/*/package.json",
        "packages/*/package.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
    }


# ---------------------------------------------------------------------------
# Permissions and secrets
# ---------------------------------------------------------------------------


def test_top_level_permissions_are_empty(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {}


def test_the_job_may_only_read_the_repository(workflow: dict[str, Any]) -> None:
    assert _build_job(workflow)["permissions"] == {"contents": "read"}


def test_no_secret_and_no_token_is_used(workflow: dict[str, Any], text: str) -> None:
    dumped = yaml.safe_dump(workflow)
    assert "secrets." not in dumped
    assert "GITHUB_TOKEN" not in dumped
    assert not SECRET_REF.findall(text)
    assert "secrets: inherit" not in text


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def test_every_action_is_pinned_to_a_commit_with_a_version_comment(text: str) -> None:
    uses_lines = [line.strip() for line in text.splitlines() if "uses:" in line]
    assert uses_lines, "the workflow uses no actions at all"
    for line in uses_lines:
        match = re.match(r"^(?:-\s+)?uses:\s+(\S+)\s*(#.*)?$", line)
        assert match, f"cannot read {line!r}"
        reference = match.group(1)
        assert PINNED_USES.match(reference), f"{reference} is not pinned to a 40-hex commit"
        assert match.group(2), f"{reference} has no version comment"
        assert VERSION_COMMENT.search(line), f"{line!r}: the comment is not a version"


def test_only_known_action_owners_and_no_container_or_local_action(
    workflow: dict[str, Any],
) -> None:
    allowed_owners = {"actions", "astral-sh", "pnpm"}
    job = _build_job(workflow)
    assert "container" not in job
    assert "services" not in job
    for step in _steps(job):
        uses = str(step.get("uses", ""))
        assert not uses.startswith(("./", "docker://")), uses
        if uses:
            assert uses.split("/", 1)[0] in allowed_owners, uses


# ---------------------------------------------------------------------------
# Parity with release.yml
# ---------------------------------------------------------------------------


def test_actions_are_the_ones_release_builds_with(
    workflow: dict[str, Any], release: dict[str, Any]
) -> None:
    released = set(_uses(_build_job(release)))
    ours = _uses(_build_job(workflow))
    assert len(ours) == len(set(ours))
    assert set(ours) <= released
    # Everything release.yml's build job sets up, except the upload that this workflow omits.
    assert released - set(ours) == {
        uses for uses in released if uses.startswith("actions/upload-artifact@")
    }


def test_toolchain_setup_is_the_one_release_uses(
    workflow: dict[str, Any], release: dict[str, Any]
) -> None:
    for action in ("astral-sh/setup-uv", "actions/setup-node"):
        ours = _step_using(_build_job(workflow), action)
        theirs = _step_using(_build_job(release), action)
        assert ours["with"] == theirs["with"], action
    assert _step_using(_build_job(workflow), "pnpm/action-setup").get("with") == _step_using(
        _build_job(release), "pnpm/action-setup"
    ).get("with")


def test_builds_on_the_runner_release_builds_macos_arm64_on(
    workflow: dict[str, Any], release: dict[str, Any]
) -> None:
    # bundle.yml builds every target release.yml builds, on the same runner image.
    released = _build_job(release)["strategy"]["matrix"]["include"]
    checked = _build_job(workflow)["strategy"]["matrix"]["include"]
    assert sorted((e["target"], e["os"]) for e in checked) == sorted(
        (e["target"], e["os"]) for e in released
    )
    assert _build_job(workflow)["runs-on"] == "${{ matrix.os }}"


def test_installs_from_the_lockfiles(workflow: dict[str, Any], release: dict[str, Any]) -> None:
    ours = {str(step["run"]) for step in _steps(_build_job(workflow)) if "run" in step}
    theirs = {str(step["run"]) for step in _steps(_build_job(release)) if "run" in step}
    for command in ("uv sync --locked --all-packages", "pnpm install --frozen-lockfile"):
        assert command in ours
        assert command in theirs


# ---------------------------------------------------------------------------
# The build step
# ---------------------------------------------------------------------------


def test_build_step_runs_build_bundle_for_macos_arm64_without_allow_dirty(
    workflow: dict[str, Any],
) -> None:
    steps = _steps(_build_job(workflow))
    builds = [step for step in steps if "tools/build-bundle.py" in str(step.get("run", ""))]
    assert len(builds) == 1
    run = str(builds[0]["run"])
    # The synced environment of the previous step is used as it is.
    assert BUILD_COMMAND in run
    assert "SOURCE_DATE_EPOCH" in run
    assert 'SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"' in run
    assert "export SOURCE_DATE_EPOCH" in run
    assert "--allow-dirty" not in _run_text(_build_job(workflow))
    # After the installs, before the ZIP check.
    index = steps.index(builds[0])
    assert index > max(i for i, s in enumerate(steps) if "uv sync" in str(s.get("run", "")))
    assert index > max(i for i, s in enumerate(steps) if "pnpm install" in str(s.get("run", "")))


# ---------------------------------------------------------------------------
# Nothing uploaded, nothing cached
# ---------------------------------------------------------------------------


def test_nothing_is_uploaded_or_released(workflow: dict[str, Any], text: str) -> None:
    uses = _uses(_build_job(workflow))
    assert not any(item.startswith("actions/upload-artifact@") for item in uses)
    assert not any(item.startswith("actions/download-artifact@") for item in uses)
    assert not any(item.startswith("actions/attest-build-provenance@") for item in uses)
    assert "gh release" not in text
    assert "upload-artifact" not in text


def test_no_dependency_cache_is_used(workflow: dict[str, Any], text: str) -> None:
    assert not any(item.startswith("actions/cache") for item in _uses(_build_job(workflow)))
    assert "actions/cache" not in text
    assert "enable-cache: true" not in text
    for step in _steps(_build_job(workflow)):
        options = step.get("with") or {}
        assert options.get("enable-cache") is not True
        assert "cache" not in options
        # setup-node caches by itself when package.json names a packageManager.
        if str(step.get("uses", "")).startswith("actions/setup-node@"):
            assert options["package-manager-cache"] is False
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
            assert options["enable-cache"] is False


def test_the_last_step_checks_the_zip_and_its_checksum(workflow: dict[str, Any]) -> None:
    steps = _steps(_build_job(workflow))
    last = str(steps[-1].get("run", ""))
    # A cross-platform check in the synced Python: the SHA-256 against the .sha256 file and a
    # CRC test of every member (unzip and shasum differ between the macOS and Windows runners).
    assert "uv run --no-sync python -" in last
    assert "hashlib.sha256" in last
    assert ".testzip()" in last
    # One clean ZIP per target: a "-dirty" bundle does not match the name.
    assert "glob(f\"polder-*-{os.environ['TARGET']}.zip\")" in last
    assert "len(zips) != 1" in last
    assert steps[-1]["env"]["TARGET"] == "${{ matrix.target }}"
    # After the build step.
    build = next(i for i, s in enumerate(steps) if "tools/build-bundle.py" in str(s.get("run")))
    assert build < len(steps) - 1


# ---------------------------------------------------------------------------
# Hygiene
# ---------------------------------------------------------------------------


def test_checkout_does_not_persist_credentials(workflow: dict[str, Any]) -> None:
    checkout = _step_using(_build_job(workflow), "actions/checkout")
    assert checkout["with"]["persist-credentials"] is False


def test_the_job_has_a_timeout_of_at_most_an_hour(workflow: dict[str, Any]) -> None:
    timeout = _build_job(workflow).get("timeout-minutes")
    assert isinstance(timeout, int)
    assert 0 < timeout <= 60


def test_no_expression_reaches_a_script(workflow: dict[str, Any]) -> None:
    for step in _steps(_build_job(workflow)):
        assert "${{" not in str(step.get("run", "")), step.get("name", step.get("run"))


def test_a_superseded_run_is_cancelled_per_reference(workflow: dict[str, Any]) -> None:
    concurrency = workflow["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is True


def test_file_uses_lf_line_endings() -> None:
    assert b"\r" not in WORKFLOW.read_bytes()
