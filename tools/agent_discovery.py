"""Shared helpers for the maintenance tools: find agents and resolve their configuration.

An agent is a directory under ``agents/`` that contains an ``agent.yaml`` manifest. The tools
never hardcode a list of agents. They resolve each agent's configuration with the same load
order the agents use:

1. the file named by the agent's config environment variable (``config_env`` in ``agent.yaml``,
   for example ``POLDER_FILESYSTEM_CONFIG``);
2. with ``POLDER_DATA_DIR`` set, ``<data>/config/agents/<id>/config.yaml``;
3. ``agents/<id>/config.yaml``;
4. ``agents/<id>/config.example.yaml``.

Relative paths inside a configuration resolve against the directory of the configuration file,
exactly as the agents do; with ``POLDER_DATA_DIR`` set, the state paths the tools ask for (the
database, the media directory) resolve under ``<data>/index/<id>`` as the agents' do
(:func:`polder_sdk.paths.relocate`). When ``POLDER_PROFILE`` is set, the profile's overlay for
the agent is applied, so a tool sees the same paths the running agent sees.

A folder the gateway would skip is skipped here too (:func:`manifest_problem`), with the reason:
on Windows that includes a folder OneDrive or another cloud-sync program manages, which is a
reparse point like a link, and a folder that cannot be inspected. :func:`admit_agents` adds
the gateway's other rules for an agent that is not a built-in one (contract, capabilities,
port, ``default_enabled``, ``auth.token_env``, a unique ``display_name``): run-all starts only
the agents it admits. :func:`agent_enabled` applies the gateway's rule for such an agent: it
runs only with ``agents.<id>.enabled: true`` in ``polder.yaml``.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MANIFEST_NAME = "agent.yaml"
LOCAL_CONFIG_NAME = "config.yaml"
EXAMPLE_CONFIG_NAME = "config.example.yaml"

# The gateway (apps/api/src/config/agent-manifests.ts) skips a manifest that breaks these id
# rules, so the tools skip it too: a dev tool such as config-snapshot, checkpoint-dbs, or
# media-stats never reports on an agent the gateway would not query, and run-all does not start
# one (its `agent:` services). Keep them equal to RESERVED_AGENT_IDS, MANIFEST_ID_PATTERN,
# MAX_AGENT_ID_LENGTH, MAX_MANIFEST_BYTES and BUILTIN_AGENT_IDS there
# (tools/tests/test_agent_discovery.py pins it). `polder doctor` keeps a copy of its own.
RESERVED_AGENT_IDS: tuple[str, ...] = (
    "project",
    "incognito",
    "conversation",
    "prj",
    "inc",
    "cnv",
    "gateway",
    "fusion",
    "fatal",
    "manifests",
    "constructor",
)
AGENT_ID_PATTERN = r"[a-z][a-z0-9-]*"
MAX_AGENT_ID_LENGTH = 40
MAX_MANIFEST_BYTES = 64 * 1024
#: The agents that ship with Polder: the only ids whose manifest ``default_enabled`` counts.
BUILTIN_AGENT_IDS: tuple[str, ...] = ("confluence", "jira", "filesystem")

# The other rules parseAgentManifest and discoverAgentManifests hold a manifest that is not a
# built-in agent's to (admission_problem, admit_agents). Keep them equal to
# SUPPORTED_CONTRACT_MAJOR, RESERVED_DISPLAY_NAMES, MAX_DISPLAY_NAME_LENGTH and
# PLATFORM_TOKEN_ENVS there; tools/tests/fixtures/agent-manifests/cases.yaml runs the same
# manifests through both.
SUPPORTED_CONTRACT_MAJOR = 1
RESERVED_DISPLAY_NAMES: tuple[str, ...] = (
    "Confluence",
    "Jira",
    "Files",
    "Bestanden",
    "Project",
    "Incognito files",
    "Incognitobestanden",
    "This chat",
    "Dit gesprek",
)
MAX_DISPLAY_NAME_LENGTH = 60
PLATFORM_TOKEN_ENVS: tuple[str, ...] = (
    "POLDER_ADMIN_TOKEN",
    "POLDER_CONTROL_TOKEN",
    "POLDER_DOCUMENT_TOOLS_TOKEN",
)
#: Control, format (bidi, zero-width) and line or paragraph separator characters.
_UNSAFE_DISPLAY_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_CONTRACT = re.compile(r"([0-9]+)\.[0-9]+", re.ASCII)

# Windows file attributes and reparse tags (winnt.h). Node, and so the gateway, reports every
# folder with FILE_ATTRIBUTE_REPARSE_POINT as a link and skips it: a symbolic link and a
# junction, but also a folder that OneDrive or another program built on the Windows cloud files
# API manages (IO_REPARSE_TAG_CLOUD_*, the 0x9000x01A family).
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C
IO_REPARSE_TAG_ONEDRIVE = 0x80000021
IO_REPARSE_TAG_CLOUD = 0x9000001A
IO_REPARSE_TAG_CLOUD_MASK = 0xFFFF0FFF

LINKED_FOLDER_PROBLEM = "the folder is a link, not a plain directory"
#: Why a folder that OneDrive manages is skipped, and what to do. Kept in step with
#: SYNCED_FOLDER_REASON in apps/api/src/config/agent-manifests.ts and the copy in `polder doctor`.
SYNCED_FOLDER_PROBLEM = (
    "the folder is managed by OneDrive or another cloud-sync program (a Windows reparse point), "
    "and Polder runs agents only from plain folders"
)
SYNCED_FOLDER_FIX = (
    "Move the Polder folder out of the synced folder (Desktop, Documents and OneDrive are often "
    "synced), for example to a Polder folder directly in your user folder "
    "(%USERPROFILE%\\Polder), and start Polder from there"
)

#: Spellings of a boolean in an environment override, as the gateway parses them
#: (TRUE_WORDS and FALSE_WORDS in apps/api/src/config/configuration.ts).
TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
FALSE_WORDS = frozenset({"0", "false", "no", "off"})


class _ManifestLoader(yaml.SafeLoader):
    """``SafeLoader`` that reads a file as the gateway's js-yaml does (its core schema).

    PyYAML follows YAML 1.1: it turns an unquoted ``yes``, ``no``, ``on``, or ``off`` into a
    bool, ``2024-01-01`` into a date, ``017`` into the octal 15, and keeps ``7.1e3`` a string.
    js-yaml's core schema (YAML 1.2) keeps the first two strings and reads 17 and 7100. Here the
    booleans, integers and floats are the core ones and there are no timestamps, so ``id: on``
    is the id ``on`` and ``port: 017`` the port 17 for both readers. Like js-yaml with the
    gateway's options, a mapping with the same key twice and a file with more than
    MAX_ALIASES aliases do not load.
    """

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            self._alias_count = getattr(self, "_alias_count", 0) + 1
            if self._alias_count > MAX_ALIASES:
                mark = self.peek_event().start_mark  # type: ignore[no-untyped-call]
                raise yaml.composer.ComposerError(
                    None, None, f"more than {MAX_ALIASES} aliases", mark
                )
        return super().compose_node(parent, index)

    def compose_mapping_node(self, anchor: Any) -> Any:
        node = super().compose_mapping_node(anchor)
        seen: set[str] = set()
        for key_node, _value in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.tag == _MERGE_TAG:
                continue  # a merged key may be overridden, as in js-yaml
            key = _key_text(self.yaml_constructors[key_node.tag](self, key_node))
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, "duplicated mapping key", key_node.start_mark
                )
            seen.add(key)
        return node


#: js-yaml's `maxAliases` in the gateway (MAX_ALIASES in agent-manifests.ts).
MAX_ALIASES = 20
_BOOL_TAG = "tag:yaml.org,2002:bool"
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_MERGE_TAG = "tag:yaml.org,2002:merge"
_YAML_1_1_ONLY = {
    _BOOL_TAG,
    _INT_TAG,
    _FLOAT_TAG,
    "tag:yaml.org,2002:timestamp",
    "tag:yaml.org,2002:value",
}
_ManifestLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag not in _YAML_1_1_ONLY]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
# The core schema's patterns, as js-yaml writes them (int before float: "7" is an int).
_ManifestLoader.add_implicit_resolver(
    _BOOL_TAG, re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)
_ManifestLoader.add_implicit_resolver(
    _INT_TAG, re.compile(r"^(?:0o[0-7]+|0x[0-9a-fA-F]+|[-+]?[0-9]+)$"), list("-+0123456789")
)
_ManifestLoader.add_implicit_resolver(
    _FLOAT_TAG,
    re.compile(
        r"^(?:[-+]?[0-9]+(?:\.[0-9]*)?(?:[eE][-+]?[0-9]+)?|[-+]?\.[0-9]+(?:[eE][-+]?[0-9]+)?"
        r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
    ),
    list("-+.0123456789"),
)
_CORE_INT = re.compile(r"([-+]?)(?:0b([01]+)|0o([0-7]+)|0x([0-9a-fA-F]+)|([0-9]+))", re.ASCII)


def _construct_core_int(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int:
    """A core-schema integer: decimal (leading zeros allowed), ``0o`` octal, ``0x`` hex."""
    text = str(loader.construct_scalar(node))
    match = _CORE_INT.fullmatch(text)
    if match is None:
        raise yaml.constructor.ConstructorError(
            None, None, "not an integer of the core schema", node.start_mark
        )
    sign, binary, octal, hexadecimal, decimal = match.groups()
    value = (
        int(binary, 2)
        if binary
        else int(octal, 8)
        if octal
        else int(hexadecimal, 16)
        if hexadecimal
        else int(decimal, 10)
    )
    return -value if sign == "-" else value


_ManifestLoader.add_constructor(_INT_TAG, _construct_core_int)


def _key_text(key: object) -> str:
    """A mapping key as js-yaml compares keys: as the text of a JavaScript property name."""
    if isinstance(key, bool):
        return "true" if key else "false"
    if key is None:
        return "null"
    if isinstance(key, float) and key.is_integer():
        return str(int(key))
    return str(key)


@dataclass
class AgentConfig:
    """The effective configuration of one agent, with where it came from."""

    agent: str
    data: dict[str, Any] = field(default_factory=dict)
    path: Path | None = None
    problem: str = ""

    @property
    def base_dir(self) -> Path | None:
        """Directory that relative paths in the configuration resolve against."""
        return self.path.parent if self.path else None


def default_root() -> Path:
    """Project root: ``POLDER_ROOT``, or the nearest ancestor of the working directory."""
    from polder_sdk.profile import project_root

    return project_root()


def _has_manifest(entry: Path) -> bool:
    """A directory with something named ``agent.yaml`` in it, whatever that something is.

    Mirrors the gateway: no manifest means the folder is not an agent (and not a finding);
    a manifest that is not a regular file or is too large is one.
    """
    try:
        if not entry.is_dir():
            return False
        (entry / MANIFEST_NAME).lstat()
    except OSError:
        return False
    return True


def reparse_tag(folder: Path) -> int | None:
    """The reparse tag of ``folder`` as its parent lists it; None when it is no reparse point.

    Windows only (None elsewhere). Read from the directory listing (``os.scandir``), as Node's
    ``readdir`` does, so a reparse point is seen whatever kind it is: ``os.lstat`` follows one
    that is not a name surrogate, such as a OneDrive folder.
    """
    if os.name != "nt":
        return None
    wanted = os.path.normcase(folder.name)
    # An OSError propagates: folder_problem() treats a folder it cannot inspect as a problem.
    with os.scandir(folder.parent) as entries:
        for entry in entries:
            if os.path.normcase(entry.name) != wanted:
                continue
            info = entry.stat(follow_symlinks=False)
            if getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                return int(getattr(info, "st_reparse_tag", 0))
            return None
    return None


def reparse_problem(tag: int) -> str:
    """Why a folder with reparse tag ``tag`` is skipped, and for a synced folder what to do."""
    if tag in (IO_REPARSE_TAG_SYMLINK, IO_REPARSE_TAG_MOUNT_POINT):
        return LINKED_FOLDER_PROBLEM
    if tag == IO_REPARSE_TAG_ONEDRIVE or (tag & IO_REPARSE_TAG_CLOUD_MASK) == IO_REPARSE_TAG_CLOUD:
        return f"{SYNCED_FOLDER_PROBLEM}. {SYNCED_FOLDER_FIX}"
    return f"the folder is a Windows reparse point (tag 0x{tag:08X}), not a plain directory"


def folder_problem(agent_dir: Path) -> str:
    """Why the gateway skips the folder ``agent_dir`` itself; empty for a plain directory.

    Fails closed: a folder whose reparse point cannot be read is skipped too.
    """
    try:
        tag = reparse_tag(agent_dir)
    except OSError as exc:
        return f"the folder cannot be inspected ({type(exc).__name__}), so it is not run"
    if tag is not None:
        return reparse_problem(tag)
    if agent_dir.is_symlink() or os.path.isjunction(agent_dir):
        return LINKED_FOLDER_PROBLEM
    return ""


def _read_manifest(agent_dir: Path) -> tuple[dict[str, Any] | None, str]:
    """The parsed manifest in ``agent_dir`` and "", or None and why the gateway skips it."""
    problem = folder_problem(agent_dir)
    if problem:
        return None, problem
    path = agent_dir / MANIFEST_NAME
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None, f"{MANIFEST_NAME} is not a regular file"
        if info.st_size > MAX_MANIFEST_BYTES:
            return None, f"{MANIFEST_NAME} is larger than {MAX_MANIFEST_BYTES} bytes"
        with path.open("rb") as handle:
            data = handle.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            return None, f"{MANIFEST_NAME} is larger than {MAX_MANIFEST_BYTES} bytes"
        # As Node's Buffer.toString: a byte that is not UTF-8 becomes U+FFFD, not an error.
        manifest = yaml.load(data.decode("utf-8", errors="replace"), Loader=_ManifestLoader)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        return None, f"{MANIFEST_NAME} cannot be read ({type(exc).__name__})"
    if not isinstance(manifest, dict):
        return None, f"{MANIFEST_NAME} must contain a mapping at the top level"
    problem = _id_problem(manifest, agent_dir.name)
    return (None, problem) if problem else (manifest, "")


def read_manifest(agent_dir: Path) -> dict[str, Any] | None:
    """The manifest in ``agent_dir`` when the gateway would admit its folder and id, else None."""
    return _read_manifest(agent_dir)[0]


def manifest_problem(agent_dir: Path) -> str:
    """Why the gateway would skip the manifest in ``agent_dir``; empty when its id is fine.

    Mirrors the gateway's skips: a linked folder (a symlink, a Windows junction, or on Windows
    any other reparse point, such as a folder OneDrive manages), a manifest that is not a
    regular file or is larger than ``MAX_MANIFEST_BYTES``, one that cannot be parsed, and an id
    that is not a string, breaks the id pattern or the length limit, is reserved, or differs
    from the folder name. The other manifest fields (contract, capabilities, port) are the
    gateway's to validate.
    """
    return _read_manifest(agent_dir)[1]


def is_agent_id(name: str) -> bool:
    """Whether ``name`` is a valid agent id: the pattern, the length limit, and not reserved."""
    return (
        re.fullmatch(AGENT_ID_PATTERN, name) is not None
        and len(name) <= MAX_AGENT_ID_LENGTH
        and name not in RESERVED_AGENT_IDS
    )


def _id_problem(manifest: dict[str, Any], folder: str) -> str:
    """Why the manifest's ``id`` breaks the gateway's id rules for ``folder``; empty when fine."""
    agent_id = manifest.get("id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return "id must be a non-empty string"
    if not re.fullmatch(AGENT_ID_PATTERN, agent_id):
        return f"id must match {AGENT_ID_PATTERN}"
    if len(agent_id) > MAX_AGENT_ID_LENGTH:
        return f"id must be at most {MAX_AGENT_ID_LENGTH} characters"
    if agent_id in RESERVED_AGENT_IDS:
        return f'id "{agent_id}" is reserved ({", ".join(RESERVED_AGENT_IDS)})'
    if agent_id != folder:
        return f'id must equal the directory name "{folder}"'
    return ""


def inspect_agents(root: Path) -> tuple[list[str], dict[str, str]]:
    """The valid agent ids and the skipped folders (name to reason) under ``<root>/agents``.

    Quiet: :func:`discover_agents` is the variant that warns about each skipped folder.
    """
    agents_dir = root / "agents"
    found: list[str] = []
    skipped: dict[str, str] = {}
    try:
        entries = sorted(agents_dir.iterdir(), key=lambda e: e.name)
    except OSError:
        return found, skipped
    for entry in entries:
        if not _has_manifest(entry):
            continue
        problem = manifest_problem(entry)
        if problem:
            skipped[entry.name] = problem
        else:
            found.append(entry.name)
    return found, skipped


def skipped_agents(root: Path) -> dict[str, str]:
    """Folders under ``<root>/agents`` with an ``agent.yaml`` the gateway would skip, with why."""
    return inspect_agents(root)[1]


def discover_agents(root: Path) -> list[str]:
    """Ids of the agents under ``<root>/agents`` (folders with a valid ``agent.yaml``), sorted.

    A folder whose manifest the gateway would skip (:func:`manifest_problem`) is left out with
    a warning.
    """
    found, skipped = inspect_agents(root)
    for name, problem in skipped.items():
        warn(f"skipping agents/{name}/{MANIFEST_NAME}: {problem}")
    return found


def env_id(agent_id: str) -> str:
    """An agent id as an environment variable segment: upper case, hyphens as underscores."""
    return agent_id.upper().replace("-", "_")


def _required_string(manifest: Mapping[str, Any], key: str) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Refused(f"{key} must be a non-empty string")
    return value


class _Refused(ValueError):
    """A manifest breaks one of the gateway's rules (internal: returned as text)."""


