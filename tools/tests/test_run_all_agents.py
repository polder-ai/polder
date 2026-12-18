"""run-all and the agent manifests (ADR 0025, #281).

- The shipped entries of the built-in agents name their agent (`agent:`) and agree with its
  manifest, and applying the manifests leaves them as they are.
- A service whose agent folder or manifest the gateway would skip is skipped by run-all too, with
  the reason: a folder OneDrive manages says to move the installation.
- An agent that is not built in and has no entry gets one from its manifest, and starts only with
  `agents.<id>.enabled: true` (polder.yaml or POLDER_AGENTS_<ID>_ENABLED), the gateway's rule.

Offline; every installation is written into tmp_path.

    uv run pytest tools/tests/test_run_all_agents.py -q
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent


def _load_run_all():
    # The file name has a hyphen, so a plain import cannot reach it. Reuse the module another
    # test file loaded: run-all keeps module state (the active profile) on it.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()
import agent_discovery  # noqa: E402 - on sys.path once run-all is loaded

BUILTIN_SERVICES = {
    "filesystem": "filesystem-agent",
    "confluence": "confluence-agent",
    "jira": "jira-agent",
}
SKIP = run_all.MANIFEST_SKIP


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in ("POLDER_DATA_DIR", "POLDER_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith("POLDER_AGENTS_"):
            monkeypatch.delenv(name, raising=False)
    # No polder.yaml unless a test writes one.
    monkeypatch.setattr(run_all, "platform_config_path", lambda: None)


def _polder_yaml(monkeypatch, tmp_path: Path, text: str) -> None:
    path = tmp_path / "polder.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(run_all, "platform_config_path", lambda: path)


def _agent(root: Path, agent_id: str, text: str) -> Path:
    folder = root / "agents" / agent_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "agent.yaml").write_bytes(text.encode("utf-8"))
    return folder


WIKI = (
    "id: team-wiki\nport: 7310\ndisplay_name: Team wiki\nversion: 0.1.0\ncontract: '1.0'\n"
    "capabilities: [search]\nconfig_env: POLDER_TEAM_WIKI_CONFIG\n"
    "entrypoints:\n  server: polder_agent_team_wiki.cli.run_server:main\n"
)
TARGET = "polder_agent_team_wiki.cli.run_server:main"


def _inventory() -> dict[str, dict[str, Any]]:
    return {
        "filesystem-agent": {
            "enabled": True,
            "agent": "filesystem",
            "type": "uv",
            "command": "polder-filesystem-server",
            "port": 7777,
            "requires_config": "agents/filesystem/config.yaml",
        },
        "fusion": {"enabled": True, "type": "uv", "command": "polder-fusion", "port": 8001},
        "api": {"enabled": True, "type": "pnpm", "port": 3000, "gateway": True},
    }


@pytest.fixture
def root(tmp_path) -> Path:
    root = tmp_path / "install"
    _agent(root, "filesystem", "id: filesystem\nport: 7777\n")
    return root


@pytest.fixture
def scripts(monkeypatch) -> dict[str, str]:
    """Installed console scripts by target, in place of the workspace venv's package metadata."""
    installed = {TARGET: "polder-team-wiki-server"}

    def lookup(target: str, site_dirs: list[Path]) -> tuple[str | None, str]:
        name = installed.get(target)
        return name, "" if name else f"no console script installed in the venv runs {target}"

    monkeypatch.setattr(run_all, "agent_console_script", lookup)
    return installed


# --- the shipped inventory -------------------------------------------------------------------


def test_shipped_entries_agree_with_the_manifests() -> None:
    services = run_all.load_services(run_all.DEFAULT_CONFIG)
    for agent_id, name in BUILTIN_SERVICES.items():
        spec = services[name]
        manifest = agent_discovery.read_manifest(REPO_ROOT / "agents" / agent_id)
        assert manifest is not None, agent_id
        assert spec["agent"] == agent_id
        assert spec["type"] == "uv"
        assert spec["port"] == manifest["port"]
        assert spec["config_env"] == manifest["config_env"]
        assert spec["requires_config"] == f"agents/{agent_id}/config.yaml"
        project = tomllib.loads(
            (REPO_ROOT / "agents" / agent_id / "pyproject.toml").read_text(encoding="utf-8")
        )
        script_target = project["project"]["scripts"][spec["command"]]
        assert script_target == manifest["entrypoints"]["server"]


