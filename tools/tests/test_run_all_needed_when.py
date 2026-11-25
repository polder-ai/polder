"""Tests for run-all's `needed_when:` key: Ollama starts only when a configured agent needs it.

A service with `needed_when:` starts when a rule matches the effective configuration (config
file plus profile overlay) of a configured agent; otherwise it is skipped with one notice and
reported as an optional skip. Everything runs in a temporary repository root: no real agent
configuration is read, and nothing starts.

    uv run pytest tools/tests/test_run_all_needed_when.py -q
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent

REASON = "not started: no configured service uses it (classifier.backend: ollama or vision OCR)"
CONFIG_VARS = (
    "POLDER_DATA_DIR",
    "POLDER_PROFILE",
    "POLDER_FILESYSTEM_CONFIG",
    "POLDER_CONFLUENCE_CONFIG",
    "POLDER_JIRA_CONFIG",
)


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
    sys.modules["run_all"] = module
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """An empty repository root: no agent is configured, no profile, nothing listens."""
    root = tmp_path / "repo"
    (root / "agents").mkdir(parents=True)
    monkeypatch.setattr(run_all, "REPO_ROOT", root)
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", None)
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    monkeypatch.setattr(run_all, "is_listening", lambda address, timeout_s=1.0: False)
    for name in CONFIG_VARS:
        monkeypatch.delenv(name, raising=False)
    return root


def _configure(root: Path, agent: str, text: str) -> None:
    folder = root / "agents" / agent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text(text, encoding="utf-8")


def _bound_ollama(only: set[str] | None = None) -> dict[str, Any]:
    """The shipped ollama spec, bound to the shipped inventory as main() binds it."""
    inventory = run_all.load_services(run_all.DEFAULT_CONFIG)
    spec = inventory["ollama"]
    run_all.bind_needed_when([("ollama", spec)], inventory, only)
    return spec


def _entry(spec: dict[str, Any]) -> dict[str, Any]:
    report = run_all.preflight_report(
        [("ollama", spec)], "example", listening=lambda address: False, owner=lambda port: None
    )
    [entry] = report["services"]
    return entry


def _planned(spec: dict[str, Any]) -> list[str]:
    return [r.name for r in run_all.plan_services([("ollama", spec)], detached=False).runners]


# ---------------------------------------------------------------------------
# The shipped inventory
# ---------------------------------------------------------------------------


def test_the_shipped_ollama_env_turns_the_cloud_off_and_stays_on_loopback():
    env = run_all.load_services(run_all.DEFAULT_CONFIG)["ollama"]["env"]

    assert env["OLLAMA_NO_CLOUD"] == "1"
    assert env["OLLAMA_HOST"].startswith("127.0.0.1:")


def test_the_shipped_ollama_rules_name_the_agents_that_use_it():
    services = run_all.load_services(run_all.DEFAULT_CONFIG)

    rules = run_all.needed_when_rules("ollama", services["ollama"])

    assert {(r.service, r.key, r.equals, r.default) for r in rules} == {
        ("filesystem-agent", "classifier.backend", "ollama", "ollama"),
        ("filesystem-agent", "parsers.ocr.vlm_enabled", True, None),
        ("confluence-agent", "ocr.vlm_enabled", True, None),
        ("jira-agent", "media.vlm_enabled", True, None),
    }
    for rule in rules:
        assert services[rule.service]["requires_config"]


# ---------------------------------------------------------------------------
# Skipped when nothing configured uses it
# ---------------------------------------------------------------------------


def test_without_a_consumer_ollama_is_an_optional_skip_with_the_reason(repo):
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")

    entry = _entry(_bound_ollama())

    assert (entry["skipped"], entry["skip_kind"]) == (REASON, "optional")
    assert entry["prereqs"] == []


def test_plan_services_skips_it_with_one_notice(repo, capsys):
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")

    planned = run_all.plan_services([("ollama", _bound_ollama())], detached=False)

    assert planned.runners == []
    assert planned.skip_reasons == {"ollama": REASON}
    assert f"[run-all] ollama skipped: {REASON}" in capsys.readouterr().out


def test_the_check_comes_before_skip_if_listening(repo):
    # Not needed and already served: the reason is the configuration, not the address.
    entry = run_all.preflight_report(
        [("ollama", _bound_ollama())], "example", listening=lambda a: True, owner=lambda p: None
    )["services"][0]

    assert entry["skip_kind"] == "optional"


def test_an_agent_without_its_own_config_file_does_not_count(repo):
    # The example file sets the classifier to ollama, but the agent is not configured.
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")
    (repo / "agents" / "filesystem" / "config.yaml").rename(
        repo / "agents" / "filesystem" / "config.example.yaml"
    )
    (repo / "agents" / "filesystem" / "config.example.yaml").write_text(
        "classifier:\n  backend: ollama\n", encoding="utf-8"
    )

    assert _entry(_bound_ollama())["skipped"] == REASON


def test_an_unneeded_service_is_not_a_missing_prerequisite(repo, monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    spec = _bound_ollama()
    spec.pop("optional")  # not even optional: unneeded still means no hint

    assert run_all._missing_prereqs([("ollama", spec)]) == []


# ---------------------------------------------------------------------------
# Started when a configured agent uses it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent", "text"),
    [
        ("filesystem", "classifier:\n  backend: ollama\n"),
        ("filesystem", "classifier:\n  backend: openai\nparsers:\n  ocr:\n    vlm_enabled: true\n"),
        ("confluence", "ocr:\n  vlm_enabled: true\n"),
        ("jira", "media:\n  vlm_enabled: true\n"),
    ],
    ids=["classifier", "filesystem-ocr", "confluence-ocr", "jira-media"],
)
def test_each_rule_starts_ollama(repo, agent, text):
    if agent != "filesystem":
        _configure(repo, "filesystem", "classifier:\n  backend: openai\n")
    _configure(repo, agent, text)
    spec = _bound_ollama()

    assert _entry(spec)["skipped"] == ""
    assert _planned(spec) == ["ollama"]


def test_vision_ocr_turned_off_does_not_count(repo):
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")
    _configure(repo, "confluence", "ocr:\n  vlm_enabled: false\n")
    _configure(repo, "jira", "media:\n  vlm_enabled: false\n")

    assert _entry(_bound_ollama())["skipped"] == REASON


def test_a_filesystem_config_without_classifier_backend_means_ollama(repo):
    # As in the agent's ClassifierConfig: a config.yaml from before #51 has no backend key.
    _configure(repo, "filesystem", "language: en\n")

    assert _planned(_bound_ollama()) == ["ollama"]


def test_a_profile_overlay_that_sets_backend_ollama_counts(repo, monkeypatch):
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")
    spec = _bound_ollama()
    assert _entry(spec)["skipped"] == REASON

    profile = run_all.Profile(
        id="example",
        role="serving",
        components={"filesystem": {"classifier": {"backend": "ollama"}}},
        path=repo / "profiles" / "example.yaml",
    )
    monkeypatch.setattr(run_all, "ACTIVE_PROFILE", profile)

    assert _entry(spec)["skipped"] == ""


def test_a_value_from_an_environment_variable_is_resolved(repo, monkeypatch):
    _configure(repo, "filesystem", 'classifier:\n  backend: "${EXAMPLE_BACKEND}"\n')
    monkeypatch.setenv("EXAMPLE_BACKEND", "ollama")

    assert _planned(_bound_ollama()) == ["ollama"]


@pytest.mark.parametrize(
    ("value", "skipped"),
    [('"${EXAMPLE_VLM:-false}"', ""), ('""', REASON)],
    ids=["false-string", "empty-string"],
)
def test_a_string_for_a_bool_key_is_read_as_the_agent_reads_it(repo, monkeypatch, value, skipped):
    # The agents do not convert: any non-empty string, "false" from ${VAR:-false} included,
    # turns vision OCR on.
    _configure(repo, "filesystem", "classifier:\n  backend: openai\n")
    _configure(repo, "jira", f"media:\n  vlm_enabled: {value}\n")
    monkeypatch.delenv("EXAMPLE_VLM", raising=False)

    assert _entry(_bound_ollama())["skipped"] == skipped


def test_an_unreadable_config_counts_as_needed_with_a_warning(repo, capsys):
    _configure(repo, "filesystem", "classifier: [example-secret-value\n")

    assert _planned(_bound_ollama()) == ["ollama"]

    err = capsys.readouterr().err
    assert "WARN: ollama: cannot read the configuration of filesystem-agent" in err
    assert "example-secret-value" not in err  # a YAML error quotes the file


def test_an_explicit_only_starts_it_without_a_consumer(repo):
    spec = _bound_ollama(only={"ollama"})

    assert _entry(spec)["skipped"] == ""
    assert _planned(spec) == ["ollama"]


def test_a_spec_that_was_never_bound_starts_as_before(repo):
    spec = run_all.load_services(run_all.DEFAULT_CONFIG)["ollama"]

    assert run_all.unneeded_skip("ollama", spec) == ""


# ---------------------------------------------------------------------------
# Binding and validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "skipped"), [("ollama", ""), ("openai", REASON)], ids=["used", "unused"]
)
def test_a_trimmed_inventory_leaves_out_the_rules_it_lacks_with_a_warning(
    repo, capsys, backend, skipped
):
    # A per-profile inventory without the Confluence and Jira agents: run-all still starts,
    # and the filesystem rules decide.
    inventory = run_all.load_services(run_all.DEFAULT_CONFIG)
    del inventory["confluence-agent"], inventory["jira-agent"]
    spec = inventory["ollama"]
    _configure(repo, "filesystem", f"classifier:\n  backend: {backend}\n")

    run_all.bind_needed_when([("ollama", spec)], inventory, None)

    err = capsys.readouterr().err
    assert "ollama: `needed_when` names jira-agent, which is not in the inventory" in err
    assert "confluence-agent" in err
    assert _entry(spec)["skipped"] == skipped


def test_a_rule_naming_a_service_without_requires_config_is_left_out_with_a_warning(capsys):
    spec = {"type": "ollama", "needed_when": [{"service": "api", "key": "a", "equals": 1}]}
    inventory = {"ollama": spec, "api": {"type": "command", "argv": ["x"]}}

    run_all.bind_needed_when([("ollama", spec)], inventory, None)

    assert "which has no `requires_config`; that rule is left out" in capsys.readouterr().err
    assert spec[run_all.NEEDED_WHEN_SERVICES] == {}


@pytest.mark.parametrize(
    "value",
    [{"service": "x"}, [{"key": "a", "equals": 1}], [{"service": "x", "equals": 1, "extra": 2}]],
    ids=["not-a-list", "no-service", "unknown-key"],
)
def test_an_invalid_needed_when_stops_validation(value):
    spec = {"type": "command", "argv": ["x"], "needed_when": value}

    with pytest.raises(ValueError, match="needed_when"):
        run_all.validate_selection([("svc", spec)], None)


def test_list_says_the_service_starts_only_when_used(capsys):
    assert run_all.cmd_list(run_all.load_services(run_all.DEFAULT_CONFIG)) == 0

    [line] = [line for line in capsys.readouterr().out.splitlines() if line.startswith("ollama ")]
    assert "[only when used: classifier.backend: ollama or vision OCR]" in line


# ---------------------------------------------------------------------------
# OLLAMA_NO_CLOUD: on by default, whatever env: the inventory gives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "services",
    [
        {"ollama": {"type": "ollama"}},
        {
            "ollama": {
                "type": "ollama",
                "env": {"OLLAMA_HOST": "127.0.0.1:11434", "OLLAMA_NO_CLOUD": "1"},
                "dev": {"env": {"OLLAMA_HOST": "127.0.0.1:11435"}},
            }
        },
    ],
    ids=["no-env", "dev-block-replaces-env"],
)
def test_a_started_ollama_has_the_cloud_off_by_default(monkeypatch, services):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    spec = run_all.apply_mode_overrides(services, "dev")["ollama"]

    assert run_all.resolve_command("ollama", spec).env["OLLAMA_NO_CLOUD"] == "1"


def test_an_explicit_ollama_no_cloud_is_the_operators_choice(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    spec = {"type": "ollama", "env": {"OLLAMA_NO_CLOUD": "0"}}

    assert run_all.resolve_command("ollama", spec).env["OLLAMA_NO_CLOUD"] == "0"


# ---------------------------------------------------------------------------
# main(): --only and the preflight
# ---------------------------------------------------------------------------


def _inventory(tmp_path: Path) -> Path:
    config = tmp_path / "inventory.yaml"
    config.write_text(
        "services:\n"
        "  ollama:\n"
        "    type: ollama\n"
        "    needed_when:\n"
        "      - {service: filesystem-agent, key: classifier.backend, equals: ollama}\n"
        "    needed_for: the classifier\n"
        "  filesystem-agent:\n"
        "    type: command\n"
        "    argv: [x]\n"
        "    requires_config: agents/filesystem/config.yaml\n",
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize(
    ("only", "skipped"),
    [
        ((), "not started: no configured service uses it (the classifier)"),
        (("--only", "ollama"), ""),
    ],
    ids=["default", "only-ollama"],
)
def test_main_preflight_applies_needed_when_unless_only_names_it(
    repo, tmp_path, monkeypatch, capsys, only, skipped
):
    monkeypatch.setattr(run_all, "run", lambda *a, **k: pytest.fail("must not start"))
    argv = ["run-all.py", "--config", str(_inventory(tmp_path)), "--no-env-file", "--preflight"]
    monkeypatch.setattr(sys, "argv", [*argv, *only])

    assert run_all.main() == 0

    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    by_name = {entry["name"]: entry for entry in report["services"]}
    assert by_name["ollama"]["skipped"] == skipped


# ---------------------------------------------------------------------------
# preflight_report: the owner lookup survives a busy port earlier in the list
# ---------------------------------------------------------------------------


def test_a_busy_port_before_a_served_address_keeps_the_owner_lookup():
    selected = [
        ("api", {"type": "command", "argv": ["x"], "port": 3998}),
        ("ollama", {"type": "ollama", "skip_if_listening": "127.0.0.1:11434"}),
    ]
    owners = {3998: "node (pid 7)", 11434: "ollama (pid 9)"}

    report = run_all.preflight_report(
        selected, "example", listening=lambda address: True, owner=owners.get
    )

    by_name = {entry["name"]: entry for entry in report["services"]}
    assert (by_name["api"]["busy"], by_name["api"]["owner"]) == (True, "node (pid 7)")
    assert by_name["ollama"]["owner"] == "ollama (pid 9)"
