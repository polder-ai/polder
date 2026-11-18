#!/usr/bin/env python3
"""Operator tool: run the ingest pipelines of the agents one after another.

Runs each agent's console script (`uv run polder-<id>-pipeline`: ingest plus the FAISS rebuild
subprocess), sequentially. Embedding is memory-intensive, so running agents in parallel on one
machine is deliberately not supported. Meant for re-ingests after a version bump: the
EXTRACTION/PARSER/EMBEDDING version bumps mark everything dirty by themselves, so extra flags
are not needed.

Agents are discovered under `agents/` (every directory with an `agent.yaml`).

Examples:

    # Re-ingest everything:
    uv run python tools/run-pipelines.py

    # One agent:
    uv run python tools/run-pipelines.py --agents confluence

    # On an ingest machine, pick the profile. It sets POLDER_PROFILE for the agent subprocesses
    # (embedding device, batch size, shared embedding server, VLM model) and first prints which
    # endpoints answer:
    uv run python tools/run-pipelines.py --profile ingest-workstation

    # Only rebuild the FAISS shards (no ingest):
    uv run python tools/run-pipelines.py --rebuild-only

    # Look first at what would happen:
    uv run python tools/run-pipelines.py --dry-run

`--force-full` is only passed to agents whose pipeline supports it (checked with `--help`);
the other agents reprocess automatically after a version bump.

Exit codes of an agent:

    0   finished without problems
    2   warning: the agent found no source material while the database already holds content
        (exports not copied onto this machine?). The other agents keep running and the agent
        gets its own line in the final summary.
    *   anything else is a real failure

This script itself exits 1 as soon as at least one agent really failed, and 0 when there were at
most warnings, so a missing export does not block a scheduled run but still shows up.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from agent_discovery import default_root, select_agents
from polder_sdk.profile import (
    ENV_PROFILE,
    Profile,
    ProfileError,
    available_profiles,
    load_profile,
    summary_lines,
)

PASSTHROUGH_FLAGS = ("dry_run", "no_rebuild", "rebuild_only")

# Exit code with which an agent reports "no source material found". Counts as a warning here,
# not as a failure.
WARNING_EXIT_CODE = 2


def pipeline_command(agent: str) -> list[str]:
    """The command that runs one agent's pipeline: its console script, through uv."""
    return ["uv", "run", f"polder-{agent}-pipeline"]


def _endpoint_ok(url: str, timeout: float = 3.0) -> bool:
    """Cheap GET; True when the endpoint answers at all."""
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError as exc:
        # An error status is an answer too: a llama-server that run-all started with an API key
        # answers /v1/models with 401 to a request without it.
        exc.close()
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def preflight(profile: Profile | None) -> None:
    """Report the profile and whether its declared endpoints answer.

    Warns, never blocks: running a profile on another machine is a legitimate (if unusual)
    thing to do, and the ingest run itself fails loudly enough if an endpoint really is missing.
    """
    for line in summary_lines(profile):
        print(f"[profile] {line}", flush=True)
    if profile is None:
        return

    checks: list[tuple[str, str]] = []
    ollama_host = str((profile.runtime.get("ollama") or {}).get("host", "")).strip()
    if ollama_host:
        checks.append(("ollama", f"{ollama_host.rstrip('/')}/api/version"))
    for block in ("llama", "mlx"):
        port = (profile.runtime.get(block) or {}).get("classifier_port")
        if port:
            checks.append((f"{block} classifier tier", f"http://127.0.0.1:{port}/v1/models"))

    for label, url in checks:
        state = "reachable" if _endpoint_ok(url) else "NOT reachable"
        print(f"[profile] {label}: {state} ({url})", flush=True)


def supports_flag(agent: str, root: Path, flag: str) -> bool:
    """Whether the agent's pipeline script lists `flag` in its --help output."""
    result = subprocess.run(
        [*pipeline_command(agent), "--help"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and flag in result.stdout


def run_agent(name: str, root: Path, args: argparse.Namespace) -> int:
    """Run the pipeline of one agent; returns the exit code."""
    cmd = pipeline_command(name)
    for flag in PASSTHROUGH_FLAGS:
        if getattr(args, flag):
            cmd.append("--" + flag.replace("_", "-"))
    if args.force_full:
        if supports_flag(name, root, "--force-full"):
            cmd.append("--force-full")
        else:
            print(
                f"[{name}] note: no --force-full; reprocessing follows from the version bump "
                f"by itself",
                flush=True,
            )

    print(f"\n=== [{name}] {' '.join(cmd)} (cwd={root}) ===", flush=True)
    started = time.time()
    result = subprocess.run(cmd, cwd=root, check=False)
    minutes = (time.time() - started) / 60
    if result.returncode == 0:
        status = "OK"
    elif result.returncode == WARNING_EXIT_CODE:
        status = "WARNING (exit 2, no source material; see the log above)"
    else:
        status = f"FAILED (exit {result.returncode})"
    print(f"=== [{name}] {status} after {minutes:.1f} min ===", flush=True)
    return result.returncode


def main() -> int:
    root = default_root()
    parser = argparse.ArgumentParser(
        description="Run the ingest pipelines of the agents sequentially."
    )
    parser.add_argument(
        "--profile",
        default="",
        help=(
            f"Machine profile ({', '.join(available_profiles()) or 'none found'}). Sets "
            f"{ENV_PROFILE} for the agent subprocesses, so each agent applies its overlay from "
            f"profiles/<profile>.yaml."
        ),
    )
    parser.add_argument(
        "--agents",
        default="",
        help="Comma-separated subset of the discovered agents (default: all).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only the partition report per agent; process nothing.",
    )
    parser.add_argument(
        "--no-rebuild", action="store_true", help="Ingest without the FAISS rebuild subprocess."
    )
    parser.add_argument(
        "--rebuild-only",
        action="store_true",
        help="Only rebuild the FAISS shards (no ingest).",
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Force a full reprocess (for agents that support it).",
    )
    args = parser.parse_args()

    profile_id = (args.profile or os.environ.get(ENV_PROFILE, "")).strip()
    profile: Profile | None = None
    if profile_id:
        try:
            profile = load_profile(profile_id)
        except ProfileError as exc:
            print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        # Exported so the agent subprocesses inherit it; that is how one flag reaches every
        # agent's config loader.
        os.environ[ENV_PROFILE] = profile_id
    preflight(profile)

    if shutil.which("uv") is None:
        print("ERROR: uv was not found on PATH; see CONTRIBUTING.md for the setup.", flush=True)
        return 1

    selected = select_agents(parser, root, args.agents)

    failures: list[str] = []
    warnings: list[str] = []
    for name in selected:
        code = run_agent(name, root, args)
        if code == WARNING_EXIT_CODE:
            warnings.append(name)
        elif code != 0:
            failures.append(name)

    print()
    if warnings:
        print(
            f"With warnings: {', '.join(warnings)}. No source material was found while the "
            f"database already holds content. Check that the exports were copied onto this "
            f"machine and that the path in the agent configuration is right."
        )
    if failures:
        print(f"Finished with errors: {', '.join(failures)}. See the logs above.")
        return 1
    ok = [n for n in selected if n not in warnings]
    if ok:
        print(f"Done: {', '.join(ok)} without errors.")
    elif warnings:
        print("Done: no agent finished without a warning.")
    else:
        print("Done: no agents selected.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
