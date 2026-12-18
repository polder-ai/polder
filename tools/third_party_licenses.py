#!/usr/bin/env python3
"""Write THIRD-PARTY-LICENSES.md: the licenses of the dependencies Polder installs.

Python packages come from the synced environment (``importlib.metadata``): name, version,
license, and homepage. ``uv export`` on ``uv.lock`` tells which packages belong to the default
install, to each optional extra, and to the dev group. Node runtime dependencies of the apps come
from ``pnpm licenses list --prod --json``.

Regenerate, from the repository root, after a dependency change::

    uv sync --all-packages --all-extras   # so the metadata of the extras is installed too
    pnpm install
    uv run python tools/third_party_licenses.py

The lock decides which packages and versions are listed. A package that is not installed in the
environment (a platform-specific wheel, or one that only an extra that is not synced needs) takes
its row from the committed file, which this tool reads as input: only the rows of the Python
tables, and only for an identical name and version. Without such a row it keeps the version from
``uv.lock`` and shows its license as UNKNOWN, as does a package whose metadata declares none. An
installed package whose version differs from the lock counts as not installed. Nothing here is
guessed: the one exception to "the metadata declares it" is :data:`LICENSE_FILE_OVERRIDES`, Node
packages whose metadata declares no license but whose license file, read by a maintainer, does.

``--check`` exits 1 when the committed file differs from what would be written, and prints a
unified diff to stderr.

``--bundle <dir>`` writes the file into a built bundle (``tools/build-bundle.py`` runs it): the
Python metadata comes from the bundle's own ``site-packages``, the committed file still fills
in what the bundle does not install, and a section on the bundled runtimes (CPython, Node.js,
llama.cpp) is added from ``<dir>/runtime/sources.json``. That file is never committed.

Standard library only; it runs ``uv`` and ``pnpm`` as subprocesses and never uses the network.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_NAME = "THIRD-PARTY-LICENSES.md"
UNKNOWN = "**UNKNOWN**"
MAX_DIFF_LINES = 200  # longest diff `--check` prints before it says it stopped
WORKSPACE_GLOBS = ("packages/*", "agents/*", "services/*")
APPS_GLOB = "apps/*"
FIRST_PARTY_NODE_SCOPE = "@polder-ai/"
AGPL_EXTRA_SUFFIX = "-agpl"
#: Written by tools/build-bundle.py: where each bundled runtime came from.
BUNDLE_SOURCES = Path("runtime") / "sources.json"
BUNDLE_PYTHON = Path("runtime") / "python"

# A license field longer than this is license text, not an identifier.
_MAX_LICENSE_FIELD = 80

# Node packages whose package.json declares no license but whose license file does, keyed by name
# and exact version, so a new version is checked again (it shows as UNKNOWN until it is). Each
# entry cites the file it was read from. Applied only where the metadata gives no license.
LICENSE_FILE_OVERRIDES: dict[tuple[str, str], str] = {
    # khroma 2.1.0 (a mermaid dependency): its `license` file opens "The MIT License (MIT)".
    ("khroma", "2.1.0"): "MIT",
}

_LGPL = re.compile(r"\bLGPL|Lesser General Public", re.IGNORECASE)
_STRONG_COPYLEFT = re.compile(r"\bAGPL|Affero|(?<![A-Za-z])GPL|(?<!Lesser )General Public", re.I)


class MetadataLike(Protocol):
    """The part of ``importlib.metadata.PackageMetadata`` this script reads."""

    def get(self, name: str, failobj: Any = None) -> Any: ...

    def get_all(self, name: str, failobj: Any = None) -> Any: ...


@dataclass(frozen=True)
class PythonPackage:
    """One Python distribution with the facts the license file shows."""

    name: str
    version: str
    license: str
    homepage: str


@dataclass(frozen=True)
class NodePackage:
    """One Node runtime dependency (all versions that are installed)."""

    name: str
    versions: str
    license: str
    homepage: str


@dataclass(frozen=True)
class BundledLibrary:
    """A library linked into a bundle's CPython, with the bundle path of its license text."""

    name: str
    version: str
    license: str
    license_file: str
    source: str