def display_name_key(name: str) -> str:
    """A display name as the gateway compares names: trimmed, ignoring case."""
    return name.strip().lower()


def token_env_allowed(agent_id: str, name: str) -> bool:
    """Whether the manifest of ``agent_id``, not a built-in agent, may name the variable ``name``.

    The gateway's tokenEnvAllowed: ``POLDER_<ID>_..._TOKEN`` in the agent's own namespace, no
    token of the platform, and nothing in a built-in agent's namespace.
    """
    pattern = rf"POLDER_{re.escape(env_id(agent_id))}_[A-Z0-9_]*TOKEN"
    return (
        re.fullmatch(pattern, name, re.ASCII) is not None
        and name not in PLATFORM_TOKEN_ENVS
        and not any(name.startswith(f"POLDER_{env_id(b)}_") for b in BUILTIN_AGENT_IDS)
    )


def manifest_port(manifest: Mapping[str, Any]) -> int | None:
    """The manifest's ``port`` as the gateway reads it (an integral number 1-65535), or None."""
    port = manifest.get("port")
    if isinstance(port, bool) or not isinstance(port, (int, float)):
        return None
    if isinstance(port, float) and not port.is_integer():
        return None
    return int(port) if 1 <= port <= 65535 else None


def _check_fields(manifest: Mapping[str, Any], agent_id: str) -> None:
    """parseAgentManifest's rules after the id, for a manifest that is not a built-in agent's."""
    display_name = _required_string(manifest, "display_name")
    if len(display_name) > MAX_DISPLAY_NAME_LENGTH:
        raise _Refused(f"display_name must be at most {MAX_DISPLAY_NAME_LENGTH} characters")
    if any(unicodedata.category(char) in _UNSAFE_DISPLAY_CATEGORIES for char in display_name):
        raise _Refused(
            "display_name must not contain control, bidi or other invisible formatting characters"
        )
    if any(display_name_key(n) == display_name_key(display_name) for n in RESERVED_DISPLAY_NAMES):
        raise _Refused(
            "display_name must differ from the names of the built-in sources "
            f"({', '.join(RESERVED_DISPLAY_NAMES)}), ignoring case"
        )
    _required_string(manifest, "version")
    contract = manifest.get("contract")
    match = _CONTRACT.fullmatch(contract) if isinstance(contract, str) else None
    if match is None:
        raise _Refused('contract must be a quoted MAJOR.MINOR string such as "1.0"')
    if int(match.group(1)) != SUPPORTED_CONTRACT_MAJOR:
        raise _Refused(
            f"contract major {int(match.group(1))} is not supported "
            f"(this gateway speaks {SUPPORTED_CONTRACT_MAJOR})"
        )
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
        raise _Refused("capabilities must be a list of strings")
    if "search" not in capabilities:
        raise _Refused("capabilities must include search")
    if manifest_port(manifest) is None:
        raise _Refused("port must be an integer between 1 and 65535")
    default_enabled = manifest.get("default_enabled")
    if default_enabled is not None and not isinstance(default_enabled, bool):
        raise _Refused("default_enabled must be true or false")
    auth = manifest.get("auth")
    if auth is None:
        return
    if not isinstance(auth, dict):
        raise _Refused("auth must be a mapping")
    token_env = auth.get("token_env")
    if token_env is not None and (
        not isinstance(token_env, str) or not token_env_allowed(agent_id, token_env)
    ):
        raise _Refused(
            f"auth.token_env must match POLDER_{env_id(agent_id)}_..._TOKEN (the agent's own "
            "namespace) and name no token of the platform or a built-in agent"
        )
    paths = auth.get("paths")
    if paths is not None and (
        not isinstance(paths, list)
        or not all(isinstance(p, str) and p.startswith("/") for p in paths)
    ):
        raise _Refused("auth.paths must be a list of paths that start with /")


