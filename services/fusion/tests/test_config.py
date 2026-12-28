"""Tests for ``polder_fusion.config``: sources, precedence, and loopback enforcement."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from pydantic.alias_generators import to_snake

from polder_fusion.config import (
    FusionSettings,
    answer_limit,
    is_loopback,
    log_profile_overrides,
)
from polder_sdk.profile import ProfileError

EXAMPLE_CONFIG = Path(__file__).resolve().parents[3] / "polder.example.yaml"
PROFILES_DIR = EXAMPLE_CONFIG.parent / "profiles"
#: Rerank model and relevance-gate threshold that polder.example.yaml pairs (issue #22).
CALIBRATED_RERANK_MODEL = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
CALIBRATED_MIN_RERANK_SCORE = -5.0


def _write_config(path: Path, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("POLDER_CONFIG", str(path))


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POLDER_FUSION_STARTUP_PROBE_DELAYS_S")
    settings = FusionSettings()
    assert settings.host == "127.0.0.1"
    assert settings.port == 8001
    assert settings.language == "en"
    assert settings.inference_url == "http://127.0.0.1:8005"
    assert settings.inference_model == ""
    assert settings.inference_mode == "chat"
    assert settings.max_tokens == 1024
    assert settings.temperature == 0.1
    assert settings.seed is None
    assert settings.token_budget_per_source == 2000
    assert settings.startup_probe_delays_s == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0, 8.0]
    assert settings.min_rerank_score is None


def test_reads_the_fusion_section_of_the_platform_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path / "polder.yaml",
        "fusion:\n"
        "  port: 9101\n"
        "  language: nl\n"
        "  inferenceUrl: http://localhost:11434\n"
        "  inferenceModel: example-model\n"
        "  inferenceTimeoutS: 30\n"
        "  tokenBudgetPerSource: 800\n"
        "  startupProbeDelaysS: [0.5]\n"
        "rerank:\n"
        "  port: 9102\n",
        monkeypatch,
    )
    monkeypatch.delenv("POLDER_FUSION_STARTUP_PROBE_DELAYS_S")
    settings = FusionSettings()
    assert settings.port == 9101
    assert settings.language == "nl"
    assert settings.inference_url == "http://localhost:11434"
    assert settings.inference_model == "example-model"
    assert settings.inference_timeout_s == 30.0
    assert settings.token_budget_per_source == 800
    assert settings.startup_probe_delays_s == [0.5]


def test_snake_case_keys_are_accepted_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(
        tmp_path / "polder.yaml",
        "fusion:\n  max_tokens: 64\n  inference_mode: completion\n",
        monkeypatch,
    )
    settings = FusionSettings()
    assert settings.max_tokens == 64
    assert settings.inference_mode == "completion"


def test_env_wins_over_the_platform_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path / "polder.yaml", "fusion:\n  port: 9101\n  maxTokens: 64\n", monkeypatch)
    monkeypatch.setenv("POLDER_FUSION_PORT", "9200")
    settings = FusionSettings()
    assert settings.port == 9200
    assert settings.max_tokens == 64


def test_env_references_in_the_section_are_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path / "polder.yaml", "fusion:\n  inferenceModel: ${FUSION_TEST_MODEL}\n", monkeypatch
    )
    monkeypatch.setenv("FUSION_TEST_MODEL", "from-env")
    assert FusionSettings().inference_model == "from-env"


def test_unknown_key_in_the_section_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(
        tmp_path / "polder.yaml", "fusion:\n  modelPath: /srv/models/example\n", monkeypatch
    )
    with pytest.raises(ValidationError, match="model_path"):
        FusionSettings()


def test_missing_section_falls_back_to_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path / "polder.yaml", "rerank:\n  port: 9102\n", monkeypatch)
    assert FusionSettings().port == 8001


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1"])
def test_loopback_hosts_are_accepted(host: str) -> None:
    assert is_loopback(host)
    assert FusionSettings(host=host).host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10", "::", "fusion.example.test", ""])
def test_non_loopback_bind_address_is_rejected(host: str) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        FusionSettings(host=host)


def test_non_loopback_bind_address_from_env_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLDER_FUSION_HOST", "0.0.0.0")
    with pytest.raises(ValidationError, match="loopback"):
        FusionSettings()


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:8005", "http://localhost:1234/", "http://[::1]:8080", "https://127.0.0.1"],
)
def test_loopback_inference_urls_are_accepted(url: str) -> None:
    assert FusionSettings(inference_url=url).inference_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.5:8005",
        "http://inference.example.test:8005",
        "ftp://127.0.0.1:8005",
        "127.0.0.1:8005",
        "",
    ],
)
def test_non_loopback_inference_url_is_rejected(url: str) -> None:
    """Fusion prompts carry retrieved content; the inference server must be on this machine."""
    with pytest.raises(ValidationError, match="loopback"):
        FusionSettings(inference_url=url)


def test_any_inference_port_is_accepted() -> None:
    """The port is the operator's choice (llama.cpp-server, Ollama, LM Studio, ...)."""
    assert FusionSettings(inference_url="http://127.0.0.1:11434").inference_url.endswith(":11434")


