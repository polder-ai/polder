#!/usr/bin/env python3
"""Check changelog fragments, and merge them into ``CHANGELOG.md`` at release time.

A pull request adds one file under ``changelog.d/`` instead of editing ``CHANGELOG.md``, so two
pull requests no longer conflict there. ``changelog.d/README.md`` describes the format. CI runs
``check``; a maintainer runs ``release`` while preparing a release::

    python3 tools/changelog.py check
    python3 tools/changelog.py release X.Y.Z --dry-run   # print the new sections, change nothing
    python3 tools/changelog.py release X.Y.Z [--date YYYY-MM-DD]

``release`` moves the ``[Unreleased]`` entries and the fragments into a ``## [X.Y.Z] - DATE``
section (hand-written entries first, then fragments by issue number), updates the compare links,
and deletes the fragments it used. It never adds or rewraps text. ``--root DIR`` works on another
checkout. Exit status: 0 success, 1 a problem (all of them are listed), 2 wrong usage.

Standard library only, and it never calls git.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHANGELOG_NAME = "CHANGELOG.md"
FRAGMENTS_NAME = "changelog.d"
README_NAME = "README.md"
#: Section headings in the order a release lists them. A fragment's type is the name in lower case.
SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
UNRELEASED = "## [Unreleased]"

_TYPES = tuple(name.lower() for name in SECTIONS)
#: Lower case only (case-insensitive file systems), with a length cap (Windows paths).
_FRAGMENT_NAME = re.compile(rf"[a-z0-9][a-z0-9-]{{0,60}}\.({'|'.join(_TYPES)})\.md")
_ISSUE = re.compile(r"([0-9]+)[-.]")
#: A Markdown heading, also inside a list item. ``#201)`` at the start of a wrapped line is not one.
_HEADING = re.compile(r"\s*(?:- +)?#{1,6}(?:\s|$)")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?")
_PEP440 = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+)\.?(a|b|rc)([0-9]+)")
_LINK_DEFINITION = re.compile(r"\[[^\]]+\]:\s*\S")
#: C0 and C1 controls except tab, DEL, and the bidirectional overrides and isolates. A dry run
#: writes a fragment to the maintainer's terminal.
_UNSAFE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class ChangelogError(Exception):
    """A fragment or ``CHANGELOG.md`` is invalid, or a release could not be carried out."""

    def __init__(self, *problems: str) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Fragment:
    """One valid file of ``changelog.d/``."""

    path: Path
    section: str
    lines: tuple[str, ...]

    @property
    def sort_key(self) -> tuple[bool, int, str]:
        """By issue number, then file name; fragments without an issue number come last."""
        issue = _ISSUE.match(self.path.name)
        return (issue is None, int(issue[1]) if issue else 0, self.path.name)


@dataclass(frozen=True)
class CompareLink:
    """The parts of ``[Unreleased]: <url>/compare/<old>...<head>``."""

    url: str
    old: str
    head: str


@dataclass(frozen=True)
class Changelog:
    """``CHANGELOG.md`` split around its ``[Unreleased]`` block."""

    lines: list[str]
    start: int  # the [Unreleased] heading
    end: int  # the first line after its block
    intro: list[str]  # text before the first section
    sections: dict[str, list[str]]
    link: int  # the [Unreleased]: line
    compare: CompareLink


def _trim(lines: Sequence[str]) -> list[str]:
    """The lines without the blank ones at both ends."""
    filled = [index for index, line in enumerate(lines) if line.strip()]
    return list(lines[filled[0] : filled[-1] + 1]) if filled else []


def parse_fragment(data: bytes) -> tuple[list[str], list[str]]:
    """Return the lines of a fragment and what is wrong with its content."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], ["not valid UTF-8"]
    lines = text.replace("\r\n", "\n").split("\n")
    body = _trim(lines)
    if not body:
        return [], ["the file is empty"]
    first = next(number for number, line in enumerate(lines, 1) if line.strip())
    problems = []
    for number, line in enumerate(body, first):
        if not line.strip():
            problem = "blank line inside the entry"
        elif "\r" in line:
            problem = "carriage return without a line feed"
        elif unsafe := _UNSAFE.search(line):
            problem = f"control or text-direction character U+{ord(unsafe[0]):04X}"
        elif _HEADING.match(line):
            problem = "headings are not allowed; the file name gives the section"
        elif number == first and not line.startswith("- "):
            problem = "the entry must start with '- '"
        elif not line.startswith(("- ", "  ")):
            problem = "a line must start with '- ' or two spaces"
        else:
            continue
        problems.append(f"line {number}: {problem}")
    return body, problems


