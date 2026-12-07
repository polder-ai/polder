"""Tests for tools/ci_retry.py and static checks of .github/workflows/ci-retry.yml (#216).

Offline: the script decides on inline API data through a stand-in for ``gh api``, and the
workflow file is parsed, never run. The tests pin that only a push run whose sole problem is a
job that never got a runner is rerun, once, that anything unreadable means no rerun, and that the
workflow holds no more than it needs: no pull request trigger, no secret, no code from the run,
and write access only in a job that runs no repository code.

    uv run pytest tools/tests/test_ci_retry.py -q
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "tools" / "ci_retry.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-retry.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

REPO = "example-org/polder"
RUN_ID = 4242
NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"

#: ``owner/name[/path]@<40 hex>``, as the other workflows pin their actions.
PINNED_USES = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"#\s*v\d+(\.\d+)*\s*$")


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("ci_retry", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci = _module()


# ---------------------------------------------------------------------------
# Fixtures: a push run on main whose macOS TypeScript job never got a runner
# ---------------------------------------------------------------------------


def _run(**changes: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": RUN_ID,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure",
        "head_branch": "main",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }
    run.update(changes)
    return run


def _job(
    job_id: int, name: str, conclusion: str | None = "success", **changes: Any
) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "runner_name": f"GitHub Actions {job_id}",
        "steps": [{"name": "Set up job", "conclusion": conclusion, "number": 1}],
    }
    job.update(changes)
    return job


def _runner_less(job_id: int, name: str) -> dict[str, Any]:
    return _job(job_id, name, "cancelled", runner_name=None, steps=[])


MAC_ID = 13


def _jobs() -> list[dict[str, Any]]:
    return [
        _job(10, "Changes"),
        _job(11, "Python 3.12 (ubuntu-latest)"),
        _job(12, "Python 3.13 (macos-latest)"),
        _runner_less(MAC_ID, "TypeScript (macos-latest)"),
        _job(14, "TypeScript (windows-latest)"),
        _job(15, "Public hygiene"),
        _job(16, "Docs"),
        _job(17, "CI result", "failure"),
    ]


def _annotations(job_id: int) -> list[dict[str, Any]]:
    if job_id == MAC_ID:
        return [{"annotation_level": "failure", "message": NOT_ACQUIRED}]
    return []


def _decide(
    run: dict[str, Any] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    annotations: Any = _annotations,
) -> Any:
    return ci.decide(
        _run() if run is None else run,
        _jobs() if jobs is None else jobs,
        annotations,
        repository=REPO,
    )


def _replace(jobs: list[dict[str, Any]], name: str, job: dict[str, Any]) -> list[dict[str, Any]]:
    return [job if j["name"] == name else j for j in jobs]


# ---------------------------------------------------------------------------
# decide()
# ---------------------------------------------------------------------------


def test_reruns_a_run_whose_only_problem_is_a_job_without_runner() -> None:
    decision = _decide()
    assert decision.rerun is True
    assert "TypeScript (macos-latest)" in decision.reason


def test_reruns_a_cancelled_run_and_a_job_without_steps_key() -> None:
    jobs = _jobs()
    del jobs[3]["steps"]
    jobs[3]["runner_name"] = ""
    assert _decide(run=_run(conclusion="cancelled"), jobs=jobs).rerun is True


def test_reruns_when_several_jobs_had_no_runner() -> None:
    jobs = _replace(_jobs(), "Python 3.13 (macos-latest)", _runner_less(12, "Python 3.13 (mac)"))

    def annotations(job_id: int) -> list[dict[str, Any]]:
        return [{"message": NOT_ACQUIRED}] if job_id in (12, MAC_ID) else []

    assert _decide(jobs=jobs, annotations=annotations).rerun is True


def test_a_real_test_failure_is_not_rerun() -> None:
    jobs = _jobs()
    jobs[3] = _job(MAC_ID, "TypeScript (macos-latest)", "failure")
    assert _decide(jobs=jobs).rerun is False


def test_a_runner_less_job_next_to_a_real_failure_is_not_rerun() -> None:
    jobs = _replace(_jobs(), "Docs", _job(16, "Docs", "failure"))
    decision = _decide(jobs=jobs)
    assert decision.rerun is False
    assert "Docs" in decision.reason


@pytest.mark.parametrize(
    "changes",
    [
        # Timed out, or canceled after it ran: the runner was there.
        {"conclusion": "timed_out"},
        {"steps": [{"name": "Set up job", "conclusion": "success", "number": 1}]},
        {"runner_name": "GitHub Actions 13"},
    ],
    ids=["timed-out", "cancelled-with-steps", "runner-name-set"],
)
def test_a_job_that_had_a_runner_is_not_rerun(changes: dict[str, Any]) -> None:
    jobs = _jobs()
    jobs[3].update(changes)
    assert _decide(jobs=jobs).rerun is False


def test_a_cancelled_job_without_the_annotation_is_not_rerun() -> None:
    assert _decide(annotations=lambda job_id: []).rerun is False


def test_another_annotation_does_not_count() -> None:
    def annotations(job_id: int) -> list[Any]:
        return [{"message": "The operation was canceled."}, "junk", {"message": None}]

    assert _decide(annotations=annotations).rerun is False


@pytest.mark.parametrize(
    "conclusion", ["skipped", "neutral", "action_required", "stale", "startup_failure", None]
)
def test_any_other_conclusion_of_a_job_blocks(conclusion: str | None) -> None:
    # On a push run CI skips nothing: a skipped job means something unexpected happened.
    jobs = _replace(_jobs(), "Docs", _job(16, "Docs", conclusion))
    assert _decide(jobs=jobs).rerun is False


def test_a_job_that_is_not_completed_blocks() -> None:
    jobs = _jobs()
    jobs[1]["status"] = "in_progress"
    assert _decide(jobs=jobs).rerun is False


def test_the_gate_may_have_any_conclusion() -> None:
    jobs = _replace(_jobs(), "CI result", _runner_less(17, "CI result"))
    assert _decide(jobs=jobs).rerun is True


def test_a_run_without_the_gate_is_not_rerun() -> None:
    jobs = [job for job in _jobs() if job["name"] != "CI result"]
    assert _decide(jobs=jobs).rerun is False


def test_a_run_without_a_runner_less_job_is_not_rerun() -> None:
    jobs = _replace(_jobs(), "TypeScript (macos-latest)", _job(MAC_ID, "TypeScript (macos)"))
    assert _decide(jobs=jobs).rerun is False


@pytest.mark.parametrize(
    "changes",
    [
        {"run_attempt": 2},
        {"run_attempt": True},
        {"run_attempt": "1"},
        {"run_attempt": None},
        {"event": "pull_request"},
        {"event": "workflow_dispatch"},
        {"head_repository": {"full_name": "someone-else/polder"}},
        {"head_repository": None},
        {"repository": {"full_name": "someone-else/polder"}},
        {"conclusion": "success"},
        {"conclusion": "timed_out"},
        {"status": "in_progress"},
        {"name": "Security"},
        {"path": ".github/workflows/security.yml"},
        {"path": None},
        {"path": "dynamic/github-code-scanning/codeql"},
        {"path": ".github/workflows/ci.yml.bak"},
        {"path": ".github/workflows/ci.yml@"},
        {"path": ".github/workflows/ci.yml@main@other"},
        {"path": ".github/workflows/ci.yml@main x"},
        {"path": "x/.github/workflows/ci.yml"},
    ],
    ids=[
        "attempt-2",
        "attempt-bool",
        "attempt-string",
        "attempt-missing",
        "pull-request",
        "dispatch",
        "fork",
        "no-head-repository",
        "other-repository",
        "green",
        "run-timed-out",
        "in-progress",
        "other-workflow",
        "other-path",
        "no-path",
        "dynamic-path",
        "path-with-suffix",
        "path-with-empty-ref",
        "path-with-two-refs",
        "path-with-space",
        "path-in-subfolder",
    ],
)
def test_a_run_that_does_not_qualify_is_not_rerun(changes: dict[str, Any]) -> None:
    calls: list[int] = []

    def annotations(job_id: int) -> list[dict[str, Any]]:
        calls.append(job_id)
        return _annotations(job_id)

    assert _decide(run=_run(**changes), annotations=annotations).rerun is False
    assert calls == []


@pytest.mark.parametrize("path", ["main", "refs/heads/main", "refs/heads/release/0.1"])
def test_the_workflow_path_may_carry_its_ref(path: str) -> None:
    assert _decide(run=_run(path=f".github/workflows/ci.yml@{path}")).rerun is True


def test_annotations_are_read_only_for_runner_less_jobs_and_only_when_needed() -> None:
    calls: list[int] = []

    def annotations(job_id: int) -> list[dict[str, Any]]:
        calls.append(job_id)
        return _annotations(job_id)

    assert _decide(annotations=annotations).rerun is True
    assert calls == [MAC_ID]
    calls.clear()
    jobs = _replace(_jobs(), "Docs", _job(16, "Docs", "failure"))
    assert _decide(jobs=jobs, annotations=annotations).rerun is False
    assert calls == []


@pytest.mark.parametrize(
    "job",
    ["not a job", {"name": 7, "status": "completed", "conclusion": "success"}, None],
)
def test_a_job_of_an_unexpected_shape_blocks(job: Any) -> None:
    assert _decide(jobs=[*_jobs(), job]).rerun is False


def test_a_runner_less_job_without_a_usable_id_blocks() -> None:
    jobs = _jobs()
    jobs[3]["id"] = "13"
    assert _decide(jobs=jobs).rerun is False


def test_the_names_match_ci_yml() -> None:
    ci_workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert ci_workflow["name"] == ci.WORKFLOW
    assert CI_WORKFLOW.relative_to(REPO_ROOT).as_posix() == ci.WORKFLOW_PATH
    assert ci_workflow["jobs"]["result"]["name"] == ci.GATE


# ---------------------------------------------------------------------------
# main(): input, I/O, output
# ---------------------------------------------------------------------------


def _pages_of_jobs(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Two pages, as `gh api --paginate --slurp` returns them.
    return [
        {"total_count": len(jobs), "jobs": jobs[:3]},
        {"total_count": len(jobs), "jobs": jobs[3:]},
    ]


class FakeGh:
    """Answers the API paths the script reads from inline data, and records each call."""

    def __init__(
        self,
        run: Any = None,
        jobs: Any = None,
        annotations: dict[int, Any] | None = None,
        fail: str | None = None,
    ) -> None:
        self.responses: dict[str, Any] = {
            f"repos/{REPO}/actions/runs/{RUN_ID}": _run() if run is None else run,
            f"repos/{REPO}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100": (
                _pages_of_jobs(_jobs()) if jobs is None else jobs
            ),
        }
        for job_id, pages in (
            {MAC_ID: [_annotations(MAC_ID)]} if annotations is None else annotations
        ).items():
            self.responses[f"repos/{REPO}/check-runs/{job_id}/annotations?per_page=100"] = pages
        self.fail = fail
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, path: str, *, paginate: bool = False) -> Any:
        self.calls.append((path, paginate))
        if self.fail is not None and self.fail in path:
            raise ci.FetchError(f"gh api {path} exited with 1: HTTP 502")
        return copy.deepcopy(self.responses[path])


ENV = {"RUN_ID": str(RUN_ID), "GH_REPO": REPO, "GH_TOKEN": "not-a-real-token"}


def _main(capsys: pytest.CaptureFixture[str], fetch: Any, **kwargs: Any) -> tuple[int, str, str]:
    code = ci.main(kwargs.get("argv", []), kwargs.get("env", ENV), fetch)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_main_prints_exactly_one_line_rerun_true(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGh()
    code, out, err = _main(capsys, fake)
    assert (code, out) == (0, "rerun=true\n")
    assert "TypeScript (macos-latest)" in err
    assert "not-a-real-token" not in out + err
    assert fake.calls == [
        (f"repos/{REPO}/actions/runs/{RUN_ID}", False),
        (f"repos/{REPO}/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=100", True),
        (f"repos/{REPO}/check-runs/{MAC_ID}/annotations?per_page=100", True),
    ]


def test_main_prints_exactly_one_line_rerun_false(capsys: pytest.CaptureFixture[str]) -> None:
    jobs = _replace(_jobs(), "Docs", _job(16, "Docs", "failure"))
    code, out, err = _main(capsys, FakeGh(jobs=_pages_of_jobs(jobs)))
    assert (code, out) == (0, "rerun=false\n")
    assert "Docs" in err


def test_main_reads_the_run_id_from_the_argument(capsys: pytest.CaptureFixture[str]) -> None:
    env = {"GITHUB_REPOSITORY": REPO}
    code, out, _ = _main(capsys, FakeGh(), argv=[str(RUN_ID)], env=env)
    assert (code, out) == (0, "rerun=true\n")


@pytest.mark.parametrize(
    "run_id",
    ["", "abc", "12a", "-1", "0", "012", " 12", "12\n", "1e3", "١٢", "1" * 21, "12/../34"],
)
def test_main_rejects_a_run_id_that_is_not_a_plain_number(
    capsys: pytest.CaptureFixture[str], run_id: str
) -> None:
    fake = FakeGh()
    code, out, err = _main(capsys, fake, env={**ENV, "RUN_ID": run_id})
    assert (code, out) == (1, "rerun=false\n")
    assert "not a workflow run id" in err
    assert fake.calls == []


@pytest.mark.parametrize("repo", ["", "polder", "a/b/c", "../x", "a b/c", "owner/.."])
def test_main_rejects_a_bad_repository(capsys: pytest.CaptureFixture[str], repo: str) -> None:
    fake = FakeGh()
    code, out, _ = _main(capsys, fake, env={"RUN_ID": str(RUN_ID), "GH_REPO": repo})
    assert (code, out) == (1, "rerun=false\n")
    assert fake.calls == []


@pytest.mark.parametrize("fail", ["/runs/", "/jobs", "/annotations"])
def test_an_api_error_means_no_rerun(capsys: pytest.CaptureFixture[str], fail: str) -> None:
    code, out, err = _main(capsys, FakeGh(fail=fail))
    assert (code, out) == (1, "rerun=false\n")
    assert "HTTP 502" in err


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), KeyError("id"), TypeError("unhashable"), RecursionError()]
)
def test_any_other_error_still_prints_one_line_and_no_rerun(
    capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    def fetch(path: str, *, paginate: bool = False) -> Any:
        raise error

    code, out, err = _main(capsys, fetch)
    assert (code, out) == (1, "rerun=false\n")
    assert type(error).__name__ in err


@pytest.mark.parametrize(
    "kwargs",
    [
        {"run": []},
        {"run": _run(id=RUN_ID + 1)},
        {"jobs": {"jobs": []}},
        {"jobs": [{"total_count": 1}]},
        {"jobs": [[_job(1, "Changes")]]},
        {"annotations": {MAC_ID: {"message": NOT_ACQUIRED}}},
        {"annotations": {MAC_ID: [{"message": NOT_ACQUIRED}]}},
    ],
    ids=[
        "run-not-object",
        "other-run",
        "jobs-not-pages",
        "page-without-jobs",
        "page-not-object",
        "annotations-not-pages",
        "annotation-page-not-list",
    ],
)
def test_a_response_of_an_unexpected_shape_means_no_rerun(
    capsys: pytest.CaptureFixture[str], kwargs: dict[str, Any]
) -> None:
    code, out, _ = _main(capsys, FakeGh(**kwargs))
    assert (code, out) == (1, "rerun=false\n")


class _Completed:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_gh_api_runs_gh_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(command: list[str], **kwargs: Any) -> _Completed:
        seen.append((command, kwargs))
        return _Completed(0, json.dumps([{"jobs": []}]))

    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    assert ci.gh_api("repos/o/r/actions/runs/1/jobs", paginate=True) == [{"jobs": []}]
    command, kwargs = seen[0]
    assert command[:2] == ["gh", "api"]
    assert command[-3:] == ["--paginate", "--slurp", "repos/o/r/actions/runs/1/jobs"]
    assert command[2:4] == ["--method", "GET"]
    assert kwargs.get("shell", False) is False
    assert kwargs["timeout"] > 0
    ci.gh_api("repos/o/r/actions/runs/1")
    assert "--paginate" not in seen[1][0]


@pytest.mark.parametrize(
    "outcome",
    [
        _Completed(1, "", "HTTP 404: Not Found\nmore"),
        _Completed(0, "<html>"),
        subprocess.TimeoutExpired(["gh"], 60),
        FileNotFoundError("gh"),
    ],
    ids=["exit-1", "not-json", "timeout", "no-gh"],
)
def test_gh_api_turns_every_failure_into_a_fetch_error(
    monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    def fake_run(command: list[str], **kwargs: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(ci.subprocess, "run", fake_run)
    with pytest.raises(ci.FetchError):
        ci.gh_api("repos/o/r/actions/runs/1")


# ---------------------------------------------------------------------------
# The workflow
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture(scope="module")
def ci_workflow() -> dict[str, Any]:
    data = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    trigger = workflow.get("on", workflow.get(True))
    assert isinstance(trigger, dict)
    return trigger


def _jobs_of(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    jobs = workflow["jobs"]
    assert set(jobs) == {"decide", "rerun"}
    return jobs


def _job_of(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    job = _jobs_of(workflow)[name]
    assert isinstance(job, dict)
    return job


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def _all_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for job in _jobs_of(workflow).values() for step in _steps(job)]


def _decide_step(workflow: dict[str, Any]) -> dict[str, Any]:
    found = [s for s in _steps(_job_of(workflow, "decide")) if s.get("id") == "decide"]
    assert len(found) == 1
    return found[0]


def _rerun_step(workflow: dict[str, Any]) -> dict[str, Any]:
    found = [step for step in _all_steps(workflow) if "gh run rerun" in str(step.get("run", ""))]
    assert len(found) == 1, "exactly one step may rerun"
    return found[0]


def test_file_uses_lf_line_endings() -> None:
    assert b"\r" not in WORKFLOW.read_bytes()


def test_triggers_on_completed_ci_runs_of_main_and_release_lines(
    workflow: dict[str, Any], ci_workflow: dict[str, Any]
) -> None:
    trigger = _triggers(workflow)
    assert set(trigger) == {"workflow_run", "workflow_dispatch"}
    run = trigger["workflow_run"]
    assert run["workflows"] == [ci_workflow["name"]]
    assert run["types"] == ["completed"]
    assert run["branches"] == _triggers(ci_workflow)["push"]["branches"]


def test_manual_run_takes_a_required_run_id(workflow: dict[str, Any]) -> None:
    inputs = _triggers(workflow)["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"run_id"}
    assert inputs["run_id"]["required"] is True
    assert "dry run" in inputs["run_id"]["description"]


def test_never_runs_for_pull_requests(workflow: dict[str, Any], text: str) -> None:
    assert "pull_request" not in _triggers(workflow)
    assert "pull_request_target" not in text


def test_every_action_is_pinned_like_ci_yml(text: str) -> None:
    uses_lines = [line.strip() for line in text.splitlines() if "uses:" in line]
    assert uses_lines
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    for line in uses_lines:
        match = re.match(r"^(?:-\s+)?uses:\s+(\S+)\s*(#.*)?$", line)
        assert match, f"cannot read {line!r}"
        assert PINNED_USES.match(match.group(1)), f"{match.group(1)} is not pinned to a commit"
        assert VERSION_COMMENT.search(line), f"{line!r} has no version comment"
        assert line.removeprefix("- ") in ci_text, f"{line!r} differs from the pin in ci.yml"


def test_permissions_are_empty_except_what_each_job_needs(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {}
    assert _job_of(workflow, "decide")["permissions"] == {
        "contents": "read",
        "checks": "read",
        "actions": "read",
    }
    assert _job_of(workflow, "rerun")["permissions"] == {"actions": "write"}


def test_the_job_that_runs_repository_code_cannot_write(workflow: dict[str, Any]) -> None:
    for name, job in _jobs_of(workflow).items():
        writes = {scope for scope, level in job["permissions"].items() if level != "read"}
        if any("uses" in step for step in _steps(job)):
            assert writes == set(), f"{name} checks out code and must not write"


def test_the_rerun_job_checks_out_nothing(workflow: dict[str, Any]) -> None:
    steps = _steps(_job_of(workflow, "rerun"))
    assert steps == [_rerun_step(workflow)]
    assert not any("uses" in step for step in steps)


def test_no_secret_but_the_automatic_token(workflow: dict[str, Any], text: str) -> None:
    assert "secrets." not in text
    assert "secrets: inherit" not in text
    tokens = {
        value
        for step in _all_steps(workflow)
        for key, value in (step.get("env") or {}).items()
        if "TOKEN" in key
    }
    assert tokens == {"${{ github.token }}"}


def test_no_expression_inside_a_run_block(workflow: dict[str, Any]) -> None:
    for step in _all_steps(workflow):
        assert "${{" not in str(step.get("run", "")), step


def test_checks_out_only_the_script_from_the_workflow_ref(workflow: dict[str, Any]) -> None:
    checkouts = [s for s in _all_steps(workflow) if str(s.get("uses", "")).startswith("actions/")]
    assert len(checkouts) == 1
    assert checkouts[0] in _steps(_job_of(workflow, "decide"))
    options = checkouts[0]["with"]
    assert options["persist-credentials"] is False
    assert options["sparse-checkout"] == "tools/ci_retry.py"
    assert options["sparse-checkout-cone-mode"] is False
    # No ref: for workflow_run that is the default branch, never the CI run's head commit. A
    # manual dry run checks out the ref it was dispatched on, and never reaches the rerun job.
    assert set(options) == {"persist-credentials", "sparse-checkout", "sparse-checkout-cone-mode"}
    assert "head_sha" not in yaml.safe_dump(workflow)


def test_decides_with_an_isolated_python_into_the_job_output(workflow: dict[str, Any]) -> None:
    decide = _decide_step(workflow)
    assert decide["run"].strip() == 'python3 -I tools/ci_retry.py >> "$GITHUB_OUTPUT"'
    env = decide["env"]
    assert env["RUN_ID"] == "${{ github.event.workflow_run.id || inputs.run_id }}"
    assert env["GH_REPO"] == "${{ github.repository }}"
    assert "if" not in decide
    assert _job_of(workflow, "decide")["outputs"] == {"rerun": "${{ steps.decide.outputs.rerun }}"}


def test_reruns_only_on_workflow_run_after_a_yes(workflow: dict[str, Any]) -> None:
    job = _job_of(workflow, "rerun")
    assert job["needs"] == "decide"
    condition = job["if"]
    assert condition == (
        "${{ github.event_name == 'workflow_run' && needs.decide.outputs.rerun == 'true' }}"
    )
    step = _rerun_step(workflow)
    assert "if" not in step
    assert step["run"].strip() == 'gh run rerun "$RUN_ID" --failed'
    # A manual dry run has no workflow_run id, and its input never reaches this step.
    assert step["env"]["RUN_ID"] == "${{ github.event.workflow_run.id }}"
    assert step["env"]["GH_REPO"] == "${{ github.repository }}"


def test_job_condition_mirrors_the_script(workflow: dict[str, Any]) -> None:
    condition = " ".join(str(_job_of(workflow, "decide")["if"]).split())
    # One expression, so the condition is never a non-empty string that is always true.
    assert condition.startswith("${{")
    assert condition.endswith("}}")
    assert condition.count("${{") == 1
    for part in (
        "github.event_name == 'workflow_dispatch' ||",
        "github.event.workflow_run.event == 'push' &&",
        "github.event.workflow_run.run_attempt == 1 &&",
        "github.event.workflow_run.head_repository.full_name == github.repository &&",
        f"(github.event.workflow_run.path == '{ci.WORKFLOW_PATH}' ||",
        f"startsWith(github.event.workflow_run.path, '{ci.WORKFLOW_PATH}@')) &&",
        "github.event.workflow_run.conclusion == 'failure' ||",
        "github.event.workflow_run.conclusion == 'cancelled'",
    ):
        assert part in condition, part


def test_small_linux_jobs_serialized_per_run(workflow: dict[str, Any]) -> None:
    for job in _jobs_of(workflow).values():
        assert job["runs-on"] == "ubuntu-latest"
        assert isinstance(job["timeout-minutes"], int)
        assert 0 < job["timeout-minutes"] <= 10
    concurrency = workflow["concurrency"]
    assert concurrency["group"] == (
        "ci-retry-${{ github.event_name }}-${{ github.event.workflow_run.id || inputs.run_id }}"
    )
    assert concurrency["cancel-in-progress"] is False