def test_language_follows_the_platform_wide_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``fusion.language`` the top-level ``language`` applies (the gateway reads it too)."""
    _write_config(tmp_path / "polder.yaml", "language: nl\nfusion:\n  port: 9101\n", monkeypatch)
    assert FusionSettings().language == "nl"


@pytest.mark.parametrize(
    ("config", "env", "expected"),
    [
        # fusion.language > language > default
        ("language: nl\nfusion:\n  language: en\n", {}, "en"),
        ("language: en\nfusion:\n  language: nl\n", {}, "nl"),
        ("fusion:\n  port: 9101\n", {}, "en"),
        # Each level's variable wins over its own file key, never over a more specific level.
        ("language: en\n", {"POLDER_LANGUAGE": "nl"}, "nl"),
        ("fusion:\n  language: en\n", {"POLDER_LANGUAGE": "nl"}, "en"),
        ("language: en\n", {"POLDER_FUSION_LANGUAGE": "nl", "POLDER_LANGUAGE": "en"}, "nl"),
        # An empty variable counts as unset, like in the gateway.
        ("language: nl\n", {"POLDER_LANGUAGE": ""}, "nl"),
    ],
)
def test_language_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    env: dict[str, str],
    expected: str,
) -> None:
    _write_config(tmp_path / "polder.yaml", config, monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert FusionSettings().language == expected


def test_unknown_platform_wide_language_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path / "polder.yaml", "language: xx\n", monkeypatch)
    with pytest.raises(ValidationError, match="catalog"):
        FusionSettings()


def test_unknown_language_fails() -> None:
    with pytest.raises(ValidationError, match="catalog"):
        FusionSettings(language="xx")


def test_negative_probe_delay_fails() -> None:
    with pytest.raises(ValidationError):
        FusionSettings(startup_probe_delays_s=[1.0, -1.0])


def test_probe_delays_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLDER_FUSION_STARTUP_PROBE_DELAYS_S", "[0.5, 1]")
    assert FusionSettings().startup_probe_delays_s == [0.5, 1.0]


def test_example_section_lists_every_setting_with_its_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``polder.example.yaml`` documents every setting and stays in sync.

    ``language`` is commented out there: set, it would hide the platform-wide ``language`` from
    fusion in every config copied from the example. ``minRerankScore`` is the one value that
    differs from the code default on purpose (see the calibration tests below).
    """
    example = EXAMPLE_CONFIG
    text = example.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    section = data["fusion"]
    assert {to_snake(key) for key in section} | {"language"} == set(FusionSettings.model_fields)
    assert "language" not in section
    assert data["language"] == "en"
    fusion_block = text.split("\nfusion:\n", 1)[1].split("\n\n", 1)[0]
    assert "\n  # language: en\n" in fusion_block

    monkeypatch.delenv("POLDER_FUSION_STARTUP_PROBE_DELAYS_S")
    defaults = FusionSettings().model_dump()
    _write_config(tmp_path / "polder.yaml", example.read_text(encoding="utf-8"), monkeypatch)
    from_example = FusionSettings().model_dump()
    assert from_example.pop("min_rerank_score") == CALIBRATED_MIN_RERANK_SCORE
    assert defaults.pop("min_rerank_score") is None
    assert from_example == defaults