def admission_problem(manifest: Mapping[str, Any], agent_id: str) -> str:
    """Why the gateway refuses the manifest of ``agent_id``; empty when it admits it alone.

    For an agent that is not built in, every rule of the gateway's parseAgentManifest after
    the id (which :func:`manifest_problem` checks): ``display_name`` (non-empty, at most
    MAX_DISPLAY_NAME_LENGTH characters, no control or bidi characters, none of
    RESERVED_DISPLAY_NAMES ignoring case), ``version``, a ``contract`` of major
    SUPPORTED_CONTRACT_MAJOR, ``capabilities`` with ``search``, ``port``, a boolean
    ``default_enabled``, and ``auth`` with a ``token_env`` in the agent's own namespace. The
    uniqueness of display names needs the other agents: :func:`admit_agents`. A built-in agent's
    manifest is checked for its folder and id only, here as in the other tools.
    """
    if agent_id in BUILTIN_AGENT_IDS:
        return ""
    try:
        _check_fields(manifest, agent_id)
    except _Refused as exc:
        return str(exc)
    return ""


def registry_order(ids: list[str]) -> list[str]:
    """``ids`` in the gateway's registry order: the built-in ones first, then the others sorted."""
    return [b for b in BUILTIN_AGENT_IDS if b in ids] + sorted(
        {i for i in ids if i not in BUILTIN_AGENT_IDS}
    )