def load_fragments(directory: Path) -> tuple[list[Fragment], list[str]]:
    """Read ``changelog.d/``: the valid fragments in release order, and every problem."""
    if directory.is_symlink():  # release would delete files outside the repository
        return [], [f"{FRAGMENTS_NAME!r} is a symlink; it must be a directory"]
    try:
        entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return [], [f"cannot read {directory.name!r}: {exc.strerror or exc}"]
    fragments: list[Fragment] = []
    problems: list[str] = []
    for entry in entries:
        # repr() keeps a file name from starting a workflow command (::...) in the CI log.
        where = repr(f"{FRAGMENTS_NAME}/{entry.name}")
        if entry.is_symlink() or not entry.is_file():
            problems.append(f"{where}: not a regular file")
            continue
        if entry.name in (README_NAME, ".DS_Store"):  # the macOS Finder leaves the latter
            continue
        name = _FRAGMENT_NAME.fullmatch(entry.name)
        if name is None:
            problems.append(
                f"{where}: not a fragment name; use <issue>-<slug>.<type>.md in lower case, "
                f"with one of the types {', '.join(_TYPES)}"
            )
            continue
        try:
            data = entry.read_bytes()
        except OSError as exc:
            problems.append(f"{where}: cannot read it: {exc.strerror or exc}")
            continue
        lines, wrong = parse_fragment(data)
        if wrong:
            problems.extend(f"{where}: {problem}" for problem in wrong)
            continue
        fragments.append(Fragment(entry, SECTIONS[_TYPES.index(name[1])], tuple(lines)))
    return sorted(fragments, key=lambda fragment: fragment.sort_key), problems


def _link_block_start(lines: Sequence[str]) -> int:
    """The first line of the link definitions that end the file."""
    start = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        if _LINK_DEFINITION.match(lines[index]):
            start = index
        elif lines[index].strip():
            break
    return start


def parse_compare_link(line: str) -> CompareLink | None:
    """Split ``[Unreleased]: <url>/compare/<old>...<head>``, or return None.

    String searches, because a regular expression for this backtracks quadratically on a long
    line and CI runs ``check`` on pull requests from forks. ``<url>`` ends at the last
    ``/compare/`` that still has an ``<old>...<head>`` behind it.
    """
    before, label, rest = line.partition("[Unreleased]:")
    words = rest.split()
    if before or not label or not rest[:1].isspace() or len(words) != 1:
        return None
    target = words[0]
    last_dots = target.rfind("...", 0, len(target) - 1)  # one that leaves a <head>
    marker = target.rfind("/compare/", 1, max(last_dots - 1, 0))  # one that leaves an <old>
    if marker < 0:
        return None
    old = marker + len("/compare/")
    dots = target.find("...", old + 1)
    return CompareLink(target[:marker], target[old:dots], target[dots + 3 :])