@pytest.mark.parametrize("profile", [None, "cpu-16gb", "strix-halo-128gb"])
def test_quickstart_without_polder_yaml_turns_the_relevance_gate_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str | None
) -> None:
    """The quickstart has no polder.yaml: fusion falls back to polder.example.yaml (issue #22).

    The threshold belongs to the rerank model, which is the same on every profile, so the
    active profile does not change it.
    """
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "polder.example.yaml").write_text(
        EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.delenv("POLDER_CONFIG")
    monkeypatch.setenv("POLDER_ROOT", str(root))
    if profile is None:
        monkeypatch.delenv("POLDER_PROFILE", raising=False)
    else:
        monkeypatch.setenv("POLDER_PROFILE", profile)
        # The checkout above has no profiles/: fusion reads the active one (#381).
        monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES_DIR))
    assert FusionSettings().min_rerank_score == CALIBRATED_MIN_RERANK_SCORE


def test_own_polder_yaml_without_the_key_keeps_the_gate_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code default stays None: the scale of an unknown rerank model is unknown."""
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "polder.example.yaml").write_text(
        EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / "polder.yaml").write_text("fusion:\n  port: 9101\n", encoding="utf-8")
    monkeypatch.delenv("POLDER_CONFIG")
    monkeypatch.setenv("POLDER_ROOT", str(root))
    settings = FusionSettings()
    assert settings.port == 9101
    assert settings.min_rerank_score is None


def test_example_gate_is_calibrated_for_the_example_rerank_model() -> None:
    """The example threshold only holds for the cross-encoder it was measured with (issue #22).

    When this fails because ``rerank.modelName`` changed: re-measure ``fusion.minRerankScore``
    from the ``best_rerank_score`` log field (services/fusion/README.md) or set it to null.
    """
    data = yaml.safe_load(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    assert data["rerank"]["modelName"] == CALIBRATED_RERANK_MODEL
    assert data["fusion"]["minRerankScore"] == CALIBRATED_MIN_RERANK_SCORE


def test_temperature_and_seed_come_from_the_platform_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path / "polder.yaml", "fusion:\n  temperature: 0.4\n  seed: 42\n", monkeypatch
    )
    settings = FusionSettings()
    assert settings.temperature == 0.4
    assert settings.seed == 42


def test_env_overrides_temperature_and_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path / "polder.yaml", "fusion:\n  temperature: 0.4\n  seed: null\n", monkeypatch
    )
    monkeypatch.setenv("POLDER_FUSION_TEMPERATURE", "0")
    monkeypatch.setenv("POLDER_FUSION_SEED", "7")
    settings = FusionSettings()
    assert settings.temperature == 0.0
    assert settings.seed == 7


@pytest.mark.parametrize("value", ["-0.1", "2.1"])
def test_temperature_outside_zero_to_two_is_rejected(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("POLDER_FUSION_TEMPERATURE", value)
    with pytest.raises(ValidationError, match="temperature"):
        FusionSettings()


@pytest.mark.parametrize("value", ["0", "2"])
def test_temperature_bounds_are_inclusive(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("POLDER_FUSION_TEMPERATURE", value)
    assert FusionSettings().temperature == float(value)


def test_non_integer_seed_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLDER_FUSION_SEED", "abc")
    with pytest.raises(ValidationError):
        FusionSettings()


# --- the system profile's fusion block (#381) ------------------------------------------------


def _profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fusion: dict[str, int]) -> None:
    """Activate a synthetic profile ``example-ctx`` whose ``profile.fusion`` is ``fusion``."""
    document = {"profile": {"id": "example-ctx", "role": "serving", "fusion": fusion}}
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "example-ctx.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(folder))
    monkeypatch.setenv("POLDER_PROFILE", "example-ctx")


def test_the_profile_sets_the_context_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800})
    assert FusionSettings().context_budget_tokens == 12800


def test_the_profile_wins_over_the_file_and_the_environment_over_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As for the agents, a profile overlays the base configuration (a copy of the example)."""
    _write_config(
        tmp_path / "polder.yaml",
        "fusion:\n  contextBudgetTokens: 6000\n  port: 9101\n",
        monkeypatch,
    )
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800})
    settings = FusionSettings()
    assert settings.context_budget_tokens == 12800
    assert settings.port == 9101
    monkeypatch.setenv("POLDER_FUSION_CONTEXT_BUDGET_TOKENS", "9000")
    assert FusionSettings().context_budget_tokens == 9000