def test_applying_the_manifests_leaves_the_shipped_inventory_unchanged(
    tmp_path, monkeypatch
) -> None:
    """Hermetic: the shipped manifests in a root of their own, no polder.yaml, no data dir."""
    root = tmp_path / "install"
    for agent_id in BUILTIN_SERVICES:
        text = (REPO_ROOT / "agents" / agent_id / "agent.yaml").read_text(encoding="utf-8")
        _agent(root, agent_id, text)
    monkeypatch.setattr(run_all, "data_dir", lambda: None)
    shipped = run_all.load_services(run_all.DEFAULT_CONFIG)
    applied = run_all.add_agent_services(
        run_all.load_services(run_all.DEFAULT_CONFIG), root=root, environ={}
    )
    assert applied == shipped


# --- skipped folders and manifests ------------------------------------------------------------


def test_a_onedrive_folder_skips_the_service_and_says_to_move_the_installation(
    root, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(agent_discovery, "reparse_tag", lambda folder: 0x9000701A)
    services = run_all.add_agent_services(_inventory(), root=root)
    reason = services["filesystem-agent"][SKIP]
    assert "OneDrive" in reason
    assert "Move the Polder folder out of the synced folder" in reason

    planned = run_all.plan_services(list(services.items())[:1], detached=False)
    assert planned.runners == []
    assert planned.skip_reasons == {"filesystem-agent": reason}
    printed = capsys.readouterr()
    assert "filesystem-agent skipped: agents/filesystem: the folder is managed by OneDrive" in (
        printed.out + printed.err
    )

    report = run_all.preflight_report(list(services.items())[:1], "", listening=lambda _a: False)
    entry = report["services"][0]
    assert entry["skip_kind"] == "manifest"
    assert entry["agent"] == "filesystem"
    assert entry["skipped"] == reason
    assert entry["prereqs"] == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("id: other\nport: 7777\n", 'directory name "filesystem"'),
        ("id: [unclosed\n", "cannot be read"),
    ],
)
def test_a_manifest_the_gateway_skips_skips_its_service(root, text, expected) -> None:
    _agent(root, "filesystem", text)
    services = run_all.add_agent_services(_inventory(), root=root)
    assert expected in services["filesystem-agent"][SKIP]


def test_a_missing_manifest_skips_its_service(tmp_path) -> None:
    (tmp_path / "agents").mkdir()
    services = run_all.add_agent_services(_inventory(), root=tmp_path)
    assert services["filesystem-agent"][SKIP] == "agents/filesystem/agent.yaml does not exist"


def test_an_agent_value_must_be_an_agent_id(root) -> None:
    inventory = _inventory()
    inventory["filesystem-agent"]["agent"] = "../elsewhere"
    with pytest.raises(ValueError, match="must be an agent id"):
        run_all.add_agent_services(inventory, root=root)


def test_an_entry_without_keys_takes_them_from_the_manifest(root, scripts) -> None:
    _agent(root, "team-wiki", WIKI)
    inventory = {"wiki": {"agent": "team-wiki", "restart": "on-failure"}}
    services = run_all.add_agent_services(
        inventory, root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "true"}
    )
    assert services["wiki"] == {
        "agent": "team-wiki",
        "restart": "on-failure",
        "type": "uv",
        "command": "polder-team-wiki-server",
        "port": 7310,
        "requires_config": "agents/team-wiki/config.yaml",
        "config_env": "POLDER_TEAM_WIKI_CONFIG",
        run_all.SCRIPT_TARGET: TARGET,
    }
    assert "team-wiki-agent" not in services  # its own entry covers it


# --- agents that are not built in ------------------------------------------------------------


