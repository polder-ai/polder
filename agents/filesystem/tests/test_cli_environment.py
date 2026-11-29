"""The command modules prepare the environment in main(), never at import (#103).

At import, a lowercase ``no_proxy=*`` leaked into the whole pytest session on macOS and
overrode a configured ``NO_PROXY``/``HTTPS_PROXY`` in the agent processes. Now importing a
command module leaves ``os.environ`` alone, and ``main()`` sets ``no_proxy=*`` only when the
environment names no proxy at all.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import textwrap
import urllib.request  # before sys.platform is faked: on import it picks the macOS helpers
from pathlib import Path
from types import ModuleType

import pytest

from polder_agent_filesystem.cli import project_ingest, rebuild_index

PACKAGE = "polder_agent_filesystem"
# Not run_server: it has no fork-safety prelude, and sets only TOKENIZERS_PARALLELISM and
# HF_HUB_OFFLINE at import.
MODULES = [rebuild_index, project_ingest]
# Every variable a command's _prepare_environment() may set.
PREPARED = (
    "OBJC_DISABLE_INITIALIZE_FORK_SAFETY",
    "LOKY_MAX_CPU_COUNT",
    "TOKENIZERS_PARALLELISM",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "OMP_THREAD_LIMIT",
    "HF_HUB_OFFLINE",
)
PROXY = "http://proxy.example.test:3128"

_CHILD = textwrap.dedent("""
    import importlib, json, os, sys

    importlib.import_module(sys.argv[1])
    before = dict(os.environ)
    importlib.import_module(sys.argv[2])
    after = dict(os.environ)
    changed = {
        name: [before.get(name), after.get(name)]
        for name in sorted(set(before) | set(after))
        if before.get(name) != after.get(name)
    }
    print(json.dumps(changed))
""")


def _without_proxies(env: dict[str, str]) -> None:
    for name in [name for name in env if name.lower().endswith("_proxy")]:
        del env[name]


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_importing_a_command_module_leaves_the_environment_alone(
    module: ModuleType, tmp_path: Path
) -> None:
    # A copy, not an empty environment: Windows needs SYSTEMROOT to start Python.
    env = dict(os.environ)
    _without_proxies(env)
    for name in PREPARED:
        env.pop(name, None)

    result = subprocess.run(
        [sys.executable, "-c", _CHILD, PACKAGE, module.__name__],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    assert json.loads(result.stdout) == {}


@pytest.fixture
def macos(monkeypatch: pytest.MonkeyPatch, private_environ: dict[str, str]) -> list[str]:
    """Pretend to be macOS in a private environment without proxies; record start methods."""
    _without_proxies(private_environ)
    private_environ.pop("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", None)
    monkeypatch.setattr(sys, "platform", "darwin")
    methods: list[str] = []
    # The pytest process keeps its own start method.
    monkeypatch.setattr(
        multiprocessing, "set_start_method", lambda method, *a, **k: methods.append(method)
    )
    return methods


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_on_macos_a_configured_proxy_stays_in_effect(
    module: ModuleType, macos: list[str], private_environ: dict[str, str]
) -> None:
    private_environ["HTTPS_PROXY"] = PROXY

    module._prepare_environment()

    assert private_environ["HTTPS_PROXY"] == PROXY
    assert "no_proxy" not in private_environ
    assert urllib.request.getproxies_environment() == {"https": PROXY}
    assert private_environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] == "YES"
    assert macos == ["spawn"]


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_on_macos_without_a_proxy_no_proxy_keeps_the_system_lookup_out(
    module: ModuleType, macos: list[str], private_environ: dict[str, str]
) -> None:
    module._prepare_environment()

    assert private_environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] == "YES"
    assert private_environ["no_proxy"] == "*"
    assert macos == ["spawn"]