def test_a_profile_budget_over_a_different_file_value_is_logged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The startup line names the profile and the two numbers, nothing else (#381)."""
    _write_config(tmp_path / "polder.yaml", "fusion:\n  contextBudgetTokens: 6000\n", monkeypatch)
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800})
    with caplog.at_level(logging.INFO, logger="polder_fusion.config"):
        log_profile_overrides(FusionSettings())
    lines = [r.getMessage() for r in caplog.records if r.name == "polder_fusion.config"]
    assert lines == ["profile example-ctx sets context_budget_tokens=12800 over polder.yaml's 6000"]


@pytest.mark.parametrize(
    ("file_text", "env"),
    [
        ("fusion:\n  port: 9101\n", None),  # the file does not set it
        ("fusion:\n  contextBudgetTokens: 12800\n", None),  # the same value
        ("fusion:\n  contextBudgetTokens: 6000\n", "9000"),  # the environment wins over both
    ],
)
def test_no_line_when_the_profile_replaces_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    file_text: str,
    env: str | None,
) -> None:
    _write_config(tmp_path / "polder.yaml", file_text, monkeypatch)
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800})
    if env is not None:
        monkeypatch.setenv("POLDER_FUSION_CONTEXT_BUDGET_TOKENS", env)
    with caplog.at_level(logging.INFO, logger="polder_fusion.config"):
        log_profile_overrides(FusionSettings())
    assert [r for r in caplog.records if r.name == "polder_fusion.config"] == []


def test_no_line_without_a_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_config(tmp_path / "polder.yaml", "fusion:\n  contextBudgetTokens: 6000\n", monkeypatch)
    with caplog.at_level(logging.INFO, logger="polder_fusion.config"):
        log_profile_overrides(FusionSettings())
    assert [r for r in caplog.records if r.name == "polder_fusion.config"] == []


def test_an_unknown_profile_stops_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A POLDER_PROFILE that names no profile file is an error, not a silent base config."""
    folder = tmp_path / "profiles"
    folder.mkdir()
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(folder))
    monkeypatch.setenv("POLDER_PROFILE", "no-such-profile")
    with pytest.raises(ProfileError):
        FusionSettings()


@pytest.mark.parametrize(
    ("profile", "expected"),
    [("cpu-16gb", 6000), ("apple-silicon-16gb", 6000), ("apple-silicon-32gb", 12800)],
)
def test_the_shipped_profiles_set_the_budget_of_their_context(
    monkeypatch: pytest.MonkeyPatch, profile: str, expected: int
) -> None:
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES_DIR))
    monkeypatch.setenv("POLDER_PROFILE", profile)
    assert FusionSettings().context_budget_tokens == expected


def test_the_excerpt_floor_has_a_default_and_a_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    assert FusionSettings().min_token_budget_per_source == 200
    monkeypatch.setenv("POLDER_FUSION_MIN_TOKEN_BUDGET_PER_SOURCE", "0")
    with pytest.raises(ValidationError):
        FusionSettings()


def test_the_profile_sets_the_answer_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 16384-token profile gives longer answers; without the key the default stays (#447)."""
    _profile(tmp_path, monkeypatch, {"max_tokens": 1536})
    settings = FusionSettings()
    assert settings.max_tokens == 1536
    assert (
        settings.context_budget_tokens == 6000
    )  # a key the profile does not set keeps its default


def test_the_profile_max_tokens_wins_over_the_file_and_the_environment_over_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(
        tmp_path / "polder.yaml", "fusion:\n  maxTokens: 1024\n  port: 9101\n", monkeypatch
    )
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800, "max_tokens": 1536})
    settings = FusionSettings()
    assert (settings.max_tokens, settings.context_budget_tokens) == (1536, 12800)
    assert settings.port == 9101
    monkeypatch.setenv("POLDER_FUSION_MAX_TOKENS", "512")
    assert FusionSettings().max_tokens == 512


