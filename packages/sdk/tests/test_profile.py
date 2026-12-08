"""Unit tests for machine profiles (polder_sdk.profile).

Every test writes its own profile YAML to tmp_path and points the module at
it via POLDER_PROFILES_DIR, with no dependency on the profiles/ committed in
the repo, so these stay green while those files evolve. The exception is the
committed-profile section at the end: it validates every profile in profiles/
and profiles/community/ against the agents' config.example.yaml. Run with:

    uv run pytest packages/sdk/tests/test_profile.py -q
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_sdk import profile as profile_mod
from polder_sdk.profile import (
    Profile,
    ProfileError,
    ProfileKeyError,
    apply_overlay,
    available_profiles,
    load_profile,
    summary_lines,
)

BASE = {
    "classifier": {
        "backend": "ollama",
        "model": "qwen3.5:4b",
        "max_concurrent_classify": 1,
        "categories": ["ENVIRONMENT", "WASTE"],
    },
    "embeddings": {"service_url": "http://127.0.0.1:8010", "device": "auto"},
    "pipeline": {"run_on_startup": True},
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """Point the loader at a temp profiles dir and clear process state."""
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    monkeypatch.delenv("POLDER_PROFILE_STRICT", raising=False)
    profile_mod._LOGGED.clear()
    return tmp_path


def _write(tmp_path, name: str, body: str) -> None:
    (tmp_path / f"{name}.yaml").write_text(textwrap.dedent(body), encoding="utf-8")


def _valid(tmp_path, name: str = "strix-halo-128gb", components: dict | None = None) -> None:
    """Write a minimal valid profile. Built from a dict, not a text template:
    interpolating a YAML block into a textwrap.dedent'ed f-string silently
    destroys the common-prefix calculation."""
    document = {
        "profile": {"id": name, "role": "ingest", "description": "Test machine"},
        "components": components or {},
    }
    (tmp_path / f"{name}.yaml").write_text(
        yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# No profile active == behavior without profiles, exactly
# ---------------------------------------------------------------------------


def test_no_profile_returns_base_object_untouched():
    """The single most important guarantee: profiles are additive."""
    raw = {"a": {"b": 1}}
    assert apply_overlay(raw, "confluence-agent") is raw


def test_none_input_passes_through():
    assert apply_overlay(None, "confluence-agent") is None


def test_unknown_component_leaves_config_untouched(tmp_path, monkeypatch):
    _valid(tmp_path, "strix-halo-128gb", {"jira-agent": {"embeddings": {"device": "cpu"}}})
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")
    raw = {"embeddings": {"device": "auto"}}
    assert apply_overlay(raw, "confluence-agent") is raw


# ---------------------------------------------------------------------------
# Merge behavior
# ---------------------------------------------------------------------------


def test_overlay_overrides_nested_scalars(tmp_path, monkeypatch):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              model: "qwen3.6:27b"
              max_concurrent_classify: 6
            embeddings:
              service_url: ""
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    merged = apply_overlay(BASE, "example-agent")

    assert merged["classifier"]["model"] == "qwen3.6:27b"
    assert merged["classifier"]["max_concurrent_classify"] == 6
    assert merged["embeddings"]["service_url"] == ""
    # Untouched keys survive the merge.
    assert merged["classifier"]["backend"] == "ollama"
    assert merged["pipeline"]["run_on_startup"] is True


def test_base_config_is_not_mutated(tmp_path, monkeypatch):
    """A second component load must not see the first one's overlay."""
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              model: "qwen3.6:27b"
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    apply_overlay(BASE, "example-agent")

    assert BASE["classifier"]["model"] == "qwen3.5:4b"


def test_lists_are_replaced_not_merged(tmp_path, monkeypatch):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              categories: ["ONLY_THIS"]
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    merged = apply_overlay(BASE, "example-agent")

    assert merged["classifier"]["categories"] == ["ONLY_THIS"]


