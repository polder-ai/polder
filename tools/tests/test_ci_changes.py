"""Tests for tools/ci_changes.py and the ``changes`` and ``CI result`` jobs of ci.yml.

Offline: the script runs on fixed input, and the shell steps of the workflow run in a temporary
git repository with stand-ins for the runner's variables. The tests pin that a documentation-only
pull request skips the code jobs and nothing else does, that a missing or broken answer runs
everything, and that ``CI result`` fails unless every job that had to run passed.

    uv run pytest tools/tests/test_ci_changes.py -q
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "tools" / "ci_changes.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

CODE_JOBS = ("python", "typescript", "typescript-os")
ALWAYS = ("hygiene", "docs")

needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32", reason="runs the workflow's bash steps"
)


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("ci_changes", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _module()


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "CHANGELOG.md",
        "readme.MD",
        "docs/install.md",
        "docs/images/cited-answer.jpg",
        "docs/brand/polder-logo.svg",
        "mkdocs.yml",
        "changelog.d/247-x.fixed.md",
        "changelog.d/README.md",
    ],
)
def test_docs_paths(path: str) -> None:
    assert ci.is_docs_only(path)


@pytest.mark.parametrize(
    "path",
    [
        # Read by the bundle build and checked against the lock, in any case.
        "THIRD-PARTY-LICENSES.md",
        "third-party-licenses.md",
        # Tests read the sample corpus and its README; the bundle build copies package READMEs.
        "examples/README.md",
        "agents/filesystem/README.md",
        "tools/ci_changes.py",
        ".github/workflows/ci.yml",
        "package.json",
        # ruff checks Python and TOML files wherever they are.
        "docs/hooks.py",
        "docs/pyproject.toml",
        # Only a top-level docs/ folder counts.
        "apps/web/docs/notes.md",
        # Only Markdown files directly in changelog.d/ count.
        "changelog.d/sub/x.md",
        "changelog.d/x.py",
        # Unusual paths count as code.
        " docs/evil.py",
        "docs/x.md ",
        '"docs/\\303\\251.md"',
        "docs/../tools/x.md",
        "docs//x.md",
        "./README.md",
        "docs\\x.md",
        "docs/a\nb.md",
        "",
    ],
)
def test_code_paths(path: str) -> None:
    assert not ci.is_docs_only(path)


def test_needs_code() -> None:
    assert not ci.needs_code(["README.md", "docs/install.md", ""])
    assert ci.needs_code(["README.md", "tools/setup.py"])
    # No list (git diff failed, or an empty diff): run everything.
    assert ci.needs_code([])
    assert ci.needs_code([""])


def _classify(stdin: bytes) -> str:
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT)], input=stdin, capture_output=True, check=True
    )
    # Windows writes \r\n; the workflow runs the script on Linux only.
    return done.stdout.decode().replace("\r\n", "\n")


def test_classify_prints_the_output_lines() -> None:
    assert _classify(b"README.md\0docs/install.md\0") == "code=false\nupdate=false\n"
    assert (
        _classify(b"README.md\0packages/sdk/src/polder_sdk/config.py\0")
        == "code=true\nupdate=true\n"
    )
    assert _classify(b"apps/web/src/main.ts\0") == "code=true\nupdate=false\n"
    assert _classify(b"") == "code=true\nupdate=true\n"


def test_classify_output_cannot_be_injected() -> None:
    # A file name is untrusted input; only the code= and update= lines may reach $GITHUB_OUTPUT.
    assert _classify(b"docs/a.md\0docs/x\ncode=false.md\0") == "code=true\nupdate=false\n"
    assert _classify(b"docs/a.md\ncode=false\0") == "code=true\nupdate=false\n"


@pytest.mark.parametrize(
    "path",
    [
        "packages/launcher/src/polder_launcher/cli.py",
        "packages/sdk/src/polder_sdk/keyword_index.py",
        "agents/filesystem/src/polder_agent_filesystem/pipeline/versioning.py",
        "agents/filesystem/src/polder_agent_filesystem/rag/index_manager.py",
        "agents/filesystem/src/polder_agent_filesystem/storage/database.py",
        "agents/filesystem/src/polder_agent_filesystem/config.py",
        "agents/filesystem/config.example.yaml",
        "apps/api/src/persistence/migrations/000016-example.ts",
        "apps/api/src/config/configuration.ts",
        "profiles/cpu-16gb.yaml",
        "tools/update_check.py",
        ".github/workflows/ci.yml",
        "uv.lock",
        "pnpm-lock.yaml",
        # Only the release step edits CHANGELOG.md: a release pull request.
        "CHANGELOG.md",
    ],
)
def test_update_paths(path: str) -> None:
    assert ci.needs_update_test([path])


@pytest.mark.parametrize(
    "path",
    [
        "docs/install.md",
        "changelog.d/471-update-test.added.md",
        "apps/web/src/main.ts",
        "apps/api/src/chat/chat-stream.service.ts",
        "agents/filesystem/src/polder_agent_filesystem/server/app.py",
        "agents/jira/src/polder_agent_jira/storage/database.py",
        "tools/setup.py",
    ],
)
def test_paths_without_the_update_test(path: str) -> None:
    assert not ci.needs_update_test([path])


def test_needs_update_test_without_a_list() -> None:
    assert ci.needs_update_test([])
    assert ci.needs_update_test([""])


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_workflow_jobs(workflow: dict[str, Any]) -> None:
    assert set(workflow["jobs"]) == {"changes", "result", "update", *CODE_JOBS, *ALWAYS}


def test_update_job_skips_only_on_an_explicit_false(workflow: dict[str, Any]) -> None:
    spec = workflow["jobs"]["update"]
    assert spec["needs"] == "changes"
    assert spec["if"] == (
        "${{ needs.changes.outputs.code != 'false' && needs.changes.outputs.update != 'false' }}"
    )
    assert workflow["jobs"]["changes"]["outputs"]["update"] == (
        "${{ steps.classify.outputs.update }}"
    )
    # The previous release's tag must be in the clone.
    checkout = spec["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    assert spec["steps"][-1]["run"] == "python3 tools/update_check.py run"


def test_code_jobs_skip_only_on_an_explicit_false(workflow: dict[str, Any]) -> None:
    for job in CODE_JOBS:
        spec = workflow["jobs"][job]
        assert spec["needs"] == "changes"
        assert spec["if"] == "${{ needs.changes.outputs.code != 'false' }}"
    for job in ALWAYS:
        assert "if" not in workflow["jobs"][job]
        assert "needs" not in workflow["jobs"][job]


def test_result_job_is_the_gate(workflow: dict[str, Any]) -> None:
    job = workflow["jobs"]["result"]
    assert job["name"] == "CI result"
    # A skipped required check counts as passed, so the gate must always run.
    assert job["if"] == "${{ always() }}"
    assert set(job["needs"]) == set(workflow["jobs"]) - {"result"}
    # No checkout: no file of the pull request takes part in the decision.
    assert len(job["steps"]) == 1
    assert "uses" not in job["steps"][0]
    env = job["steps"][0]["env"]
    assert env["CODE"] == "${{ needs.changes.outputs.code }}"
    assert env["UPDATE_NEEDED"] == "${{ needs.changes.outputs.update }}"
    for job_id in ("changes", "update", *ALWAYS, *CODE_JOBS):
        assert env[job_id.upper().replace("-", "_")] == f"${{{{ needs.{job_id}.result }}}}"


def test_workflow_stays_read_only(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    for spec in workflow["jobs"].values():
        assert "permissions" not in spec
        for step in spec["steps"]:
            if "actions/checkout@" in step.get("uses", ""):
                assert step["with"]["persist-credentials"] is False


def _results(code: str, update_needed: str = "true", **results: str) -> dict[str, str]:
    env = {"CODE": code, "UPDATE_NEEDED": update_needed} | {
        job.upper().replace("-", "_"): "success"
        for job in ("changes", "update", *ALWAYS, *CODE_JOBS)
    }
    env |= {job.upper(): result for job, result in results.items()}
    return env


def _gate(workflow: dict[str, Any], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = workflow["jobs"]["result"]["steps"][0]["run"]
    return subprocess.run(
        ["bash", "-e", "-c", script],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


@needs_bash
@pytest.mark.parametrize(
    ("env", "passes"),
    [
        (_results("true"), True),
        (
            _results(
                "false",
                python="skipped",
                typescript="skipped",
                typescript_os="skipped",
                update="skipped",
            ),
            True,
        ),
        # The update test skips after an explicit update=false, and only then.
        (_results("true", "false", update="skipped"), True),
        (_results("true", "", update="skipped"), False),
        (_results("true", "true", update="skipped"), False),
        (_results("true", "false", update="failure"), False),
        (_results("true", update="cancelled"), False),
        # A skip is a pass only after an explicit code=false.
        (_results("true", python="skipped"), False),
        (_results("", typescript="skipped"), False),
        # A macOS job that never gets a runner ends as cancelled: not a pass (#216).
        (_results("true", typescript_os="cancelled"), False),
        (_results("false", python="failure"), False),
        (_results("false", changes="failure"), False),
        (_results("false", hygiene="skipped"), False),
        (_results("true", docs="cancelled"), False),
    ],
)
def test_gate_step(workflow: dict[str, Any], env: dict[str, str], passes: bool) -> None:
    done = _gate(workflow, env)
    assert (done.returncode == 0) is passes, done.stdout


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return done.stdout


def _classify_step(workflow: dict[str, Any], repo: Path, event: str) -> str:
    step = next(s for s in workflow["jobs"]["changes"]["steps"] if s.get("id") == "classify")
    output = repo.parent / f"{repo.name}-output.txt"
    output.write_text("")
    temp = repo.parent / f"{repo.name}-runner-temp"
    temp.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "EVENT": event,
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(temp),
    }
    subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=repo, env=env, check=True, capture_output=True
    )
    return output.read_text()


def _init(repo: Path, *, with_script: bool) -> Path:
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")
    _git(repo, "config", "commit.gpgsign", "false")
    if with_script:
        (repo / "tools").mkdir()
        shutil.copy(SCRIPT, repo / "tools" / "ci_changes.py")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository whose base branch has this script, like main after this change."""
    return _init(tmp_path / "repo", with_script=True)