def admit_agents(root: Path) -> tuple[list[str], dict[str, str]]:
    """The agents the gateway admits under ``<root>/agents``, and the skipped ones with why.

    The admitted ids come in registry order (:func:`registry_order`). On top of
    :func:`inspect_agents`, an agent that is not built in must pass :func:`admission_problem`,
    and its ``display_name`` must differ, ignoring case, from that of every admitted agent
    before it in registry order (discoverAgentManifests). Quiet, like inspect_agents.
    """
    found, skipped = inspect_agents(root)
    manifests: dict[str, dict[str, Any]] = {}
    for agent_id in found:
        manifest, problem = _read_manifest(root / "agents" / agent_id)
        if manifest is not None:
            problem = admission_problem(manifest, agent_id)
        if manifest is None or problem:
            skipped[agent_id] = problem or f"{MANIFEST_NAME} cannot be read"
        else:
            manifests[agent_id] = manifest
    admitted: list[str] = []
    names: dict[str, str] = {}
    for agent_id in registry_order(list(manifests)):
        name = manifests[agent_id].get("display_name")
        key = display_name_key(name) if isinstance(name, str) else None
        taken = names.get(key) if key is not None else None
        if taken is not None and agent_id not in BUILTIN_AGENT_IDS:
            skipped[agent_id] = (
                f"display_name must differ from the display name of the {taken} agent, "
                "ignoring case"
            )
            continue
        if key is not None and taken is None:
            names[key] = agent_id
        admitted.append(agent_id)
    return admitted, skipped