def test_empty_string_override_is_applied(tmp_path, monkeypatch):
    """Emptying service_url is how an ingest machine opts out of :8010."""
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            embeddings:
              service_url: ""
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    merged = apply_overlay(BASE, "example-agent")

    assert merged["embeddings"]["service_url"] == ""


# ---------------------------------------------------------------------------
# The guardrail: an unknown key is a hard error, never a silent no-op
# ---------------------------------------------------------------------------


def test_unknown_key_raises(tmp_path, monkeypatch):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              max_concurrent_classifi: 6
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    with pytest.raises(ProfileKeyError) as exc:
        apply_overlay(BASE, "example-agent")
    assert "classifier.max_concurrent_classifi" in str(exc.value)


def test_unknown_top_level_key_raises(tmp_path, monkeypatch):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifierr:
              model: x
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    with pytest.raises(ProfileKeyError):
        apply_overlay(BASE, "example-agent")


def test_mapping_over_scalar_raises(tmp_path, monkeypatch):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              model:
                nested: oops
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")

    with pytest.raises(ProfileKeyError):
        apply_overlay(BASE, "example-agent")


def test_strict_off_downgrades_to_warning(tmp_path, monkeypatch, caplog):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
        components:
          example-agent:
            classifier:
              typo_key: 6
              model: "qwen3.6:27b"
        """,
    )
    monkeypatch.setenv("POLDER_PROFILE", "strix-halo-128gb")
    monkeypatch.setenv("POLDER_PROFILE_STRICT", "0")

    with caplog.at_level("WARNING"):
        merged = apply_overlay(BASE, "example-agent")

    assert merged["classifier"]["model"] == "qwen3.6:27b"
    assert "typo_key" not in merged["classifier"]
    assert any("typo_key" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Profile file validation
# ---------------------------------------------------------------------------


def test_missing_profile_lists_alternatives(tmp_path):
    _valid(tmp_path, "strix-halo-128gb")
    with pytest.raises(ProfileError) as exc:
        load_profile("apple-silicon-36gb")
    assert "strix-halo-128gb" in str(exc.value)


def test_id_must_match_filename(tmp_path):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: cpu-16gb
          role: serving
        components: {}
        """,
    )
    with pytest.raises(ProfileError) as exc:
        load_profile("strix-halo-128gb")
    assert "profile.id" in str(exc.value)