def parse_changelog(text: str, version: str | None = None) -> tuple[Changelog | None, list[str]]:
    """Split the changelog, or return every problem with its structure.

    With ``version``, a changelog that already has a heading for it is a problem too.
    """
    lines = text.split("\n")
    problems: list[str] = []
    if version is not None and any(line.startswith(f"## [{version}]") for line in lines):
        problems.append(f"{CHANGELOG_NAME}: version {version!r} already has a heading")

    headings = [index for index, line in enumerate(lines) if line.rstrip() == UNRELEASED]
    start = end = 0
    intro: list[str] = []
    sections: dict[str, list[str]] = {}
    if len(headings) != 1:
        problems.append(
            f"{CHANGELOG_NAME}: expected one {UNRELEASED!r} heading, found {len(headings)}"
        )
    else:
        start = headings[0]
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
        )
        link_block = _link_block_start(lines)
        if link_block > start:
            end = min(end, link_block)
        current = intro
        for index in range(start + 1, end):
            line = lines[index]
            if not line.startswith("### "):
                current.append(line)
                continue
            name = line[4:].strip()
            if name not in SECTIONS:
                problems.append(f"{CHANGELOG_NAME} line {index + 1}: unknown section {name!r}")
            elif name in sections:
                problems.append(f"{CHANGELOG_NAME} line {index + 1}: section {name!r} twice")
            current = sections.setdefault(name, [])

    links = [index for index, line in enumerate(lines) if line.startswith("[Unreleased]:")]
    compare = parse_compare_link(lines[links[0]]) if len(links) == 1 else None
    if compare is None or links[0] < end:
        problems.append(
            f"{CHANGELOG_NAME}: expected one '[Unreleased]: <url>/compare/<from>...<to>' line "
            "in the link block"
        )
    if problems or compare is None:
        return None, problems
    trimmed = {name: _trim(body) for name, body in sections.items()}
    return Changelog(lines, start, end, _trim(intro), trimmed, links[0], compare), []


def version_problems(version: str) -> list[str]:
    """Why ``version`` cannot be released, as far as its spelling goes."""
    if _VERSION.fullmatch(version):
        return []
    message = f"{version!r} is not a SemVer version such as 1.2.3 or 1.2.3-beta.1"
    pep440 = _PEP440.fullmatch(version)
    if pep440:
        stage = {"a": "alpha", "b": "beta", "rc": "rc"}[pep440[2]]
        message += f"; for this PEP 440 form use {pep440[1]}-{stage}.{pep440[3]}"
    return [message]


def load(root: Path, version: str | None = None) -> tuple[Changelog, list[Fragment]]:
    """Read and validate the changelog and the fragments under ``root``.

    Raises:
        ChangelogError: with every problem found, including those of ``version`` when given.
    """
    problems = version_problems(version) if version is not None else []
    changelog: Changelog | None = None
    path = root / CHANGELOG_NAME
    if path.is_symlink():
        problems.append(f"{CHANGELOG_NAME} is a symlink; it must be a regular file")
    else:
        try:
            text = path.read_bytes().decode("utf-8")
        except OSError as exc:
            problems.append(f"cannot read {CHANGELOG_NAME}: {exc.strerror or exc}")
        except UnicodeDecodeError:
            problems.append(f"{CHANGELOG_NAME}: not valid UTF-8")
        else:
            changelog, wrong = parse_changelog(text.replace("\r\n", "\n"), version)
            problems.extend(wrong)
    fragments, wrong = load_fragments(root / FRAGMENTS_NAME)
    problems.extend(wrong)
    if problems or changelog is None:
        raise ChangelogError(*problems)
    return changelog, fragments


def new_sections(
    changelog: Changelog, fragments: Sequence[Fragment], version: str, date: str
) -> list[str]:
    """The new ``[Unreleased]`` and version sections, ending with a blank line.

    Hand-written entries stay first in each section; ``fragments`` follow in the given order.
    """
    result = [UNRELEASED, "", f"## [{version}] - {date}"]
    if changelog.intro:
        result += ["", *changelog.intro]
    for name in SECTIONS:
        entries = list(changelog.sections.get(name, []))
        for fragment in fragments:
            if fragment.section == name:
                entries.extend(fragment.lines)
        if entries:
            result += ["", f"### {name}", "", *entries]
    return [*result, ""]


