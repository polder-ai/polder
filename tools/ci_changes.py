#!/usr/bin/env python3
"""Decide whether a pull request needs the code jobs of CI, or changes documentation only.

``.github/workflows/ci.yml`` (job ``changes``) pipes the pull request's changed paths into this
script, NUL-separated as ``git diff -z`` writes them. It prints ``code=false`` when every path is
documentation only, else ``code=true``. The code jobs (Python and TypeScript on every OS) then
skip a pull request that only changes documentation. An empty list prints ``code=true``: when
the list cannot be read, everything runs. Pushes to ``main`` and manual runs never ask; they
always run everything. The Docs and Public hygiene jobs always run::

    git diff -z --no-renames --name-only HEAD^1 HEAD | python3 -I tools/ci_changes.py

The workflow runs the base branch's copy of this file, so a change to it gets a full run before it
decides anything. Whether a run passed is decided in ci.yml itself (job ``result``), not here.

Documentation only means: Markdown and image files under ``docs/``, ``mkdocs.yml``, Markdown
files directly in ``changelog.d/`` (the Docs job checks them), and Markdown files in the
repository root, except ``KEEP_CODE``. Package READMEs and ``examples/`` are not on that list,
because tests and the bundle build read some of them, and other files under ``docs/`` (a ``.py``
hook, for example) are code because ruff checks them.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable

#: Root Markdown files that code reads: the bundle build copies THIRD-PARTY-LICENSES.md, and
#: tools/third_party_licenses.py checks it against the lock. Compared without case, as macOS and
#: Windows checkouts do.
KEEP_CODE = frozenset({"third-party-licenses.md"})

#: File types under ``docs/`` that only the documentation build reads.
DOCS_SUFFIXES = (".md", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp")


def is_docs_only(path: str) -> bool:
    """Return whether a changed path, relative to the repository root, is documentation only.

    Anything unusual counts as code: surrounding whitespace, a quoted path, an empty, ``.`` or
    ``..`` component, a backslash, or a control character.
    """
    parts = path.split("/")
    if (
        not path
        or path != path.strip()
        or path.startswith('"')
        or "\\" in path
        or any(part in {"", ".", ".."} for part in parts)
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in path)
    ):
        return False
    lower = path.lower()
    if len(parts) == 1:
        return lower == "mkdocs.yml" or (lower.endswith(".md") and lower not in KEEP_CODE)
    if parts[0] == "changelog.d":
        return len(parts) == 2 and lower.endswith(".md")
    return parts[0] == "docs" and lower.endswith(DOCS_SUFFIXES)


def needs_code(paths: Iterable[str]) -> bool:
    """Return whether the code jobs must run for these changed paths."""
    changed = [p for p in paths if p]
    if not changed:
        return True
    return not all(is_docs_only(p) for p in changed)


def main() -> int:
    """Read NUL-separated paths on stdin and print ``code=true`` or ``code=false``."""
    raw = sys.stdin.buffer.read()
    paths = raw.decode("utf-8", errors="replace").split("\0")
    code = needs_code(paths)
    for path in paths:
        if path:
            # repr() keeps a file name from starting a workflow command (::...) in the log.
            print(f"{'docs' if is_docs_only(path) else 'code'}: {path!r}", file=sys.stderr)
    print(f"code={'true' if code else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
