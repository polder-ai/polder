"""Static checks of .github/workflows/release.yml: the release pipeline's security contract.

Offline: the workflow file is parsed, never run. These tests pin what ADR 0014 and the issue
promise: every action pinned to a commit, no permissions by default, write access for the
release job only, no secrets beyond the automatic token, a clean-checkout build, and a draft
release created with the ``gh`` CLI.

    uv run pytest tools/tests/test_release_workflow.py -q
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"

#: ``owner/name[/path]@<40 hex> # <version>``, as ci.yml and security.yml pin their actions.
PINNED_USES = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*\s*$")
SECRET_REF = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)")


@pytest.fixture(scope="module")
def text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workflow(text: str) -> dict[str, Any]:
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    return data


def _jobs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _run_text(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _release_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return _jobs(workflow)["release"]


def _build_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return _jobs(workflow)["build"]


def test_workflow_parses_and_runs_on_version_tags_only(workflow: dict[str, Any]) -> None:
    # PyYAML reads the bare key `on` as the boolean True.
    trigger = workflow.get("on", workflow.get(True))
    assert trigger == {"push": {"tags": ["v*"]}}
    assert set(_jobs(workflow)) == {"build", "release"}


def test_file_uses_lf_line_endings() -> None:
    assert b"\r" not in WORKFLOW.read_bytes()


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


def test_no_local_docker_or_container_actions(workflow: dict[str, Any]) -> None:
    for job in _jobs(workflow).values():
        assert "container" not in job
        assert "services" not in job
        for step in _steps(job):
            uses = str(step.get("uses", ""))
            assert not uses.startswith(("./", "docker://")), uses


def test_no_third_party_release_action(workflow: dict[str, Any]) -> None:
    allowed_owners = {"actions", "astral-sh", "pnpm"}
    for job in _jobs(workflow).values():
        for step in _steps(job):
            if "uses" in step:
                owner = str(step["uses"]).split("/", 1)[0]
                assert owner in allowed_owners, step["uses"]


def test_top_level_permissions_are_empty(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {}


def test_only_the_release_job_has_write_permissions(workflow: dict[str, Any]) -> None:
    for name, job in _jobs(workflow).items():
        permissions = job.get("permissions")
        assert isinstance(permissions, dict), f"{name} must declare its permissions"
        writes = {scope for scope, level in permissions.items() if level == "write"}
        if name == "release":
            assert writes == {"contents", "id-token", "attestations"}
        else:
            assert writes == set(), f"{name} must not write: {permissions}"
            assert permissions == {"contents": "read"}


def test_build_never_sees_the_token_or_other_secrets(workflow: dict[str, Any], text: str) -> None:
    dumped = yaml.safe_dump(_build_job(workflow))
    assert "secrets." not in dumped
    assert "GITHUB_TOKEN" not in dumped
    assert "pull_request_target" not in text


def test_only_the_automatic_token_is_used_as_a_secret(text: str) -> None:
    assert set(SECRET_REF.findall(text)) <= {"GITHUB_TOKEN"}
    assert "secrets: inherit" not in text


def test_checkouts_do_not_persist_credentials(workflow: dict[str, Any]) -> None:
    checkouts = [
        step
        for job in _jobs(workflow).values()
        for step in _steps(job)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkouts
    for step in checkouts:
        assert step["with"]["persist-credentials"] is False


def test_build_covers_windows_x64_and_macos_arm64(workflow: dict[str, Any]) -> None:
    job = _build_job(workflow)
    entries = job["strategy"]["matrix"]["include"]
    assert {(entry["os"], entry["target"]) for entry in entries} == {
        ("windows-latest", "windows-x86_64"),
        ("macos-14", "macos-arm64"),
    }
    assert job["runs-on"] == "${{ matrix.os }}"


def test_build_installs_from_the_lockfiles(workflow: dict[str, Any]) -> None:
    commands = _run_text(_build_job(workflow))
    assert "uv sync --locked --all-packages" in commands
    assert "pnpm install --frozen-lockfile" in commands


def test_build_runs_build_bundle_without_allow_dirty(workflow: dict[str, Any]) -> None:
    commands = _run_text(_build_job(workflow))
    assert "tools/build-bundle.py" in commands
    assert "--allow-dirty" not in commands
    assert "--release" in commands
    # The synced environment of the previous step is used as it is.
    assert 'uv run --no-sync python tools/build-bundle.py --release "${TAG#v}"' in commands
    assert "SOURCE_DATE_EPOCH" in commands


def test_the_tag_reaches_the_shell_through_the_environment(workflow: dict[str, Any]) -> None:
    # No ${{ }} expression inside a script: a tag name must never become shell code.
    for job in _jobs(workflow).values():
        for step in _steps(job):
            assert "${{" not in str(step.get("run", "")), step.get("name", step.get("run"))
    build = next(s for s in _steps(_build_job(workflow)) if "build-bundle" in str(s.get("run")))
    assert build["env"]["TAG"] == "${{ github.ref_name }}"
    assert '"${TAG#v}"' in build["run"]


def test_build_uploads_the_zip_and_its_checksum(workflow: dict[str, Any]) -> None:
    uploads = [
        step
        for step in _steps(_build_job(workflow))
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    options = uploads[0]["with"]
    assert options["name"] == "bundle-${{ matrix.target }}"
    # `.zip*` covers `.zip` and `.zip.sha256`, and not the unpacked folder next to them.
    assert options["path"] == "build/bundle/polder-*-${{ matrix.target }}.zip*"
    assert options["if-no-files-found"] == "error"


def test_builds_use_no_dependency_cache(workflow: dict[str, Any]) -> None:
    for step in _steps(_build_job(workflow)):
        options = step.get("with") or {}
        assert options.get("enable-cache") is not True
        assert "cache" not in options
        # setup-node caches by itself when package.json names a packageManager.
        if str(step.get("uses", "")).startswith("actions/setup-node@"):
            assert options["package-manager-cache"] is False
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
            assert options["enable-cache"] is False


def test_uv_is_pinned_to_an_exact_version(workflow: dict[str, Any]) -> None:
    setup = next(
        step
        for step in _steps(_build_job(workflow))
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(setup["with"]["version"]))


def test_build_only_runs_for_a_tag_on_main(workflow: dict[str, Any]) -> None:
    steps = _steps(_build_job(workflow))
    checkout = next(
        i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert steps[checkout]["with"]["fetch-depth"] == 0
    assert steps[checkout]["with"]["persist-credentials"] is False
    guard = next(i for i, s in enumerate(steps) if "merge-base --is-ancestor" in str(s.get("run")))
    build = next(i for i, s in enumerate(steps) if "build-bundle" in str(s.get("run")))
    assert checkout < guard < build
    assert 'merge-base --is-ancestor "$GITHUB_SHA" origin/main' in steps[guard]["run"]


def test_release_needs_the_build_and_runs_on_linux(workflow: dict[str, Any]) -> None:
    job = _release_job(workflow)
    assert job["needs"] == "build"
    assert job["runs-on"] == "ubuntu-latest"


def test_release_does_not_check_out_the_repository(workflow: dict[str, Any]) -> None:
    uses = [str(step.get("uses", "")) for step in _steps(_release_job(workflow))]
    assert not any(item.startswith("actions/checkout@") for item in uses)
    assert any(item.startswith("actions/download-artifact@") for item in uses)


def test_release_verifies_the_checksums_before_creating_anything(
    workflow: dict[str, Any],
) -> None:
    commands = [str(step.get("run", "")) for step in _steps(_release_job(workflow))]
    check = next(i for i, run in enumerate(commands) if "sha256sum --check" in run)
    create = next(i for i, run in enumerate(commands) if "gh release create" in run)
    assert check < create


def test_release_expects_exactly_the_two_bundles_and_their_checksums(
    workflow: dict[str, Any],
) -> None:
    steps = _steps(_release_job(workflow))
    check = next(s for s in steps if "sha256sum --check" in str(s.get("run")))
    run = check["run"]
    for name in (
        "polder-${version}-macos-arm64.zip",
        "polder-${version}-macos-arm64.zip.sha256",
        "polder-${version}-windows-x86_64.zip",
        "polder-${version}-windows-x86_64.zip.sha256",
    ):
        assert f'"{name}"' in run
    assert 'version="${TAG#v}"' in run
    assert 'if [[ "$found" != "$expected" ]]' in run
    # The listing comes before the checksum check, which comes before attestation and release.
    assert run.index('"$found" != "$expected"') < run.index("sha256sum --check")
    assert steps.index(check) < min(
        i for i, s in enumerate(steps) if "attest-build-provenance" in str(s.get("uses"))
    )


def test_release_checks_the_tag_still_points_at_the_built_commit(
    workflow: dict[str, Any],
) -> None:
    steps = _steps(_release_job(workflow))
    check = next(s for s in steps if "git/ref/tags/$TAG" in str(s.get("run")))
    run = check["run"]
    # An annotated tag is followed through its tag object to the commit.
    assert 'if [[ "$type" == "tag" ]]' in run
    assert "git/tags/$sha" in run
    assert 'if [[ "$sha" != "$GITHUB_SHA" ]]' in run
    assert check["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    # Before anything is attested or created.
    first_effect = min(
        i
        for i, s in enumerate(steps)
        if "attest-build-provenance" in str(s.get("uses"))
        or "gh release create" in str(s.get("run"))
    )
    assert steps.index(check) < first_effect


def test_release_is_created_as_a_draft_with_gh(workflow: dict[str, Any]) -> None:
    commands = _run_text(_release_job(workflow))
    assert "gh release create" in commands
    assert "--draft" in commands
    assert "--verify-tag" in commands
    # Never published by the workflow.
    assert "gh release edit" not in commands
    assert "--draft=false" not in commands
    step = next(
        s for s in _steps(_release_job(workflow)) if "gh release create" in str(s.get("run", ""))
    )
    assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_attestation_runs_only_while_the_repository_is_public(workflow: dict[str, Any]) -> None:
    attest = [
        step
        for step in _steps(_release_job(workflow))
        if str(step.get("uses", "")).startswith("actions/attest-build-provenance@")
    ]
    assert len(attest) == 1
    assert attest[0]["if"] == "${{ !github.event.repository.private }}"
    assert attest[0]["with"]["subject-path"] == "dist/*.zip"
    assert "attest-build-provenance" not in yaml.safe_dump(_build_job(workflow))


def test_every_job_has_a_timeout(workflow: dict[str, Any]) -> None:
    for name, job in _jobs(workflow).items():
        timeout = job.get("timeout-minutes")
        assert isinstance(timeout, int), f"{name} has no timeout-minutes"
        assert 0 < timeout <= 120, f"{name}: {timeout}"


def test_runs_are_serialized_per_tag_and_never_cancelled(workflow: dict[str, Any]) -> None:
    concurrency = workflow["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False