def test_role_is_required_and_constrained(tmp_path):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: trainer
        components: {}
        """,
    )
    with pytest.raises(ProfileError) as exc:
        load_profile("strix-halo-128gb")
    assert "role" in str(exc.value)


def test_runtime_blocks_are_lifted(tmp_path):
    _write(
        tmp_path,
        "strix-halo-128gb",
        """
        profile:
          id: strix-halo-128gb
          role: ingest
          llama:
            dir: "/opt/llama.cpp"
            build: b10375-vulkan
        components: {}
        """,
    )
    loaded = load_profile("strix-halo-128gb")
    assert loaded.runtime["llama"]["build"] == "b10375-vulkan"
    assert loaded.is_ingest
    assert not loaded.is_serving


def test_available_profiles_sorted(tmp_path):
    _valid(tmp_path, "strix-halo-128gb")
    _valid(tmp_path, "apple-silicon-36gb")
    assert available_profiles() == ["apple-silicon-36gb", "strix-halo-128gb"]


def test_invalid_yaml_reports_the_file(tmp_path):
    (tmp_path / "strix-halo-128gb.yaml").write_text("profile: [unclosed\n", encoding="utf-8")
    with pytest.raises(ProfileError) as exc:
        load_profile("strix-halo-128gb")
    assert "strix-halo-128gb.yaml" in str(exc.value)


# ---------------------------------------------------------------------------
# Fingerprint and operator banner
# ---------------------------------------------------------------------------


def test_platform_mismatch_is_reported_not_raised():
    other = "Linux" if profile_mod._platform_name() != "Linux" else "Darwin"
    prof = Profile(id="x", role="ingest", match={"platform": other})
    problems = profile_mod.fingerprint_problems(prof)
    assert problems
    assert other in problems[0]


def test_matching_platform_has_no_problems():
    prof = Profile(id="x", role="ingest", match={"platform": profile_mod._platform_name()})
    assert profile_mod.fingerprint_problems(prof) == []


def test_memory_expectation_reported_when_far_short():
    prof = Profile(id="x", role="ingest", expect={"unified_memory_gb_min": 100_000})
    problems = profile_mod.fingerprint_problems(prof)
    assert problems
    assert "memory" in problems[0]


RYZEN_BRAND = "AMD RYZEN AI MAX+ PRO 395 w/ Radeon 8060S"
WINDOWS_FAMILY = "AMD64 Family 26 Model 112 Stepping 0, AuthenticAMD"


@pytest.fixture
def ryzen_cpu(monkeypatch):
    """The CPU-name probe returns the brand; the environment holds the Windows family string."""
    from polder_sdk import hardware

    monkeypatch.setattr(hardware, "cpu_name", lambda **_kwargs: RYZEN_BRAND)
    monkeypatch.setenv("PROCESSOR_IDENTIFIER", WINDOWS_FAMILY)


def test_cpu_contains_checks_the_brand_string_not_the_family(ryzen_cpu):
    prof = Profile(id="x", role="serving", match={"cpu_contains": "Ryzen AI Max"})

    assert profile_mod.fingerprint_problems(prof) == []
    assert not any("WARNING" in line for line in summary_lines(prof))


def test_a_cpu_mismatch_names_the_brand_string(ryzen_cpu):
    prof = Profile(id="x", role="serving", match={"cpu_contains": "Apple"})

    assert profile_mod.fingerprint_problems(prof) == [
        f"CPU '{RYZEN_BRAND}' does not contain 'Apple'"
    ]


def test_summary_lines_without_profile():
    assert "none" in summary_lines(None)[0]


def test_summary_lines_with_profile():
    prof = Profile(id="strix-halo-128gb", role="ingest", description="AMD unified-memory laptop")
    lines = summary_lines(prof)
    assert lines[0] == "profile: strix-halo-128gb (role=ingest)"
    assert "AMD unified-memory laptop" in lines[1]


def test_summary_lines_name_the_overridden_paths():
    prof = Profile(
        id="cpu-16gb",
        role="serving",
        components={
            "example-agent": {"classifier": {"model": "qwen3.5:4b", "think": "false"}},
            "jira-agent": {},
        },
    )

    lines = summary_lines(prof)

    assert "overrides example-agent: classifier.model, classifier.think" in lines
    assert not any("jira-agent" in line for line in lines)  # empty overlay: nothing to name


# ---------------------------------------------------------------------------
# The committed profiles: loadable, and every overlay key exists in the agent
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]
PROFILE_DIRS = (REPO_ROOT / "profiles", REPO_ROOT / "profiles" / "community")
CORE_PROFILES = (
    "amd-unified-64gb",
    "apple-silicon-16gb",
    "apple-silicon-32gb",
    "apple-silicon-36gb",
    "apple-silicon-48gb",
    "apple-silicon-64gb",
    "cpu-16gb",
    "strix-halo-128gb",
)
LOOPBACK_PREFIXES = ("http://127.0.0.1", "http://localhost", "http://[::1]")


def _known_components() -> dict[str, Path]:
    """Plugin id -> the agent's config.example.yaml (the base an overlay must match)."""
    return {
        path.parent.name: path
        for path in sorted((REPO_ROOT / "agents").glob("*/config.example.yaml"))
    }


def _committed_profiles(monkeypatch: pytest.MonkeyPatch) -> list[Profile]:
    loaded: list[Profile] = []
    for directory in PROFILE_DIRS:
        if not directory.is_dir():
            continue
        monkeypatch.setenv("POLDER_PROFILES_DIR", str(directory))
        loaded.extend(load_profile(profile_id) for profile_id in available_profiles())
    return loaded


