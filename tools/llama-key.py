#!/usr/bin/env python3
"""Create the API key of the installed inference tiers, and start a llama-server with it.

The systemd unit and the scheduled tasks in ``deploy/`` start llama-server through this tool, so
it answers only programs that may read the key file (ADR 0026; the file is described in
``polder_sdk.llama_key``)::

    sudo uv run --no-sync python tools/llama-key.py create --group polder    # Linux, macOS
    python tools/llama-key.py create --reader <SID> [--reader <SID>]         # Windows, elevated
    python tools/llama-key.py create --group polder --rotate                 # a new key
    python tools/llama-key.py run [--verify <model>] -- <llama-server> <arguments>

``create`` keeps a key that is already there and sets the file's permissions again; only
``--rotate`` makes a new one. On Windows ``deploy/windows/install-as-task.ps1`` calls it.

``run`` checks the file, drops the ``LLAMA_ARG_*`` variables (llama-server reads its options from
them too), and passes the key in the environment, never on the command line. Without a usable key
it starts nothing. On Linux and macOS llama-server takes this process's place, so systemd and
launchd supervise the server itself; on Windows it is a child that ends with this process.

With ``--verify``, ``run`` first has ``tools/download-models.py`` check that model, without the key
in its environment, and starts llama-server only if the check passes. The scheduled tasks use it
and run this tool directly, so that stopping a task ends llama-server.

``POLDER_LLAMA_API_KEY_FILE`` names another key file for both commands. The key is never printed.

Exit codes: 0 done (``run`` on Windows: the server's own), 1 refused or failed, 2 usage error.
"""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
from pathlib import Path

from polder_sdk.llama_key import KeyFileError, key_file, read_key, write_key
from polder_sdk.net import ENV_LLAMA_API_KEY, without_llama_arg_env
from win_supervision import enable_kill_on_close_job

REPO_ROOT = Path(__file__).resolve().parent.parent
#: What ``run --verify`` checks the model with.
DOWNLOAD_MODELS = REPO_ROOT / "tools" / "download-models.py"
#: Where llama-server reads its API key from.
LLAMA_SERVER_KEY_ENV = "LLAMA_API_KEY"
CREATE_HINT = (
    "To set it up, run deploy\\windows\\install-as-task.ps1 again in an elevated PowerShell"
    if sys.platform == "win32"
    else "To set it up, run `sudo uv run --no-sync python tools/llama-key.py create --group "
    f"<group>` in {REPO_ROOT}, with the group of the account that runs llama-server"
)


def _error(message: str) -> int:
    print(f"[llama-key] ERROR: {message}", file=sys.stderr)
    return 1


def create(group: str, readers: list[str], rotate: bool) -> int:
    """Write the key file; an existing key stays unless ``rotate``."""
    path = key_file(root=REPO_ROOT)
    try:
        key = "" if rotate else read_key(path)
    except KeyFileError as exc:
        return _error(f"{exc}. Add --rotate to replace it with a new key")
    kept = bool(key)
    write_key(path, key or secrets.token_urlsafe(32), group=group, readers=readers)
    print(f"[llama-key] {path}: {'kept the key, set the permissions' if kept else 'new key'}")
    if sys.platform != "win32" and not group:
        print("[llama-key] only this account can read it; use --group for a service account")
    print("[llama-key] now restart the inference tiers, then Polder: both read the key at start")
    return 0


def run(command: list[str], verify: str | None = None) -> int:
    """Start ``command`` (a llama-server and its arguments) with the key in its environment.

    With ``verify``, the model of that name must pass ``download-models.py verify`` first.
    """
    path = key_file(root=REPO_ROOT)
    key = read_key(path)
    if not key:
        return _error(f"there is no API key in {path}; llama-server is not started. {CREATE_HINT}")
    env = without_llama_arg_env(os.environ)
    env.pop(ENV_LLAMA_API_KEY, None)
    env.pop(LLAMA_SERVER_KEY_ENV, None)
    if sys.platform == "win32":
        # Before the first child, so that the model check ends with this process as well.
        in_job, reason = enable_kill_on_close_job()
        if not in_job:
            print(
                f"[llama-key] WARN: llama-server may outlive this task ({reason})", file=sys.stderr
            )
    if verify is not None:
        check = [sys.executable, str(DOWNLOAD_MODELS), "verify", "--only", verify]
        try:
            passed = subprocess.run(check, env=env, check=False).returncode == 0
        except OSError as exc:
            return _error(
                f"the model check could not be started ({exc.strerror or exc}); "
                "llama-server is not started"
            )
        if not passed:
            return _error(
                f"the model {verify!r} did not pass its check; llama-server is not started"
            )
    env[LLAMA_SERVER_KEY_ENV] = key
    try:
        if sys.platform != "win32":
            os.execve(command[0], command, env)
        return subprocess.run(command, env=env, check=False).returncode
    except OSError as exc:
        return _error(f"{command[0]} could not be started ({exc.strerror or exc})")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llama-key.py",
        description="The API key of the installed inference tiers (see docs/deployment.md).",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    make = commands.add_parser("create", help="create the key file, or set its permissions again")
    make.add_argument(
        "--group", default="", help="Linux and macOS: the group whose members may read the key"
    )
    make.add_argument(
        "--reader",
        action="append",
        default=[],
        metavar="SID",
        help="Windows: an account that may read the key (repeatable)",
    )
    make.add_argument(
        "--rotate", action="store_true", help="replace an existing key with a new one"
    )
    start = commands.add_parser("run", help="start a llama-server with the key")
    start.add_argument(
        "--verify",
        default=None,
        metavar="MODEL",
        help="check this model of tools/models.yaml first; start only if it passes",
    )
    start.add_argument("command", nargs=argparse.REMAINDER, metavar="-- PROGRAM [ARGUMENT ...]")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            command: list[str] = args.command
            if command[:1] == ["--"]:
                command = command[1:]
            if not command:
                parser.error("run needs a program to start")
            return run(command, args.verify)
        if sys.platform == "win32" and args.group:
            parser.error("--group is for Linux and macOS; use --reader <SID>")
        if sys.platform != "win32" and args.reader:
            parser.error("--reader is for Windows; use --group <group>")
        return create(args.group, args.reader, args.rotate)
    except KeyFileError as exc:
        return _error(f"{exc}. {CREATE_HINT}" if args.action == "run" else str(exc))


if __name__ == "__main__":
    sys.exit(main())