@dataclass(frozen=True)
class BundledRuntime:
    """A runtime a bundle carries (CPython, Node.js, a llama.cpp build), from sources.json."""

    name: str
    version: str
    license: str
    homepage: str
    path: str
    license_files: tuple[str, ...]
    source: str
    sha256: str


# ---------------------------------------------------------------------------------------------
# Python


def normalize_name(name: str) -> str:
    """Canonical form of a distribution name (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(text: str) -> dict[str, str]:
    """Parse ``uv export --no-hashes`` output into ``{normalized name: version}``.

    Comment lines (``# via ...``), continuation lines, and environment markers are ignored; a
    requirement without a pinned version (a path or URL source) gets an empty version.
    """
    found: dict[str, str] = {}
    for line in text.splitlines():
        if not line or line[0] in " #-":
            continue
        requirement = line.split(";", 1)[0].strip()
        match = re.match(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?:==\s*(\S+))?", requirement
        )
        if match:
            found[normalize_name(match.group(1))] = match.group(2) or ""
    return found


def _clean(value: str) -> str:
    return " ".join(value.split())


def license_from_metadata(metadata: MetadataLike) -> str:
    """The license of a distribution: SPDX expression, short License field, or classifiers.

    Returns :data:`UNKNOWN` when the metadata declares nothing usable. A License field that holds
    the full license text is not an identifier and is skipped in favor of the classifiers.
    """
    expression = _clean(metadata.get("License-Expression") or "")
    if expression:
        return expression
    declared = (metadata.get("License") or "").strip()
    is_identifier = "\n" not in declared and len(declared) <= _MAX_LICENSE_FIELD
    if declared and declared.upper() != "UNKNOWN" and is_identifier:
        return _clean(declared)
    names: list[str] = []
    for classifier in metadata.get_all("Classifier") or []:
        parts = [part.strip() for part in classifier.split("::")]
        if parts[0] != "License" or len(parts) < 2:
            continue
        leaf = parts[-1]
        # "License :: OSI Approved" alone says nothing; the leaf must name a license.
        if leaf != "OSI Approved" and leaf not in names:
            names.append(leaf)
    return " / ".join(names) if names else UNKNOWN


def homepage_from_metadata(metadata: MetadataLike) -> str:
    """The project's home page: ``Home-page``, else a Homepage/Source/Repository project URL."""
    home = _clean(metadata.get("Home-page") or "")
    if home and home.upper() != "UNKNOWN":
        return home
    urls: dict[str, str] = {}
    for entry in metadata.get_all("Project-URL") or []:
        label, _, url = entry.partition(",")
        urls.setdefault(label.strip().lower(), url.strip())
    for label in ("homepage", "home", "source", "source code", "repository", "documentation"):
        if urls.get(label):
            return urls[label]
    return next((url for url in urls.values() if url), "")


def installed_packages(paths: Sequence[str] | None = None) -> dict[str, PythonPackage]:
    """Every distribution visible in the environment (or in ``paths``), by normalized name."""
    found: dict[str, PythonPackage] = {}
    distributions = (
        importlib.metadata.distributions(path=list(paths))
        if paths
        else importlib.metadata.distributions()
    )
    for dist in distributions:
        name = dist.metadata.get("Name")
        if not name:
            continue
        found[normalize_name(name)] = PythonPackage(
            name=name,
            version=dist.version,
            license=license_from_metadata(dist.metadata),
            homepage=homepage_from_metadata(dist.metadata),
        )
    return found


def resolve_packages(
    wanted: Mapping[str, str],
    installed: Mapping[str, PythonPackage],
    previous: Mapping[str, PythonPackage] | None = None,
) -> list[PythonPackage]:
    """Packages from the lock, enriched from the environment; sorted by name.

    The lock decides the version. In order of preference a package takes: the installed metadata
    when its version is the locked one; the ``previous`` (committed) row when its version is the
    locked one and it has a license; else the locked version with an UNKNOWN license. An installed
    version other than the locked one counts as not installed, so the result does not depend on
    what happens to be synced. A requirement without a pinned version accepts what is installed.
    """
    resolved = []
    for key, locked_version in wanted.items():
        package = installed.get(key)
        if package is not None and locked_version in ("", package.version):
            resolved.append(package)
            continue
        carried = (previous or {}).get(key)
        if carried is not None and carried.version == locked_version and carried.license != UNKNOWN:
            resolved.append(carried)
        else:
            resolved.append(PythonPackage(key, locked_version, UNKNOWN, ""))
    return sorted(resolved, key=lambda p: normalize_name(p.name))


def python_groups(
    default: Mapping[str, str],
    extras: Mapping[str, Mapping[str, str]],
    dev: Mapping[str, str],
) -> tuple[dict[str, str], dict[tuple[str, ...], dict[str, str]], dict[str, str]]:
    """Split the locked packages into default, per-extras-set, and dev-only groups.

    ``extras`` maps an extra to everything its install contains. A package that several extras
    add (torch, for instance) appears once, under the tuple of all the extras that add it.
    Packages already in the default install are not repeated, and packages only the dev group
    needs are listed separately.
    """
    by_set: dict[tuple[str, ...], dict[str, str]] = {}
    added: dict[str, set[str]] = {}
    versions: dict[str, str] = {}
    for extra, packages in extras.items():
        for key, version in packages.items():
            if key in default:
                continue
            added.setdefault(key, set()).add(extra)
            versions[key] = version
    for key, names in added.items():
        by_set.setdefault(tuple(sorted(names)), {})[key] = versions[key]
    dev_only = {k: v for k, v in dev.items() if k not in default and k not in added}
    return dict(default), by_set, dev_only


# ---------------------------------------------------------------------------------------------
# Workspace discovery


def workspace_pyprojects(root: Path) -> list[Path]:
    """The ``pyproject.toml`` of every Python workspace member."""
    found: list[Path] = []
    for pattern in WORKSPACE_GLOBS:
        found.extend(sorted(root.glob(f"{pattern}/pyproject.toml")))
    return found


def discover_extras(root: Path) -> tuple[list[str], set[str]]:
    """Names of all optional extras and of all workspace members, from their pyproject files."""
    extras: set[str] = set()
    members: set[str] = set()
    for path in workspace_pyprojects(root):
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
        if project.get("name"):
            members.add(normalize_name(project["name"]))
        extras.update(project.get("optional-dependencies", {}))
    return sorted(extras), members


# ---------------------------------------------------------------------------------------------
# Node


def parse_pnpm_licenses(data: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[NodePackage]:
    """Flatten the JSON of ``pnpm licenses list --json`` (grouped by license) into a list.

    First-party workspace packages are left out. Sorted by name; a package without a license
    is marked UNKNOWN, unless :data:`LICENSE_FILE_OVERRIDES` names it with every version listed.
    """
    packages = []
    for group, entries in data.items():
        for entry in entries:
            name = str(entry.get("name", ""))
            if not name or name.startswith(FIRST_PARTY_NODE_SCOPE):
                continue
            license_name = _clean(str(entry.get("license") or group or ""))
            if not license_name or license_name.lower() in {"unknown", "unlicensed"}:
                versions = [str(v) for v in entry.get("versions", [])]
                overrides = {LICENSE_FILE_OVERRIDES.get((name, v)) for v in versions}
                known = overrides.pop() if len(overrides) == 1 else None
                license_name = known or UNKNOWN
            packages.append(
                NodePackage(
                    name=name,
                    versions=", ".join(sorted(str(v) for v in entry.get("versions", []))),
                    license=license_name,
                    homepage=_clean(str(entry.get("homepage") or "")),
                )
            )
    return sorted(packages, key=lambda p: p.name.lower())


# ---------------------------------------------------------------------------------------------
# Rendering


_NODE_HEADING = "## Node: runtime dependencies"
_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


def previous_python_rows(text: str) -> dict[str, PythonPackage]:
    """The Python table rows of a file :func:`render` wrote, by normalized name.

    Reads the tables above the Node section only, undoes the escaping of ``|`` and the ``-`` that
    stands for an empty cell. Anything else in the text is ignored, so a missing or unreadable
    file yields no rows.
    """
    rows: dict[str, PythonPackage] = {}
    for line in text.split(_NODE_HEADING, 1)[0].splitlines():
        if not (line.startswith("| ") and line.endswith(" |")):
            continue
        cells = [cell.strip().replace("\\|", "|") for cell in _UNESCAPED_PIPE.split(line[2:-2])]
        if len(cells) != 4 or cells[0] == "Package":
            continue
        name, version, license_name, homepage = cells
        rows[normalize_name(name)] = PythonPackage(
            name, version, license_name, "" if homepage == "-" else homepage
        )
    return rows


def _cell(value: str) -> str:
    return _clean(value).replace("|", "\\|") or "-"


def _table(rows: Iterable[tuple[str, str, str, str]], headers: tuple[str, ...]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def _python_rows(packages: Sequence[PythonPackage]) -> list[tuple[str, str, str, str]]:
    return [(p.name, p.version, p.license, p.homepage) for p in packages]


def _node_rows(packages: Sequence[NodePackage]) -> list[tuple[str, str, str, str]]:
    return [(p.name, p.versions, p.license, p.homepage) for p in packages]


def render(
    *,
    default: Sequence[PythonPackage],
    extras: Mapping[tuple[str, ...], Sequence[PythonPackage]],
    empty_extras: Sequence[str],
    dev: Sequence[PythonPackage],
    node: Mapping[str, Sequence[NodePackage]],
) -> str:
    """The full Markdown document. Deterministic: no dates, sorted rows."""
    headers = ("Package", "Version", "License", "Homepage")
    out: list[str] = [
        "# Third-party licenses",
        "",
        "<!-- Generated by tools/third_party_licenses.py. Do not edit by hand. -->",
        "",
        "This file lists the third-party software that a Polder installation depends on and the",
        "license each package declares. It is generated, not legal advice: a package is listed",
        "with the license its own metadata declares (for a few Node packages whose metadata",
        "declares none, the license their license file states; the tool names them), and",
        "**UNKNOWN** means the package declares none or was not installed where this file was",
        "generated (for example the NVIDIA CUDA wheels that only install on Linux, or a package",
        "that no installed extra needed).",
        "Polder itself is licensed under Apache-2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).",
        "",
        "To regenerate it after a dependency change, from the repository root:",
        "",
        "```bash",
        "uv sync --all-packages --all-extras",
        "pnpm install",
        "uv run python tools/third_party_licenses.py",
        "```",
        "",
    ]

    every_python: list[PythonPackage] = [
        *default,
        *(p for group in extras.values() for p in group),
        *dev,
    ]
    every_node: list[NodePackage] = [p for group in node.values() for p in group]
    every: list[PythonPackage | NodePackage] = [*every_python, *every_node]
    lgpl = sorted({(p.name, p.license) for p in every if _LGPL.search(p.license)})
    strong = sorted(
        {
            (p.name, p.license)
            for p in every
            if _STRONG_COPYLEFT.search(p.license) and not _LGPL.search(p.license)
        }
    )
    unknown = sorted(
        {p.name for p in every_python if p.license == UNKNOWN}
        | {p.name for p in every_node if p.license == UNKNOWN}
    )

    out += ["## Notes", ""]
    if lgpl:
        names = ", ".join(f"`{name}`" for name, _ in lgpl)
        out += [
            f"- **LGPL packages:** {names}. Polder uses LGPL packages only as unmodified "
            "libraries that are installed as separate packages and imported dynamically; it "
            "neither modifies nor vendors them.",
        ]
    else:
        out += ["- **LGPL packages:** none found."]
    # An extra named *-agpl installs AGPL code by design, even when its metadata is not at hand.
    agpl_extras = {
        p.name: "AGPL extra"
        for names_tuple, group in extras.items()
        if any(name.endswith(AGPL_EXTRA_SUFFIX) for name in names_tuple)
        for p in group
    }
    strong_found = {name: lic for name, lic in strong}
    for name, label in agpl_extras.items():
        strong_found.setdefault(name, label)
    if strong_found:
        names = ", ".join(f"`{name}` ({lic})" for name, lic in sorted(strong_found.items()))
        out += [
            f"- **Strong copyleft (GPL or AGPL):** {names}. These are optional extras that are "
            "never installed by default; installing one makes the combined work subject to its "
            "license. See the README of the package that declares the extra.",
        ]
    if unknown:
        names = ", ".join(f"`{name}`" for name in unknown)
        out += [f"- **License UNKNOWN:** {names}."]
    else:
        out += ["- **License UNKNOWN:** none."]
    out += [
        "- **Model weights** are not part of Polder and are not listed here; each model keeps its "
        "own license (see `tools/models.yaml`).",
        "- **Third-party product names** such as Confluence and Jira are trademarks of their "
        "owners; see [NOTICE](NOTICE).",
        "",
    ]

    out += [
        "## Python: default install",
        "",
        "What `uv sync --all-packages` installs for the workspace, without optional extras and "
        "without the dev group.",
        "",
        *_table(_python_rows(default), headers),
        "",
        "## Python: optional extras",
        "",
        "Installed only with `--extra NAME`. A package that several extras add is listed once, "
        "under all of them.",
        "",
    ]
    if empty_extras:
        names = ", ".join(f"`{name}`" for name in empty_extras)
        out += [f"Adds nothing beyond the default install: {names}.", ""]
    for names_tuple in sorted(extras):
        heading = ", ".join(f"`{name}`" for name in names_tuple)
        out += [f"### Extra {heading}", "", *_table(_python_rows(extras[names_tuple]), headers), ""]
    out += [
        "## Python: development tools",
        "",
        "The `dev` dependency group (tests, linting, documentation build). Not part of a runtime "
        "installation.",
        "",
        *_table(_python_rows(dev), headers),
        "",
        "## Node: runtime dependencies",
        "",
        "From `pnpm licenses list --prod` for each app. Development tools and the build chain are "
        "not listed.",
        "",
    ]
    for app, packages in node.items():
        out += [f"### {app}", "", *_table(_node_rows(packages), headers), ""]
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------------------------
# Bundles


def parse_bundle_sources(data: object) -> list[BundledRuntime]:
    """The runtimes listed in a bundle's ``runtime/sources.json``, in file order.

    Raises:
        ValueError: the file is not the shape build-bundle.py writes.
    """
    if not isinstance(data, Mapping) or not isinstance(data.get("components"), list):
        raise ValueError("expected an object with a `components` list")
    runtimes = []
    for index, entry in enumerate(data["components"]):
        if not isinstance(entry, Mapping):
            raise ValueError(f"components[{index}] is not an object")
        text = {
            key: str(entry.get(key) or "").strip()
            for key in ("name", "version", "license", "homepage", "path", "source", "sha256")
        }
        if not text["name"] or not text["path"]:
            raise ValueError(f"components[{index}] needs a `name` and a `path`")
        files = entry.get("license_files") or []
        if not isinstance(files, list):
            raise ValueError(f"components[{index}].license_files is not a list")
        runtimes.append(
            BundledRuntime(
                **text,
                license_files=tuple(str(item) for item in files),
            )
        )
    return runtimes


def parse_bundle_libraries(data: object) -> list[BundledLibrary]:
    """The libraries linked into the bundle's CPython (``cpython_libraries`` of sources.json).

    Raises:
        ValueError: an entry is not the shape build-bundle.py writes.
    """
    entries = data.get("cpython_libraries") if isinstance(data, Mapping) else None
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError("`cpython_libraries` is not a list")
    libraries = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValueError(f"cpython_libraries[{index}] is not an object")
        text = {
            key: str(entry.get(key) or "").strip()
            for key in ("name", "version", "license", "license_file", "source")
        }
        if not text["name"] or not text["license_file"]:
            raise ValueError(f"cpython_libraries[{index}] needs a `name` and a `license_file`")
        libraries.append(BundledLibrary(**text))
    return libraries


def bundle_build_line(data: object) -> str:
    """One sentence on what the bundle was built from (``build`` of sources.json), or ""."""
    build = data.get("build") if isinstance(data, Mapping) else None
    if not isinstance(build, Mapping):
        return ""
    commit = str(build.get("commit") or "").strip() or "an unknown commit"
    dirty = " with local changes (not a release build)" if build.get("dirty") else ""
    return f"Built from commit `{commit}`{dirty}."


def render_bundle_section(
    runtimes: Sequence[BundledRuntime],
    libraries: Sequence[BundledLibrary] = (),
    build_line: str = "",
) -> str:
    """The section a bundle's license file adds: its runtimes, their sources and licenses."""
    out = [
        "## Bundled runtimes",
        "",
        "This bundle carries its own runtimes, so the computer needs no Python or Node.js. The "
        "build checked each archive against the SHA-256 below before unpacking it. Each runtime "
        "keeps its upstream license files in the folder named here.",
        "",
        *_table(
            ((r.name, r.version, r.license or UNKNOWN, r.homepage) for r in runtimes),
            ("Component", "Version", "License", "Homepage"),
        ),
        "",
    ]
    for runtime in runtimes:
        files = ", ".join(f"`{name}`" for name in runtime.license_files) or "none found"
        out += [
            f"- **{runtime.name}** in `{runtime.path}`: from {runtime.source or 'unknown'}, "
            f"SHA-256 `{runtime.sha256 or 'unknown'}`; license files: {files}.",
        ]
    libs = list(libraries)
    if libs:
        out += [
            "",
            "### Libraries linked into CPython",
            "",
            "python-build-standalone links these libraries into the bundled CPython. Their "
            "upstream license texts, at the versions below, are in the files named here.",
            "",
            *_table(
                ((lib.name, lib.version, lib.license, f"`{lib.license_file}`") for lib in libs),
                ("Library", "Version", "License", "License text"),
            ),
        ]
    if build_line:
        out += ["", build_line]
    return "\n".join(out).rstrip() + "\n"


def bundle_metadata_paths(bundle: Path) -> list[str]:
    """``site-packages`` of a bundle's Python (Windows and POSIX layouts)."""
    python = bundle / BUNDLE_PYTHON
    found = [python / "Lib" / "site-packages", *sorted(python.glob("lib/python3.*/site-packages"))]
    return [str(path) for path in found if path.is_dir()]


def generate_for_bundle(
    root: Path,
    bundle: Path,
    metadata_paths: Sequence[str] | None = None,
    *,
    with_node: bool = True,
) -> str:
    """The license file of a built bundle: the repository's document plus its runtimes.

    Python metadata comes from the bundle's ``site-packages`` unless ``metadata_paths`` names
    other folders; the committed file fills in what the bundle does not install.
    """
    sources = bundle / BUNDLE_SOURCES
    try:
        data = json.loads(sources.read_text(encoding="utf-8"))
        runtimes = parse_bundle_sources(data)
        libraries = parse_bundle_libraries(data)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read {sources}: {exc}") from exc
    committed = root / OUTPUT_NAME
    previous = committed.read_text(encoding="utf-8") if committed.exists() else ""
    paths = list(metadata_paths or bundle_metadata_paths(bundle)) or None
    text = generate(root, paths, with_node=with_node, previous_text=previous)
    return text + "\n" + render_bundle_section(runtimes, libraries, bundle_build_line(data))


# ---------------------------------------------------------------------------------------------
# Running the tools


def _run(command: Sequence[str], cwd: Path) -> str:
    """Run a command and return its stdout, decoded as UTF-8 whatever the locale is.

    ``uv`` and ``pnpm`` print UTF-8, but text mode would use the locale code page (cp1252 on
    Windows). Corrupt stdout raises; stderr only feeds the error message, so it is decoded
    leniently and a failing command still reports itself.
    """
    result = subprocess.run(list(command), cwd=cwd, capture_output=True, check=False)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"error: `{' '.join(command)}` failed ({result.returncode}):\n{stderr}")
    return str(result.stdout.decode("utf-8"))


def uv_export(root: Path, *flags: str) -> dict[str, str]:
    """Run ``uv export`` against the lock (never re-locking) and parse the result."""
    base = [
        "uv", "export", "--all-packages", "--no-hashes", "--no-header", "--no-emit-workspace",
        "--frozen",
    ]  # fmt: skip
    return parse_requirements(_run([*base, *flags], root))


def pnpm_command() -> list[str]:
    """``pnpm``, or ``corepack pnpm`` when only Corepack is on PATH, as the paths found.

    The full path matters on Windows: there both are ``.cmd`` shims, which ``subprocess`` cannot
    start by bare name (it does not apply PATHEXT), but can by the path ``shutil.which`` returns.
    """
    pnpm = shutil.which("pnpm")
    if pnpm:
        return [pnpm]
    corepack = shutil.which("corepack")
    if corepack:
        return [corepack, "pnpm"]
    raise SystemExit("error: neither pnpm nor corepack found on PATH; install one of them")


def node_licenses(root: Path) -> dict[str, list[NodePackage]]:
    """Runtime dependencies per app under ``apps/``, keyed by directory."""
    result: dict[str, list[NodePackage]] = {}
    for manifest in sorted(root.glob(f"{APPS_GLOB}/package.json")):
        app = manifest.parent
        relative = app.relative_to(root).as_posix()
        output = _run(
            [*pnpm_command(), "--filter", f"./{relative}", "licenses", "list", "--prod", "--json"],
            root,
        )
        result[relative] = parse_pnpm_licenses(json.loads(output or "{}"))
    return result


def generate(
    root: Path,
    metadata_paths: Sequence[str] | None = None,
    *,
    with_node: bool = True,
    previous_text: str = "",
) -> str:
    """Collect everything and return the document text.

    ``previous_text`` is the committed file; its Python rows fill in packages the lock lists but
    this environment does not have installed (see :func:`resolve_packages`).
    """
    extra_names, _members = discover_extras(root)
    default_lock = uv_export(root, "--no-dev")
    extras_lock = {name: uv_export(root, "--no-dev", "--extra", name) for name in extra_names}
    dev_lock = uv_export(root, "--only-dev")
    default, by_set, dev_only = python_groups(default_lock, extras_lock, dev_lock)
    installed = installed_packages(metadata_paths)
    previous = previous_python_rows(previous_text)
    added_by = {extra for names in by_set for extra in names}
    return render(
        default=resolve_packages(default, installed, previous),
        extras={
            names: resolve_packages(group, installed, previous) for names, group in by_set.items()
        },
        empty_extras=[name for name in extra_names if name not in added_by],
        dev=resolve_packages(dev_only, installed, previous),
        node=node_licenses(root) if with_node else {},
    )


def _diff(current: str, text: str, name: str) -> str:
    """A unified diff from the committed text to the generated one, capped at MAX_DIFF_LINES."""
    lines = list(
        difflib.unified_diff(
            current.splitlines(),
            text.splitlines(),
            fromfile=f"{name} (committed)",
            tofile=f"{name} (generated)",
            lineterm="",
        )
    )
    if len(lines) > MAX_DIFF_LINES:
        omitted = len(lines) - MAX_DIFF_LINES
        lines = [*lines[:MAX_DIFF_LINES], f"... diff truncated: {omitted} more lines not shown"]
    return "\n".join(lines)


def _print_stderr(message: str) -> None:
    """Print to stderr without failing on characters the console's encoding cannot hold."""
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
    print(message.encode(encoding, errors="backslashreplace").decode(encoding), file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root")
    parser.add_argument("--output", type=Path, help=f"file to write (default: ROOT/{OUTPUT_NAME})")
    parser.add_argument(
        "--metadata-path",
        action="append",
        dest="metadata_paths",
        help="read package metadata from this site-packages directory instead of the running "
        "environment (repeatable)",
    )
    parser.add_argument("--no-node", action="store_true", help="skip the Node dependencies")
    parser.add_argument("--check", action="store_true", help="exit 1 if the file is out of date")
    parser.add_argument(
        "--bundle",
        type=Path,
        help=f"write BUNDLE/{OUTPUT_NAME} for a built bundle, with a section on its runtimes",
    )
    args = parser.parse_args(argv)
    if args.bundle is not None and (args.check or args.output):
        parser.error("--bundle writes BUNDLE/" + OUTPUT_NAME + "; it takes no --check or --output")

    root: Path = args.root.resolve()
    if args.bundle is not None:
        bundle: Path = args.bundle.resolve()
        text = generate_for_bundle(root, bundle, args.metadata_paths, with_node=not args.no_node)
        target = bundle / OUTPUT_NAME
        target.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {target}")
        return 0
    output: Path = args.output or root / OUTPUT_NAME
    current = output.read_text(encoding="utf-8") if output.exists() else ""
    text = generate(root, args.metadata_paths, with_node=not args.no_node, previous_text=current)
    if args.check:
        if current != text:
            _print_stderr(f"{output.name} is out of date; run tools/third_party_licenses.py")
            _print_stderr(_diff(current, text, output.name))
            return 1
        return 0
    output.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
