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
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MANIFEST_NAME = "agent.yaml"
LOCAL_CONFIG_NAME = "config.yaml"
EXAMPLE_CONFIG_NAME = "config.example.yaml"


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


def discover_agents(root: Path) -> list[str]:
    """Ids of all agents under ``<root>/agents`` (directories with an ``agent.yaml``), sorted."""
    agents_dir = root / "agents"
    if not agents_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in agents_dir.iterdir()
        if entry.is_dir() and (entry / MANIFEST_NAME).is_file()
    )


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
