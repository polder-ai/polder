"""The uv workspace lists every in-repo agent, and only folders that are Python packages.

The root ``pyproject.toml`` names the agents one by one instead of ``agents/*``: a folder with only
an ``agent.yaml`` (a third-party agent installed elsewhere) would otherwise make every ``uv``
command fail. This test keeps that list in step with the folders, so a new agent is never picked
up by pytest and mypy without being installed.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _members() -> list[str]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        data = tomllib.load(handle)
    members = data["tool"]["uv"]["workspace"]["members"]
    assert isinstance(members, list)
    return [str(member) for member in members]


def test_the_workspace_names_the_agents_without_a_glob() -> None:
    assert "agents/*" not in _members()


def test_every_agent_package_is_a_workspace_member() -> None:
    packages = {
        f"agents/{folder.name}"
        for folder in (ROOT / "agents").iterdir()
        if (folder / "pyproject.toml").is_file()
    }
    listed = {member for member in _members() if member.startswith("agents/")}
    assert packages <= listed, f"add to [tool.uv.workspace].members: {sorted(packages - listed)}"


def test_every_agent_member_is_a_python_package() -> None:
    for member in _members():
        if member.startswith("agents/"):
            assert (ROOT / member / "pyproject.toml").is_file(), f"{member} has no pyproject.toml"