def check_against_base_configs(profile: Profile, known: dict[str, Path]) -> None:
    """Merge every component overlay into its agent's config.example.yaml.

    Raises ProfileKeyError for an unknown component or a key the base config
    does not have (strict mode, as on a real machine).
    """
    for component in profile.components:
        if component not in known:
            raise ProfileKeyError(
                f"{profile.path}: unknown component '{component}'. Component keys are agent "
                f"plugin ids with an agents/<id>/config.example.yaml: {', '.join(known)}"
            )
        base = yaml.safe_load(known[component].read_text(encoding="utf-8"))
        apply_overlay(base, component, profile=profile)


def _string_values(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for value in node.values() for s in _string_values(value)]
    if isinstance(node, list):
        return [s for value in node for s in _string_values(value)]
    return [node] if isinstance(node, str) else []


def test_core_profiles_are_committed(monkeypatch):
    ids = {loaded.id for loaded in _committed_profiles(monkeypatch)}
    assert set(CORE_PROFILES) <= ids


def test_committed_profiles_load(monkeypatch):
    """Guards against a typo in profiles/*.yaml reaching a machine."""
    profiles = _committed_profiles(monkeypatch)
    assert profiles, "profiles/ contains no profile at all"
    for loaded in profiles:
        assert loaded.role in ("serving", "ingest"), loaded.id
        assert loaded.description, f"{loaded.id}: profile.description is empty"
        for component, overlay in loaded.components.items():
            assert isinstance(overlay, dict), f"{loaded.id}: {component}"
        measured = loaded.runtime.get("measured")
        assert measured is None or isinstance(measured, dict), f"{loaded.id}: measured"


def test_committed_profiles_only_touch_existing_keys(monkeypatch):
    """Every component is a known agent and every overlay key exists in its base config.

    This catches a renamed config key, or a profile for an agent that does not
    exist, before a pipeline run dies on it.
    """
    known = _known_components()
    assert known, "no agents/*/config.example.yaml found"
    for loaded in _committed_profiles(monkeypatch):
        check_against_base_configs(loaded, known)


def test_committed_profiles_name_no_hosts(monkeypatch):
    """Profiles describe hardware classes: URLs may only point at loopback."""
    for loaded in _committed_profiles(monkeypatch):
        raw = yaml.safe_load(loaded.path.read_text(encoding="utf-8"))
        for value in _string_values(raw):
            if value.startswith(("http://", "https://")):
                assert value.startswith(LOOPBACK_PREFIXES), f"{loaded.id}: {value}"


def test_check_rejects_unknown_component(tmp_path):
    _valid(tmp_path, "strix-halo-128gb", {"no-such-agent": {"embeddings": {"device": "cpu"}}})
    loaded = load_profile("strix-halo-128gb")
    with pytest.raises(ProfileKeyError, match="unknown component 'no-such-agent'"):
        check_against_base_configs(loaded, _known_components())


def test_check_rejects_unknown_key_in_real_config(tmp_path):
    _valid(tmp_path, "strix-halo-128gb", {"filesystem": {"embeddings": {"devic": "cpu"}}})
    loaded = load_profile("strix-halo-128gb")
    with pytest.raises(ProfileKeyError, match=r"embeddings\.devic"):
        check_against_base_configs(loaded, _known_components())


def test_project_root_prefers_env(monkeypatch, tmp_path):
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    assert profile_mod.project_root() == tmp_path


def test_project_root_finds_nearest_profiles_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_ROOT", raising=False)
    (tmp_path / "profiles").mkdir()
    nested = tmp_path / "agents" / "files"
    nested.mkdir(parents=True)
    assert profile_mod.project_root(nested) == tmp_path.resolve()


def test_project_root_falls_back_to_start(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_ROOT", raising=False)
    assert profile_mod.project_root(tmp_path) == tmp_path.resolve()


def test_profiles_dir_uses_project_root(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    assert profile_mod.profiles_dir() == tmp_path / "profiles"


def test_project_root_finds_platform_config_marker(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_ROOT", raising=False)
    (tmp_path / "polder.example.yaml").write_text("{}\n", encoding="utf-8")
    nested = tmp_path / "apps" / "api"
    nested.mkdir(parents=True)
    assert profile_mod.project_root(nested) == tmp_path.resolve()