def compare_links(compare: CompareLink, version: str) -> list[str]:
    """The new ``[Unreleased]`` link and the link of ``version``, from the old one."""
    return [
        f"[Unreleased]: {compare.url}/compare/v{version}...{compare.head}",
        f"[{version}]: {compare.url}/compare/{compare.old}...v{version}",
    ]


def _replace_file(path: Path, text: str) -> None:
    """Write ``text`` to a temporary file next to ``path``, then move it over ``path``."""
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with open(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        shutil.copymode(path, temporary)  # mkstemp creates the file readable by its owner only
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def release(root: Path, version: str, date: str, *, dry_run: bool = False) -> int:
    """Merge the fragments into ``CHANGELOG.md`` as ``version`` and delete them.

    A dry run writes the new sections and link lines to standard output and changes nothing.

    Returns:
        The number of fragments used.

    Raises:
        ChangelogError: nothing was changed, except when only deleting fragments failed.
    """
    changelog, fragments = load(root, version)
    if not (fragments or changelog.intro or any(changelog.sections.values())):
        raise ChangelogError("nothing to release: [Unreleased] is empty and there are no fragments")
    sections = new_sections(changelog, fragments, version, date)
    links = compare_links(changelog.compare, version)
    if dry_run:
        # Bytes, because a cp1252 Windows console cannot encode every character of an entry.
        sys.stdout.flush()
        sys.stdout.buffer.write("".join(f"{line}\n" for line in [*sections, *links]).encode())
        sys.stdout.buffer.flush()
        return len(fragments)

    lines = changelog.lines
    new = [
        *lines[: changelog.start],
        *sections,
        *lines[changelog.end : changelog.link],
        *links,
        *lines[changelog.link + 1 :],
    ]
    try:
        _replace_file(root / CHANGELOG_NAME, "\n".join(new))
    except OSError as exc:
        raise ChangelogError(f"cannot write {CHANGELOG_NAME}: {exc.strerror or exc}") from exc

    remaining = []
    for fragment in fragments:
        try:
            fragment.path.unlink()
        except OSError:
            remaining.append(f"{FRAGMENTS_NAME}/{fragment.path.name}")
    if remaining:
        raise ChangelogError(
            f"{CHANGELOG_NAME} now lists {version}, but these fragments could not be deleted: "
            f"{', '.join(map(repr, remaining))}",
            "delete them by hand; do not run release again",
        )
    return len(fragments)


def _date(value: str) -> str:
    """argparse type: a calendar date as ``YYYY-MM-DD``."""
    try:
        if datetime.date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"{value!r} is not a date as YYYY-MM-DD")


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``check`` or ``release``; return the exit status."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser = argparse.ArgumentParser(
        prog="changelog.py",
        description="Check changelog.d/ fragments and merge them into CHANGELOG.md at release.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check", parents=[common], help="validate the fragments and the [Unreleased] section"
    )
    cut = commands.add_parser(
        "release", parents=[common], help="move [Unreleased] and the fragments into a version"
    )
    cut.add_argument("version", metavar="X.Y.Z", help="SemVer version, without a leading v")
    cut.add_argument("--date", type=_date, help="release date, YYYY-MM-DD (default: today)")
    cut.add_argument("--dry-run", action="store_true", help="print the result, change nothing")
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            _, fragments = load(args.root)
            print(f"[changelog] OK: {len(fragments)} fragment(s) and {CHANGELOG_NAME} are valid")
        else:
            date = args.date or datetime.date.today().isoformat()
            used = release(args.root, args.version, date, dry_run=args.dry_run)
            if not args.dry_run:
                print(f"[changelog] released {args.version}: {used} fragment(s) merged and deleted")
    except ChangelogError as exc:
        for problem in exc.problems:
            print(f"[changelog] ERROR: {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
