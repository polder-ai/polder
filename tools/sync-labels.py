#!/usr/bin/env python3
"""Create or update the GitHub labels of the repository from ``.github/labels.yml``.

A maintainer runs this by hand; no workflow does, so it costs no CI minutes. The default is a
dry run that prints what would change; ``--apply`` makes the changes.

    uv run python tools/sync-labels.py                  # dry run: print the plan
    uv run python tools/sync-labels.py --apply          # create and update labels
    uv run python tools/sync-labels.py --repo OWNER/NAME

It uses the GitHub CLI (``gh``), which must be installed and signed in (``gh auth login``). It
creates a label that is missing and updates the color or description of one that differs. It never
deletes or renames a label: labels in the repository that the file does not list are only
reported. Label names match case-insensitively, as on GitHub.

Needs PyYAML to read the file (present under ``uv run``); everything else is the standard library.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
LABELS_FILE = REPO_ROOT / ".github" / "labels.yml"
GH_TIMEOUT_S = 60.0
#: GitHub's limits on a label.
MAX_NAME = 50
MAX_DESCRIPTION = 100
LIST_LIMIT = 500
_COLOR = re.compile(r"^[0-9a-fA-F]{6}$")


class LabelError(Exception):
    """The label file is invalid, or ``gh`` failed."""


@dataclass(frozen=True)
class Label:
    name: str
    color: str  # lower case, no '#'
    description: str = ""


@dataclass(frozen=True)
class Action:
    kind: str  # "create" or "update"
    label: Label
    reason: str = ""


#: Runs a ``gh`` argument list (without the program name) and returns its standard output.
GhRunner = Callable[[Sequence[str]], str]


def parse_labels(raw: Any, source: str = "labels.yml") -> list[Label]:
    """Check the parsed file and return its labels.

    Raises:
        LabelError: a label has no name, a bad color, or a name or description that is too long,
            or a name appears twice.
    """
    items = raw.get("labels") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise LabelError(f"{source}: `labels` must be a non-empty list")
    labels: list[Label] = []
    seen: set[str] = set()
    for index, item in enumerate(items, 1):
        where = f"{source}: label #{index}"
        if not isinstance(item, dict):
            raise LabelError(f"{where} must be a mapping")
        unknown = sorted(set(item) - {"name", "color", "description"})
        if unknown:
            raise LabelError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
        name, color, description = item.get("name"), item.get("color"), item.get("description", "")
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME:
            raise LabelError(f"{where}: name must be 1 to {MAX_NAME} characters")
        where = f"{source}: label '{name}'"
        if not isinstance(color, str) or not _COLOR.match(color):
            raise LabelError(f'{where}: color must be six hex digits in quotes, like "d73a4a"')
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
            raise LabelError(f"{where}: description must be at most {MAX_DESCRIPTION} characters")
        if name.lower() in seen:
            raise LabelError(f"{where}: listed twice")
        seen.add(name.lower())
        labels.append(Label(name=name, color=color.lower(), description=description))
    return labels


def load_labels(path: Path = LABELS_FILE) -> list[Label]:
    """Read ``.github/labels.yml``."""
    try:
        import yaml
    except ImportError as exc:
        raise LabelError("PyYAML is not installed; run with `uv run python ...`") from exc
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise LabelError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise LabelError(f"{path.name} is not valid YAML: {exc}") from exc
    return parse_labels(raw, path.name)


def parse_remote(output: str) -> dict[str, Label]:
    """The labels of ``gh label list --json name,color,description``, keyed by lower-case name."""
    try:
        data = json.loads(output or "[]")
    except ValueError as exc:
        raise LabelError("`gh label list` did not return JSON") from exc
    if not isinstance(data, list):
        raise LabelError("`gh label list` did not return a list")
    remote: dict[str, Label] = {}
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            remote[item["name"].lower()] = Label(
                name=item["name"],
                color=str(item.get("color") or "").lower().lstrip("#"),
                description=str(item.get("description") or ""),
            )
    return remote


def plan(wanted: Sequence[Label], remote: dict[str, Label]) -> list[Action]:
    """What to create and what to update. A label that already matches is not listed."""
    actions: list[Action] = []
    for label in wanted:
        existing = remote.get(label.name.lower())
        if existing is None:
            actions.append(Action("create", label))
            continue
        differences = []
        if existing.color != label.color:
            differences.append(f"color {existing.color} -> {label.color}")
        if existing.description != label.description:
            differences.append("description")
        if differences:
            actions.append(Action("update", label, ", ".join(differences)))
    return actions


def not_in_file(wanted: Sequence[Label], remote: dict[str, Label]) -> list[str]:
    """Names in the repository that the file does not list (they are left alone)."""
    known = {label.name.lower() for label in wanted}
    return sorted(label.name for key, label in remote.items() if key not in known)


def gh_args(action: Action, repo: str | None) -> list[str]:
    """The ``gh`` argument list that carries out one action."""
    verb = "create" if action.kind == "create" else "edit"
    args = [
        "label",
        verb,
        action.label.name,
        "--color",
        action.label.color,
        "--description",
        action.label.description,
    ]
    if repo:
        args += ["--repo", repo]
    return args


def run_gh(args: Sequence[str]) -> str:
    """Run ``gh`` with an argument list (no shell). Raises LabelError on any failure."""
    executable = shutil.which("gh")
    if executable is None:
        raise LabelError("the GitHub CLI (gh) is not installed or not on PATH")
    try:
        done = subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_S,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LabelError(f"gh could not run: {type(exc).__name__}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise LabelError(f"gh {' '.join(args[:2])} failed: {detail[0] if detail else 'no output'}")
    return done.stdout


def sync(
    wanted: Sequence[Label],
    *,
    apply: bool,
    repo: str | None = None,
    gh: GhRunner | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Print the plan; with ``apply`` carry it out. Returns the number of changes planned."""
    gh = gh or run_gh
    list_args = ["label", "list", "--json", "name,color,description", "--limit", str(LIST_LIMIT)]
    if repo:
        list_args += ["--repo", repo]
    remote = parse_remote(gh(list_args))
    actions = plan(wanted, remote)
    for action in actions:
        suffix = f" ({action.reason})" if action.reason else ""
        out(f"{'' if apply else 'would '}{action.kind}: {action.label.name}{suffix}")
        if apply:
            gh(gh_args(action, repo))
    extra = not_in_file(wanted, remote)
    if extra:
        out(f"not in the file, left alone: {', '.join(extra)}")
    unchanged = len(wanted) - len(actions)
    out(f"{len(actions)} to change, {unchanged} already correct" + ("" if apply else " (dry run)"))
    if actions and not apply:
        out("run again with --apply to make these changes")
    return len(actions)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sync-labels.py",
        description=(
            "Create or update the repository's GitHub labels from .github/labels.yml with the "
            "gh CLI. Dry run unless --apply is given. Never deletes a label."
        ),
    )
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan only (the default)")
    parser.add_argument("--repo", metavar="OWNER/NAME", help="repository (default: gh's choice)")
    parser.add_argument("--file", type=Path, default=LABELS_FILE, help="label file")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run exclude each other")
    try:
        sync(load_labels(args.file), apply=args.apply, repo=args.repo)
    except LabelError as exc:
        print(f"[sync-labels] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
