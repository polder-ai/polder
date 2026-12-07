#!/usr/bin/env python3
"""Decide whether a red CI run on ``main`` or ``release/**`` failed only for want of a runner.

Hosted macOS runners are scarce. Now and then a job of ``.github/workflows/ci.yml`` never gets
one: it waits, ends ``cancelled`` without a single step or a runner name, and its check run
carries the annotation "The job was not acquired by Runner of type hosted even after multiple
attempts". The gate job ``CI result`` then fails, and the branch is red without a real failure.
``.github/workflows/ci-retry.yml`` runs this script when a CI run completes and reruns the
failed jobs once when it prints ``rerun=true`` (#216)::

    RUN_ID=123456789 GH_REPO=owner/name python3 -I tools/ci_retry.py >> "$GITHUB_OUTPUT"

The run id comes from the first argument or ``RUN_ID``, the repository from ``GH_REPO`` or
``GITHUB_REPOSITORY``. The script reads the run, the jobs of its latest attempt, and the
annotations of the jobs that look runner-less through ``gh api`` (``GH_TOKEN`` authenticates;
``gh`` 2.48 or later, for ``--slurp``). It reruns nothing itself. A rerun needs all of these:

- the run is a ``push`` run of the ``CI`` workflow (``.github/workflows/ci.yml``) in this
  repository (not from a fork), its first attempt, completed with ``failure`` or ``cancelled``.
  The workflow checks the same in its ``if:``; the script checks again from the API, which also
  serves a manual dry run;
- at least one job ended ``cancelled`` without steps, without a runner name, and with the
  "not acquired by Runner" annotation;
- every other job passed, or is the gate ``CI result``. Anything else blocks: a failure, a
  timeout, a canceled job that ran steps or had a runner, and also ``skipped``, ``neutral``, or
  an unknown conclusion. On a push run CI skips nothing, so a skipped job means something
  unexpected happened, for example that ``Changes`` itself had no runner; such a run stays red
  for a person to look at rather than being retried on a guess.

Output: exactly one line on stdout, ``rerun=true`` or ``rerun=false``; the reasons go to stderr.
Exit status 0 means the data was read and decided on. Exit status 1 means the script could not
decide (a bad run id or repository, a ``gh`` failure, a response of an unexpected shape, or
any other error): it still prints ``rerun=false``, so it never reruns on data it could not read,
and the retry workflow shows red so the failure gets noticed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

#: The ``name:`` of ci.yml, its path, and the name of its gate job ``result``;
#: tools/tests/test_ci_retry.py ties them to ci.yml.
WORKFLOW = "CI"
WORKFLOW_PATH = ".github/workflows/ci.yml"
GATE = "CI result"

#: Part of the annotation GitHub adds to a job that never got a runner.
NOT_ACQUIRED = "not acquired by Runner"

#: Seconds one ``gh api`` call (all of its pages) may take.
GH_TIMEOUT = 60

RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

#: Reads one API path; ``paginate`` returns a list of all pages.
Fetch = Callable[..., Any]


class Decision(NamedTuple):
    """Whether to rerun the failed jobs of a run, and why."""

    rerun: bool
    reason: str


class FetchError(Exception):
    """The run could not be read, or the API answered in an unexpected shape."""


def _no(reason: str) -> Decision:
    return Decision(False, reason)


def _is_int(value: object) -> bool:
    # bool is an int in Python: True must not pass for run_attempt 1.
    return isinstance(value, int) and not isinstance(value, bool)


def _full_name(value: object) -> object:
    return value.get("full_name") if isinstance(value, Mapping) else None


def _is_workflow_path(value: object, workflow_path: str) -> bool:
    """Return whether a run's ``path`` names ``workflow_path``, alone or with an ``@ref``."""
    if not isinstance(value, str):
        return False
    if value == workflow_path:
        return True
    # GitHub may report the file with the ref it ran from: the file is the same either way.
    ref = value.removeprefix(f"{workflow_path}@")
    return ref != value and bool(ref) and not any(char.isspace() or char == "@" for char in ref)


def _run_problem(
    run: Mapping[str, Any], repository: str, workflow: str, workflow_path: str
) -> str | None:
    """Return why the run as a whole does not qualify, or None when it does."""
    if run.get("name") != workflow:
        return f"the run belongs to workflow {run.get('name')!r}, not {workflow!r}"
    if not _is_workflow_path(run.get("path"), workflow_path):
        return f"the run comes from {run.get('path')!r}, not {workflow_path!r}"
    if run.get("event") != "push":
        return f"the run was triggered by {run.get('event')!r}, not by a push"
    attempt = run.get("run_attempt")
    if not _is_int(attempt) or attempt != 1:
        return f"the run is at attempt {attempt!r}; only a first attempt is retried"
    if _full_name(run.get("repository")) != repository:
        return "the run belongs to another repository"
    if _full_name(run.get("head_repository")) != repository:
        return "the run's head commit comes from another repository"
    if run.get("status") != "completed":
        return f"the run is {run.get('status')!r}, not completed"
    if run.get("conclusion") not in ("failure", "cancelled"):
        return f"the run concluded {run.get('conclusion')!r}"
    return None


def _runner_less(job: Mapping[str, Any]) -> bool:
    """Return whether a job ended ``cancelled`` before any runner picked it up."""
    steps = job.get("steps")
    runner = job.get("runner_name")
    return (
        job.get("conclusion") == "cancelled"
        and (steps is None or (isinstance(steps, list) and not steps))
        and (runner is None or runner == "")
        and _is_int(job.get("id"))
        and job["id"] > 0
    )