def enabled_override_name(agent_id: str) -> str:
    """The gateway's environment override of ``agents.<id>.enabled``: hyphens become ``_``."""
    return f"POLDER_AGENTS_{env_id(agent_id)}_ENABLED"


def read_agents_section(config_path: Path | None) -> tuple[dict[str, Any], str]:
    """The ``agents`` mapping of ``polder.yaml`` at ``config_path``, and a problem text.

    Read with the YAML 1.2 booleans, as the gateway reads the file. An absent file or section is
    ``{}`` without a problem; an unreadable file or a section that is no mapping is ``{}`` with
    one. Only ``enabled`` is used, so no ``${VAR}`` reference is resolved here.
    """
    if config_path is None:
        return {}, ""
    try:
        raw = yaml.load(config_path.read_text(encoding="utf-8"), Loader=_ManifestLoader)
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
        return {}, f"cannot read {config_path} ({type(exc).__name__})"
    if raw is not None and not isinstance(raw, dict):
        return {}, f"{config_path} must contain a mapping at the top level"
    section = raw.get("agents") if isinstance(raw, dict) else None
    if section is None:
        return {}, ""
    if not isinstance(section, dict):
        return {}, f"agents in {config_path} must be a mapping"
    return section, ""


def agent_enabled(
    agent_id: str,
    agents: Mapping[str, Any],
    environ: Mapping[str, str],
    config_problem: str = "",
) -> tuple[bool, str]:
    """Whether an agent that is not a built-in one is enabled, and if not, why not.

    The gateway's rule (ADR 0025, "Which agents are queried"): only an explicit
    ``agents.<id>.enabled: true`` enables it, in ``polder.yaml`` (``agents``) or as
    ``POLDER_AGENTS_<ID>_ENABLED`` (which wins). ``default_enabled`` in its manifest does not
    count, and neither does a block without ``enabled``. Anything the gateway would refuse to
    boot with counts as off, and so fails closed: a value that is not a boolean, an override of
    only whitespace, and a ``polder.yaml`` that cannot be read (``config_problem``, from
    :func:`read_agents_section`), whatever the override says.
    """
    env_name = enabled_override_name(agent_id)
    if config_problem:
        return False, f"{config_problem}; agents that are not built in stay off"
    how = f"set agents.{agent_id}.enabled: true in polder.yaml (or {env_name}=true) to enable it"
    raw_override = str(environ.get(env_name, ""))
    override = raw_override.strip().lower()
    # The gateway counts only an empty variable as unset; whitespace fails its boolean parse.
    if raw_override:
        if override in TRUE_WORDS:
            return True, ""
        if override in FALSE_WORDS:
            return False, f"{env_name} turns it off"
        return False, f"{env_name} must be true or false"
    block = agents.get(agent_id)
    value = block.get("enabled") if isinstance(block, dict) else None
    if isinstance(value, str) and "${" in value:
        from polder_sdk.env import resolve_env_refs

        try:
            value = str(resolve_env_refs(value, environ)).strip().lower()
        except ValueError:
            return False, f"agents.{agent_id}.enabled names an unset environment variable"
        value = True if value in TRUE_WORDS else False if value in FALSE_WORDS else value
    if value is True:
        return True, ""
    if value is False:
        return False, f"polder.yaml sets agents.{agent_id}.enabled: false"
    if value is None:
        return False, f"it is not a built-in agent; {how}"
    return False, f"agents.{agent_id}.enabled must be true or false; {how}"