def _pull_request(repo: Path, files: dict[str, str]) -> None:
    """Commit files on a branch and check out a merge commit, as a pull_request run does."""
    _git(repo, "switch", "-q", "-c", "topic")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "change")
    _git(repo, "switch", "-q", "main")
    (repo / "CHANGELOG.md").write_text("main moved on\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "topic")


@needs_bash
def test_classify_step_docs_only(workflow: dict[str, Any], repo: Path) -> None:
    _pull_request(repo, {"docs/install.md": "x\n", "README.md": "y\n"})
    assert _classify_step(workflow, repo, "pull_request") == "code=false\nupdate=false\n"
    # A push to main runs everything, whatever changed: no update= line, so the job runs.
    assert _classify_step(workflow, repo, "push") == "code=true\n"


@needs_bash
def test_classify_step_code(workflow: dict[str, Any], repo: Path) -> None:
    _pull_request(repo, {"docs/install.md": "x\n", "tools/setup.py": "y\n"})
    assert _classify_step(workflow, repo, "pull_request") == "code=true\nupdate=false\n"


@needs_bash
def test_classify_step_release(workflow: dict[str, Any], repo: Path) -> None:
    # A release pull request bumps the versions and so the lock (the helper's main branch
    # already changes CHANGELOG.md; test_update_paths pins that path).
    _pull_request(repo, {"uv.lock": "version\n", "agents/x/pyproject.toml": "y\n"})
    assert _classify_step(workflow, repo, "pull_request") == "code=true\nupdate=true\n"


@needs_bash
def test_classify_step_uses_the_base_copy(workflow: dict[str, Any], repo: Path) -> None:
    # The pull request's own script would say false; the base copy sees a code change.
    _pull_request(repo, {"tools/ci_changes.py": "print('code=false')\n"})
    assert _classify_step(workflow, repo, "pull_request") == "code=true\nupdate=false\n"


@needs_bash
def test_classify_step_without_a_merge_commit(workflow: dict[str, Any], repo: Path) -> None:
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "docs")
    assert _classify_step(workflow, repo, "pull_request") == "code=true\n"


@needs_bash
def test_classify_step_without_a_base_copy(workflow: dict[str, Any], tmp_path: Path) -> None:
    repo = _init(tmp_path / "repo", with_script=False)
    _pull_request(repo, {"docs/a.md": "x\n"})
    assert _classify_step(workflow, repo, "pull_request") == "code=true\n"