def _not_acquired(annotations: Sequence[Any]) -> bool:
    return any(
        isinstance(annotation, Mapping)
        and isinstance(annotation.get("message"), str)
        and NOT_ACQUIRED in annotation["message"]
        for annotation in annotations
    )


def decide(
    run: Mapping[str, Any],
    jobs: Sequence[Any],
    annotations_for: Callable[[int], Sequence[Any]],
    *,
    repository: str,
    workflow: str = WORKFLOW,
    workflow_path: str = WORKFLOW_PATH,
    gate: str = GATE,
) -> Decision:
    """Decide from API data whether the failed jobs of ``run`` should run once more.

    ``run`` is the workflow run object, ``jobs`` the job objects of its latest attempt, and
    ``annotations_for(job_id)`` returns the check-run annotations of one job; it is called only
    for jobs that look runner-less, after every other job has been found acceptable. Anything
    missing or of an unexpected type counts against a rerun.
    """
    problem = _run_problem(run, repository, workflow, workflow_path)
    if problem:
        return _no(problem)
    candidates: list[Mapping[str, Any]] = []
    gate_seen = False
    for job in jobs:
        if not isinstance(job, Mapping) or not isinstance(job.get("name"), str):
            return _no("a job of an unexpected shape")
        name = job["name"]
        if job.get("status") != "completed":
            return _no(f"job {name!r} is {job.get('status')!r}, not completed")
        if name == gate:
            gate_seen = True
        elif job.get("conclusion") == "success":
            continue
        elif _runner_less(job):
            candidates.append(job)
        else:
            return _no(f"job {name!r} concluded {job.get('conclusion')!r}")
    if not gate_seen:
        return _no(f"the run has no job {gate!r}")
    if not candidates:
        return _no("no job was canceled for want of a runner")
    for job in candidates:
        if not _not_acquired(annotations_for(job["id"])):
            return _no(f"job {job['name']!r} was canceled before it started, for another reason")
    names = ", ".join(repr(job["name"]) for job in candidates)
    return Decision(True, f"no runner for {names}; every other job passed")


def gh_api(path: str, *, paginate: bool = False) -> Any:
    """Return the parsed JSON of ``gh api <path>``; with ``paginate``, a list of all pages."""
    command = [
        "gh",
        "api",
        "--method",
        "GET",
        "-H",
        "Accept: application/vnd.github+json",
        "-H",
        "X-GitHub-Api-Version: 2022-11-28",
    ]
    if paginate:
        command += ["--paginate", "--slurp"]
    command.append(path)
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=GH_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise FetchError(f"gh api {path}: {error}") from error
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        raise FetchError(
            f"gh api {path} exited with {result.returncode}: {detail[0][:200] if detail else ''}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise FetchError(f"gh api {path} returned no JSON: {error}") from error


def parse_run_id(value: str) -> int:
    """Return the run id in ``value``, or raise ValueError when it is not a plain positive id."""
    if not RUN_ID.fullmatch(value):
        raise ValueError(f"not a workflow run id: {value!r}")
    return int(value)


def parse_repository(value: str) -> str:
    """Return ``owner/name``, or raise ValueError when ``value`` is not of that form."""
    if not REPOSITORY.fullmatch(value) or ".." in value:
        raise ValueError(f"not an owner/name repository: {value!r}")
    return value


def _pages(response: Any, key: str | None) -> list[Any]:
    """Join the pages of a ``--slurp`` response: lists, or objects holding a list at ``key``."""
    if not isinstance(response, list):
        raise FetchError("the paginated response is not a list of pages")
    items: list[Any] = []
    for page in response:
        if key is not None:
            page = page.get(key) if isinstance(page, dict) else None
        if not isinstance(page, list):
            raise FetchError("a page of an unexpected shape")
        items.extend(page)
    return items


def collect(run_id: int, repository: str, fetch: Fetch) -> Decision:
    """Read run ``run_id`` of ``repository`` through ``fetch`` and decide on it."""
    base = f"repos/{repository}"
    run = fetch(f"{base}/actions/runs/{run_id}")
    if not isinstance(run, dict) or run.get("id") != run_id:
        raise FetchError(f"the API did not return run {run_id}")
    jobs = _pages(
        fetch(f"{base}/actions/runs/{run_id}/jobs?filter=latest&per_page=100", paginate=True),
        "jobs",
    )

    def annotations_for(job_id: int) -> list[Any]:
        return _pages(
            fetch(f"{base}/check-runs/{job_id}/annotations?per_page=100", paginate=True), None
        )

    return decide(run, jobs, annotations_for, repository=repository)


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    fetch: Fetch = gh_api,
) -> int:
    """Print ``rerun=true`` or ``rerun=false`` for the run named by the argument or ``RUN_ID``."""
    args = sys.argv[1:] if argv is None else argv
    environ = os.environ if env is None else env
    try:
        run_id = parse_run_id(args[0] if args else environ.get("RUN_ID", ""))
        repository = parse_repository(
            environ.get("GH_REPO") or environ.get("GITHUB_REPOSITORY", "")
        )
        decision = collect(run_id, repository, fetch)
    except (ValueError, FetchError) as error:
        print(f"ci_retry: cannot decide, no rerun: {error}", file=sys.stderr)
        print("rerun=false")
        return 1
    except Exception as error:
        # A bug or a shape no check foresaw: still one line, and still no rerun.
        print(f"ci_retry: cannot decide, no rerun: {type(error).__name__}", file=sys.stderr)
        print("rerun=false")
        return 1
    print(
        f"ci_retry: {'rerun' if decision.rerun else 'no rerun'}: {decision.reason}", file=sys.stderr
    )
    print(f"rerun={'true' if decision.rerun else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