def select_agents(
    parser: argparse.ArgumentParser, root: Path, requested: str, available: list[str] | None = None
) -> list[str]:
    """Turn a comma-separated ``--agents`` value into a list of known agent ids.

    An empty value selects every discovered agent. Unknown ids end the run with a usage error.
    The result keeps the discovery order, whatever order the user typed.
    """
    available = discover_agents(root) if available is None else available
    wanted = [name.strip() for name in requested.split(",") if name.strip()]
    unknown = [name for name in wanted if name not in available]
    if unknown:
        parser.error(
            f"unknown agent(s): {', '.join(unknown)} "
            f"(available under {root / 'agents'}: {', '.join(available) or 'none'})"
        )
    return [name for name in available if not wanted or name in wanted]


def _config_env_name(agent_dir: Path, agent: str) -> str:
    """Name of the agent's config environment variable (manifest first, then the convention)."""
    try:
        manifest = yaml.safe_load((agent_dir / MANIFEST_NAME).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        manifest = {}
    declared = manifest.get("config_env") if isinstance(manifest, dict) else None
    if declared:
        return str(declared)
    return f"POLDER_{agent.upper().replace('-', '_')}_CONFIG"


def resolve_config_path(root: Path, agent: str) -> Path | None:
    """Pick the agent's configuration file by the documented load order; None if none exists."""
    agent_dir = root / "agents" / agent
    from_env = os.environ.get(_config_env_name(agent_dir, agent), "").strip()
    if from_env:
        return Path(from_env)
    from polder_sdk.paths import agent_config_file

    in_data_dir = agent_config_file(agent)
    if in_data_dir is not None and in_data_dir.is_file():
        return in_data_dir
    for name in (LOCAL_CONFIG_NAME, EXAMPLE_CONFIG_NAME):
        candidate = agent_dir / name
        if candidate.is_file():
            return candidate
    return None


def load_agent_config(root: Path, agent: str, *, profile: Any = None) -> AgentConfig:
    """Load the effective configuration of ``agent``.

    ``profile`` is an already loaded ``polder_sdk.profile.Profile``; when None, the profile
    named by ``POLDER_PROFILE`` (if any) is applied.

    Never raises: an unreadable configuration yields an empty ``data`` and a ``problem`` text,
    so a tool can report it and move on to the next agent. Environment variables inside the
    configuration are not resolved: the tools only need paths and plain numbers.
    """
    path = resolve_config_path(root, agent)
    result = AgentConfig(agent=agent, path=path)
    if path is None:
        result.problem = f"no {LOCAL_CONFIG_NAME} or {EXAMPLE_CONFIG_NAME} in agents/{agent}"
        return result
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        result.problem = f"cannot read {path}: {exc}"
        return result
    if not isinstance(raw, dict):
        result.problem = f"{path}: the top level must be a mapping"
        return result

    from polder_sdk.profile import ProfileError, apply_overlay

    try:
        merged = apply_overlay(raw, agent, profile=profile)
    except ProfileError as exc:
        result.problem = f"profile overlay failed: {exc}"
        return result
    result.data = merged if isinstance(merged, dict) else raw
    return result


def configured_path(config: AgentConfig, section: str, key: str) -> Path | None:
    """A state path such as ``storage.database_path``, resolved as the agent resolves it.

    Against the config directory in a checkout; under ``<data>/index/<agent>`` with
    ``POLDER_DATA_DIR`` set. Returns None when the configuration does not set it.
    """
    from polder_sdk.paths import agent_index_dir, relocate

    section_data = config.data.get(section)
    value = section_data.get(key) if isinstance(section_data, dict) else None
    if not value or config.base_dir is None:
        return None
    path = Path(str(value)).expanduser()
    if path.is_absolute():
        return path
    target = agent_index_dir(config.agent)
    return Path(relocate(str(path), checkout_base=config.base_dir, target=target, folder="data"))


def warn(message: str) -> None:
    """Print a diagnostic to stderr."""
    print(message, file=sys.stderr)