def test_an_agent_that_is_not_enabled_is_listed_but_off(root, scripts) -> None:
    _agent(root, "team-wiki", WIKI + "default_enabled: true\n")  # cannot enable itself
    logged: list[str] = []
    services = run_all.add_agent_services(_inventory(), root=root, environ={}, log=logged.append)
    assert services["team-wiki-agent"]["enabled"] is False
    assert run_all.filter_services(services, {"team-wiki-agent"}, set()) == []
    assert logged == [
        "team-wiki-agent not started: it is not a built-in agent; set "
        "agents.team-wiki.enabled: true in polder.yaml (or "
        "POLDER_AGENTS_TEAM_WIKI_ENABLED=true) to enable it"
    ]


def test_an_enabled_agent_gets_a_service_before_the_gateway(
    root, scripts, monkeypatch, tmp_path
) -> None:
    _agent(root, "team-wiki", WIKI)
    _polder_yaml(monkeypatch, tmp_path, "agents:\n  team-wiki:\n    enabled: true\n")
    services = run_all.add_agent_services(_inventory(), root=root, environ={})
    assert list(services) == ["filesystem-agent", "fusion", "team-wiki-agent", "api"]
    assert services["team-wiki-agent"] == {
        "enabled": True,
        "agent": "team-wiki",
        "type": "uv",
        "env": {"HF_HUB_OFFLINE": "1"},
        "restart": "on-failure",
        "command": "polder-team-wiki-server",
        "port": 7310,
        "requires_config": "agents/team-wiki/config.yaml",
        "config_env": "POLDER_TEAM_WIKI_CONFIG",
        run_all.SCRIPT_TARGET: TARGET,
    }


@pytest.mark.parametrize(
    ("yaml_text", "environ", "on"),
    [
        ("agents:\n  team-wiki:\n    topK: 5\n", {}, False),  # a block alone does not enable
        ("agents:\n  team-wiki:\n    enabled: false\n", {}, False),
        ("agents:\n  team-wiki:\n    enabled: yes\n", {}, False),  # YAML 1.2: a string
        ("agents:\n  team-wiki:\n    enabled: true\n", {}, True),
        ("agents:\n  team-wiki:\n    enabled: ${WIKI_ON}\n", {"WIKI_ON": "on"}, True),
        ("agents:\n  team-wiki:\n    enabled: ${WIKI_ON}\n", {}, False),
        ("", {"POLDER_AGENTS_TEAM_WIKI_ENABLED": "yes"}, True),
        ("", {"POLDER_AGENTS_TEAM_WIKI_ENABLED": "maybe"}, False),
        (
            "agents:\n  team-wiki:\n    enabled: true\n",
            {"POLDER_AGENTS_TEAM_WIKI_ENABLED": "0"},
            False,
        ),
    ],
)
def test_the_gateways_enable_rule(
    root, scripts, monkeypatch, tmp_path, yaml_text, environ, on
) -> None:
    _agent(root, "team-wiki", WIKI)
    _polder_yaml(monkeypatch, tmp_path, yaml_text)
    services = run_all.add_agent_services(
        _inventory(), root=root, environ=environ, log=lambda _m: None
    )
    assert services["team-wiki-agent"]["enabled"] is on


