#!/usr/bin/env python3
"""Block private infrastructure details from entering this public repository.

Scans tracked and staged text files for:

- private IPv4 addresses (RFC 1918): use RFC 5737 documentation ranges instead
- email addresses outside reserved example domains
- Windows drive-letter paths, which are machine-specific

Maintainers who port code from a private codebase can add their own terms through a private
denylist file that never enters the repository::

    POLDER_PRIVATE_DENYLIST=~/private/denylist.txt python tools/check_public_hygiene.py

Denylist format: one term per line (case-insensitive substring), ``re:<pattern>`` for a regular
expression, ``#`` for comments.

A line that must legitimately contain a match can carry the marker ``hygiene: allow``.

Standard library only, so it runs before any environment is set up.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ALLOW_MARKER = "hygiene: allow"

SKIPPED_FILES = {"uv.lock", "pnpm-lock.yaml", "package-lock.json", "LICENSE"}
SKIPPED_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".ico", ".icns", ".gif", ".woff", ".woff2", ".pdf",
}  # fmt: skip

PRIVATE_IPV4 = re.compile(
    r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|192\.168(?:\.\d{1,3}){2})(?![\d.])"
)
EMAIL = re.compile(
    r"(?<![\w.%+-])[\w.%+-]+@(?P<domain>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})"
)
DRIVE_PATH = re.compile(r"(?<![\w])[A-Za-z]:\\(?:\\)?[\w.$%-]")

ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net", "users.noreply.github.com"}
ALLOWED_EMAIL_TLDS = {"example", "test", "invalid", "localhost"}
ALLOWED_EMAIL_LOCAL_PARTS = {"noreply", "no-reply"}
# The project's own published contact addresses.
ALLOWED_EMAILS = {"git@github.com", "conduct@polder-ai.org"}


@dataclass(frozen=True)
class Finding:
    """One hygiene violation."""

    path: str
    line: int
    rule: str
    excerpt: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.excerpt}"


@dataclass(frozen=True)
class DenyTerm:
    """A private denylist entry."""

    label: str
    pattern: re.Pattern[str]


def load_denylist(path: Path) -> list[DenyTerm]:
    """Parse a private denylist file."""
    terms: list[DenyTerm] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("re:"):
            terms.append(DenyTerm(entry, re.compile(entry[3:], re.IGNORECASE)))
        else:
            terms.append(DenyTerm(entry, re.compile(re.escape(entry), re.IGNORECASE)))
    return terms


def email_allowed(address: str, domain: str) -> bool:
    """Return True for addresses that are safe to publish."""
    domain = domain.lower()
    local = address.split("@", 1)[0].lower()
    if address.lower() in ALLOWED_EMAILS or local in ALLOWED_EMAIL_LOCAL_PARTS:
        return True
    if domain in ALLOWED_EMAIL_DOMAINS or domain.endswith(".users.noreply.github.com"):
        return True
    return domain.rsplit(".", 1)[-1] in ALLOWED_EMAIL_TLDS or domain.startswith("example.")


def scan_text(path: str, text: str, denylist: Iterable[DenyTerm] = ()) -> Iterator[Finding]:
    """Yield findings for one file's contents."""
    deny = list(denylist)
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARKER in line:
            continue
        excerpt = line.strip()[:120]
        if PRIVATE_IPV4.search(line):
            yield Finding(path, number, "private-ipv4", excerpt)
        for match in EMAIL.finditer(line):
            if not email_allowed(match.group(0), match.group("domain")):
                yield Finding(path, number, "email", excerpt)
                break
        if DRIVE_PATH.search(line):
            yield Finding(path, number, "drive-path", excerpt)
        for term in deny:
            if term.pattern.search(line):
                yield Finding(path, number, f"denylist[{term.label}]", excerpt)


def candidate_files(root: Path) -> list[str]:
    """Tracked plus untracked, non-ignored files."""
    output = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return sorted({p for p in output.decode("utf-8").split("\0") if p})


def should_skip(path: str) -> bool:
    """Skip lockfiles, license texts, and binary formats."""
    name = Path(path).name
    return name in SKIPPED_FILES or Path(path).suffix.lower() in SKIPPED_SUFFIXES


def read_text(file: Path) -> str | None:
    """Return file contents, or None for binary or unreadable files."""
    try:
        data = file.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    """Run the check; exit code 1 when anything is found."""
    parser = argparse.ArgumentParser(
        description="Block private infrastructure details from this public repository."
    )
    parser.add_argument("paths", nargs="*", help="files to check (default: all repository files)")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    denylist_env = os.environ.get("POLDER_PRIVATE_DENYLIST")
    denylist = load_denylist(Path(denylist_env).expanduser()) if denylist_env else []
    paths = args.paths or candidate_files(root)

    findings: list[Finding] = []
    for rel in paths:
        if should_skip(rel):
            continue
        text = read_text(root / rel)
        if text is not None:
            findings.extend(scan_text(rel, text, denylist))

    for finding in findings:
        print(finding)
    if findings:
        print(
            f"\n{len(findings)} hygiene finding(s). Use example.com, *.example.test and RFC 5737 "
            f"addresses, or mark a deliberate line with '{ALLOW_MARKER}'.",
            file=sys.stderr,
        )
        return 1
    scope = f" (+{len(denylist)} private denylist terms)" if denylist else ""
    print(f"Public hygiene check passed: {len(paths)} files{scope}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