def test_a_profile_max_tokens_over_a_different_file_value_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_config(
        tmp_path / "polder.yaml",
        "fusion:\n  maxTokens: 1024\n  contextBudgetTokens: 6000\n",
        monkeypatch,
    )
    _profile(tmp_path, monkeypatch, {"context_budget_tokens": 12800, "max_tokens": 1536})
    with caplog.at_level(logging.INFO, logger="polder_fusion.config"):
        log_profile_overrides(FusionSettings())
    lines = [r.getMessage() for r in caplog.records if r.name == "polder_fusion.config"]
    assert lines == [
        "profile example-ctx sets context_budget_tokens=12800 over polder.yaml's 6000",
        "profile example-ctx sets max_tokens=1536 over polder.yaml's 1024",
    ]


def test_no_max_tokens_line_when_the_environment_sets_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_config(tmp_path / "polder.yaml", "fusion:\n  maxTokens: 1024\n", monkeypatch)
    _profile(tmp_path, monkeypatch, {"max_tokens": 1536})
    monkeypatch.setenv("POLDER_FUSION_MAX_TOKENS", "2000")
    with caplog.at_level(logging.INFO, logger="polder_fusion.config"):
        log_profile_overrides(FusionSettings())
    assert [r for r in caplog.records if r.name == "polder_fusion.config"] == []


@pytest.mark.parametrize(
    "profile", ["apple-silicon-32gb", "apple-silicon-48gb", "apple-silicon-64gb"]
)
def test_the_shipped_16384_profiles_give_longer_answers(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv("POLDER_PROFILE", profile)
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES_DIR))
    settings = FusionSettings()
    assert (settings.context_budget_tokens, settings.max_tokens) == (12800, 1536)


@pytest.mark.parametrize("profile", ["cpu-16gb"])
def test_a_profile_without_the_block_keeps_the_default_answer_length(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv("POLDER_PROFILE", profile)
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES_DIR))
    assert FusionSettings().max_tokens == 1024


# --- how many answers at once (#529) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("wanted", "llama", "expected"),
    [
        (None, {"parallel": 2}, 1),  # The slots alone change nothing: the default stays 1.
        ("2", {"parallel": 2}, 2),
        ("2", {"parallel": 4}, 2),
        ("4", {"parallel": 2}, 2),
        ("2", {"backend": "cpu"}, 1),  # llama.cpp's own slots share one context.
        ("2", None, 1),
        ("2", "no profile", 2),
    ],
)
def test_answers_at_once_stay_within_the_slots_of_the_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wanted: str | None,
    llama: Any,
    expected: int,
) -> None:
    if wanted is not None:
        monkeypatch.setenv("POLDER_FUSION_MAX_CONCURRENT_ANSWERS", wanted)
    if llama != "no profile":
        header = {"id": "example-ctx", "role": "serving", **({"llama": llama} if llama else {})}
        (tmp_path / "example-ctx.yaml").write_text(
            yaml.safe_dump({"profile": header}), encoding="utf-8"
        )
        monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))
        monkeypatch.setenv("POLDER_PROFILE", "example-ctx")
    with caplog.at_level("INFO", logger="polder_fusion.config"):
        assert answer_limit(FusionSettings()) == expected
    logged = [r for r in caplog.records if r.getMessage() == "fusion_answer_limit"]
    assert [r.__dict__["max_concurrent_answers"] for r in logged] == [expected]
    lowered = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(lowered) == (1 if expected < int(wanted or 1) else 0)


def test_a_profile_can_allow_more_answers_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(tmp_path, monkeypatch, {"max_concurrent_answers": 2})
    assert FusionSettings().max_concurrent_answers == 2


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_CONCURRENT_ANSWERS", "0"),
        ("MAX_QUEUED_ANSWERS", "-1"),
        ("QUEUE_TIMEOUT_S", "0"),
        ("REQUEST_DEADLINE_S", "0"),
        ("REQUEST_DEADLINE_S", "inf"),
    ],
)
def test_invalid_queue_settings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(f"POLDER_FUSION_{name}", value)
    with pytest.raises(ValidationError):
        FusionSettings()