def test_an_agent_on_the_port_of_another_service_does_not_start(root, scripts) -> None:
    _agent(root, "team-wiki", WIKI.replace("port: 7310", "port: 8001"))
    services = run_all.add_agent_services(
        _inventory(), root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert "is the port of fusion" in services["team-wiki-agent"][SKIP]


def test_an_agent_without_an_installed_console_script_does_not_start(root, scripts) -> None:
    scripts.clear()
    _agent(root, "team-wiki", WIKI)
    services = run_all.add_agent_services(
        _inventory(), root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert "no console script installed" in services["team-wiki-agent"][SKIP]
    assert "command" not in services["team-wiki-agent"]


def test_a_config_env_outside_the_agents_namespace_is_ignored(root, scripts) -> None:
    _agent(root, "team-wiki", WIKI.replace("POLDER_TEAM_WIKI_CONFIG", "HOME"))
    services = run_all.add_agent_services(
        _inventory(), root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert "config_env" not in services["team-wiki-agent"]


def test_no_agent_that_is_not_built_in_starts_from_the_data_directory(
    tmp_path, scripts, monkeypatch
) -> None:
    root = tmp_path / "data" / "install"
    _agent(root, "filesystem", "id: filesystem\nport: 7777\n")
    _agent(root, "team-wiki", WIKI)
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    services = run_all.add_agent_services(
        _inventory(), root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert "team-wiki-agent" not in services


def test_an_older_inventory_entry_without_agent_still_covers_its_agent(root, scripts) -> None:
    _agent(root, "team-wiki", WIKI)
    inventory = _inventory()
    inventory["wiki"] = {"type": "uv", "command": "x", "requires_config": "agents/team-wiki/c.yaml"}
    services = run_all.add_agent_services(
        inventory, root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert "team-wiki-agent" not in services
    assert SKIP not in services["wiki"]  # untouched: no `agent:`


def test_an_agent_that_the_gateway_would_skip_does_not_start(root, scripts) -> None:
    """Every admission rule of the gateway, not only the id: here a missing version."""
    _agent(root, "team-wiki", WIKI.replace("version: 0.1.0\n", ""))
    services = run_all.add_agent_services(
        _inventory(), root=root, environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": "1"}
    )
    assert services["team-wiki-agent"][SKIP] == (
        "agents/team-wiki: version must be a non-empty string"
    )


def test_the_preflight_names_every_agent_the_gateway_skips(tmp_path) -> None:
    """agents_skipped: `polder doctor` names an off agent's broken manifest too (#281)."""
    root = tmp_path / "install"
    _agent(root, "demo", "id: demo\n")
    _agent(root, "jira", "id: jira\n")  # built in: only its folder and id are checked
    _agent(root, "team-wiki", WIKI)
    skipped = agent_discovery.admit_agents(root)[1]

    report = run_all.preflight_report([], "", agents_skipped=skipped)

    assert report["agents_skipped"] == {"demo": "display_name must be a non-empty string"}
    assert run_all.preflight_report([], "")["agents_skipped"] == {}


def test_main_preflight_reports_the_skipped_agents(tmp_path, monkeypatch, capsys) -> None:
    import json

    root = tmp_path / "install"
    _agent(root, "demo", "id: demo\n")
    config = tmp_path / "inventory.yaml"
    config.write_text("services:\n  probe:\n    type: command\n    argv: [x]\n", encoding="utf-8")
    monkeypatch.setattr(run_all, "REPO_ROOT", root)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    argv = ["run-all.py", "--config", str(config), "--no-env-file", "--preflight"]
    monkeypatch.setattr(sys, "argv", argv)

    assert run_all.main() == 0

    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["agents_skipped"] == {"demo": "display_name must be a non-empty string"}


@pytest.mark.parametrize("override", ["true", "1"])
def test_an_unreadable_polder_yaml_keeps_the_agent_off_whatever_the_override(
    root, scripts, monkeypatch, tmp_path, override
) -> None:
    _agent(root, "team-wiki", WIKI)
    _polder_yaml(monkeypatch, tmp_path, "agents: [unclosed\n")
    services = run_all.add_agent_services(
        _inventory(),
        root=root,
        environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": override},
        log=lambda _m: None,
    )
    assert services["team-wiki-agent"]["enabled"] is False


def test_a_whitespace_override_keeps_the_agent_off(root, scripts, monkeypatch, tmp_path) -> None:
    _agent(root, "team-wiki", WIKI)
    _polder_yaml(monkeypatch, tmp_path, "agents:\n  team-wiki:\n    enabled: true\n")
    services = run_all.add_agent_services(
        _inventory(),
        root=root,
        environ={"POLDER_AGENTS_TEAM_WIKI_ENABLED": " "},
        log=lambda _m: None,
    )
    assert services["team-wiki-agent"]["enabled"] is False


# --- the console script: looked up in the environment that runs it ---------------------------


def _dist(site: Path, name: str, scripts: dict[str, str]) -> None:
    """An installed distribution ``name`` in ``site`` with these console scripts."""
    info = site / f"{name.replace('-', '_')}-0.1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.1.0\n", encoding="utf-8"
    )
    lines = "".join(f"{script} = {target}\n" for script, target in scripts.items())
    (info / "entry_points.txt").write_text(f"[console_scripts]\n{lines}", encoding="utf-8")


def test_the_console_script_comes_from_the_given_environment_only(tmp_path) -> None:
    site = tmp_path / "site-packages"
    _dist(site, "polder-agent-team-wiki", {"polder-team-wiki-server": TARGET})
    assert run_all.agent_console_script(TARGET, [site]) == ("polder-team-wiki-server", "")
    # pytest's own script is installed in the Python running this test, not in `site`.
    name, problem = run_all.agent_console_script("pytest:console_main", [site])
    assert name is None
    assert "no console script installed" in problem


def test_two_scripts_for_one_target_are_refused(tmp_path) -> None:
    site = tmp_path / "site-packages"
    _dist(site, "polder-agent-team-wiki", {"polder-team-wiki-server": TARGET, "wiki-two": TARGET})
    name, problem = run_all.agent_console_script(TARGET, [site])
    assert name is None
    assert "several console scripts run" in problem


def test_a_script_name_another_package_provides_too_is_refused(tmp_path) -> None:
    site = tmp_path / "site-packages"
    _dist(site, "polder-agent-team-wiki", {"polder-team-wiki-server": TARGET})
    _dist(site, "other-package", {"polder-team-wiki-server": "other.module:main"})
    name, problem = run_all.agent_console_script(TARGET, [site])
    assert name is None
    assert "several installed packages provide polder-team-wiki-server" in problem


@pytest.mark.parametrize("script", ["-run", ".hidden", "wiki server", "wiki/../x"])
def test_a_script_name_that_is_no_plain_name_is_refused(tmp_path, script) -> None:
    site = tmp_path / "site-packages"
    _dist(site, "polder-agent-team-wiki", {script: TARGET})
    name, problem = run_all.agent_console_script(TARGET, [site])
    assert name is None
    assert problem


def test_a_checkout_looks_in_the_workspace_venv(tmp_path) -> None:
    if run_all.IS_WINDOWS:
        site = tmp_path / ".venv" / "Lib" / "site-packages"
    else:
        site = tmp_path / ".venv" / "lib" / "python3.12" / "site-packages"
        (tmp_path / ".venv" / "lib" / "python3.11" / "site-packages").mkdir(parents=True)
        (tmp_path / ".venv" / "pyvenv.cfg").write_text(
            "home = /usr/bin\nversion_info = 3.12.7\n", encoding="utf-8"
        )
    site.mkdir(parents=True)
    assert run_all.script_site_dirs(tmp_path) == [site]


def _spec_from_manifest(**extra: Any) -> dict[str, Any]:
    return {
        "type": "uv",
        "agent": "team-wiki",
        "command": "polder-team-wiki-server",
        "port": 7310,
        run_all.SCRIPT_TARGET: TARGET,
        **extra,
    }


def test_a_checkout_runs_the_script_by_its_venv_path_not_uv_run(monkeypatch) -> None:
    monkeypatch.setattr(run_all, "resolve_uv", lambda: pytest.fail("no uv for this agent"))
    resolved = run_all.resolve_command("team-wiki-agent", _spec_from_manifest(args=["--x"]))
    script = run_all.venv_script("polder-team-wiki-server")
    assert script.is_absolute()
    assert resolved.cmd == [str(script), "--x"]


def test_a_bundle_runs_the_script_through_the_runner_with_its_target(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(run_all, "detect_bundle", lambda root: SimpleNamespace(bundle=object()))
    resolved = run_all.resolve_command("team-wiki-agent", _spec_from_manifest())
    assert resolved.cmd[1:] == [
        "-I",
        "-m",
        "polder_sdk.bundle",
        "run",
        "--target",
        TARGET,
        "polder-team-wiki-server",
    ]


def test_a_built_in_agent_still_runs_through_uv_run(monkeypatch) -> None:
    monkeypatch.setattr(run_all, "resolve_uv", lambda: ["uv"])
    spec = run_all.load_services(run_all.DEFAULT_CONFIG)["filesystem-agent"]
    resolved = run_all.resolve_command("filesystem-agent", spec)
    assert resolved.cmd[:4] == ["uv", "run", "--no-sync", "polder-filesystem-server"]
    assert resolved.agent_env == ""
    assert resolved.llama_key_env == run_all.ENV_LLAMA_API_KEY


# --- the environment of an agent that is not built in -----------------------------------------


def test_an_agent_that_is_not_built_in_gets_an_allowlisted_environment(monkeypatch) -> None:
    for name, value in {
        "PATH": "/usr/bin",
        "POLDER_ROOT": "/install",
        "POLDER_DATA_DIR": "/data",
        "POLDER_PROFILE": "cpu-16gb",
        "POLDER_TEAM_WIKI_CONFIG": "/data/wiki.yaml",
        "POLDER_TEAM_WIKI_TOKEN": "wiki-token",
        "LC_ALL": "C.UTF-8",
        "AWS_SECRET_ACCESS_KEY": "cloud",
        "POLDER_SESSION_SECRET": "session",
        "POLDER_FILESYSTEM_PROJECTS_TOKEN": "projects",
        "POLDER_ADMIN_TOKEN": "admin",
        "HF_HOME": "/models/huggingface",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(run_all, "llama_api_key", lambda: pytest.fail("no llama key"))
    resolved = run_all.resolve_command("team-wiki-agent", _spec_from_manifest(env={"X_OWN": "1"}))
    assert resolved.llama_key_env == ""
    env = run_all.child_env(resolved)
    for name in (
        "PATH",
        "POLDER_ROOT",
        "POLDER_DATA_DIR",
        "POLDER_PROFILE",
        "POLDER_TEAM_WIKI_CONFIG",
        "POLDER_TEAM_WIKI_TOKEN",
        "LC_ALL",
        "X_OWN",
        "NO_PROXY",
    ):
        assert name in env, name
    for name in (
        "AWS_SECRET_ACCESS_KEY",
        "POLDER_SESSION_SECRET",
        "POLDER_FILESYSTEM_PROJECTS_TOKEN",
        "POLDER_ADMIN_TOKEN",
        "POLDER_LLAMA_API_KEY",
        "HF_HOME",
    ):
        assert name not in env, name


@pytest.mark.parametrize(
    ("agent_id", "name", "allowed"),
    [
        ("team-wiki", "POLDER_TEAM_WIKI_API_TOKEN", True),
        ("team-wiki", "POLDER_TEAM_WIKIPEDIA_TOKEN", False),  # another agent's namespace
        ("llama", "POLDER_LLAMA_API_KEY", False),  # a platform namespace inside its own
        ("llama-api", "POLDER_LLAMA_API_KEY", False),  # a platform credential
        ("document", "POLDER_DOCUMENT_TOOLS_TOKEN", False),
        ("filesystem-projects", "POLDER_FILESYSTEM_PROJECTS_TOKEN", False),
        ("keycloak", "POLDER_KEYCLOAK_CLIENT_SECRET", False),
        ("web-search", "POLDER_WEB_SEARCH_CONFIG", True),  # not the web section's
        ("team-wiki", "POLDER_AGENTS_TEAM_WIKI_ENABLED", False),
        ("team-wiki", "HTTPS_PROXY", False),
    ],
)
def test_agent_env_allowed(agent_id, name, allowed) -> None:
    assert run_all.agent_env_allowed(name, agent_id) is allowed


@pytest.mark.parametrize("flag", ["document_tools_token", "projects_token"])
def test_an_agent_that_is_not_built_in_gets_no_platform_token(flag) -> None:
    with pytest.raises(ValueError, match="built-in agents only"):
        run_all.resolve_command("team-wiki-agent", _spec_from_manifest(**{flag: True}))


# --- POLDER_ROOT ------------------------------------------------------------------------------


def test_run_all_pins_polder_root_to_its_installation() -> None:
    environ: dict[str, str] = {}
    assert run_all.pin_project_root(environ) == ""
    assert environ == {"POLDER_ROOT": str(run_all.REPO_ROOT)}
    assert run_all.pin_project_root({"POLDER_ROOT": str(run_all.REPO_ROOT)}) == ""


def test_run_all_refuses_another_polder_root(tmp_path) -> None:
    problem = run_all.pin_project_root({"POLDER_ROOT": str(tmp_path)})
    assert "POLDER_ROOT" in problem
    assert str(run_all.REPO_ROOT) in problem
