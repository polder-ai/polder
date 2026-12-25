"""The shipped profiles against tools/models.yaml: do they fit the machine they select?

Reads profiles/ and profiles/community/ from the repository, so a new profile is covered as
soon as it exists. No hardware is probed. Run with:

    uv run pytest packages/sdk/tests/test_profile_fit.py -q
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from polder_sdk.model_fit import (
    FITS,
    NO_MODELS_REASON,
    SKIPPED,
    MachineMemory,
    check_fit,
    load_inventory,
    smallest_machine,
)
from polder_sdk.profile import load_profile

REPO_ROOT = Path(__file__).resolve().parents[3]
MODELS_YAML = REPO_ROOT / "tools" / "models.yaml"
RUN_ALL_YAML = REPO_ROOT / "tools" / "run-all.yaml"
PROFILE_FILES = sorted(
    [
        *(REPO_ROOT / "profiles").glob("*.yaml"),
        *(REPO_ROOT / "profiles" / "community").glob("*.yaml"),
    ]
)
PROFILE_IDS = [path.relative_to(REPO_ROOT).as_posix() for path in PROFILE_FILES]


def _load(path: Path):
    return load_profile(path.stem, directory=path.parent)


def test_there_are_profiles_to_check():
    assert PROFILE_FILES, "profiles/*.yaml not found; the tests below would check nothing"


@pytest.mark.parametrize("path", PROFILE_FILES, ids=PROFILE_IDS)
def test_every_profile_fits_the_smallest_machine_it_selects(path):
    profile = _load(path)
    machine = smallest_machine(profile)

    result = check_fit(profile, load_inventory(MODELS_YAML), machine)

    if result.status == SKIPPED and result.reason == NO_MODELS_REASON:
        return  # its models run on Ollama or in Hugging Face: nothing is counted yet
    assert result.status != SKIPPED, (
        f"{path.name}: the check cannot run because {result.reason}. State "
        "`match.memory_gb.min` (or `expect.unified_memory_gb_min`) and, for a profile with a "
        "graphics backend, `match.gpu_memory_gb_min` or `match.unified_memory: true`, so the "
        "smallest computer the profile selects is known."
    )
    assert result.status == FITS, (
        f"{path.name}: {result.message}. Raise the profile's memory rule, or pick smaller models."
    )


@pytest.mark.parametrize("path", PROFILE_FILES, ids=PROFILE_IDS)
def test_every_inference_model_has_a_context_figure(path):
    profile = _load(path)
    inference = profile.runtime.get("inference")
    if not isinstance(inference, dict) or "model" not in inference:
        pytest.skip(f"{path.name} names no inference model")
    models = {model.name: model for model in load_inventory(MODELS_YAML).models}

    model = models.get(inference["model"])

    assert model is not None, f"{path.name}: {inference['model']} is not a gguf entry"
    assert model.context_bytes_per_token > 0, (
        f"{model.name} needs `context_bytes_per_token` in tools/models.yaml: without it the "
        "memory check ignores the context of the inference server"
    )


def test_default_ctx_size_equals_run_all_inference_ctx_size():
    run_all = yaml.safe_load(RUN_ALL_YAML.read_text(encoding="utf-8"))

    assert (
        load_inventory(MODELS_YAML).allowances.default_ctx_size
        == run_all["services"]["inference"]["ctx_size"]
    )


# What Polder may use on a Mac, in GiB (owner decision for #280): the budget keeps the Mac usable
# for other apps. A 64 GB Mac keeps about 16 GB free, and 48 GB is also macOS's default Metal
# working-set limit of about 75%. The check counts the system reserve on top of the budget, so
# each profile must fit a unified-memory machine of budget + system_reserve_gb.
APPLE_BUDGETS_GIB = {
    "apple-silicon-16gb": 10,
    "apple-silicon-32gb": 20,
    "apple-silicon-48gb": 36,
    "apple-silicon-64gb": 48,
}


@pytest.mark.parametrize(("profile_id", "budget"), sorted(APPLE_BUDGETS_GIB.items()))
def test_an_apple_serving_profile_stays_within_its_memory_budget(profile_id, budget):
    inventory = load_inventory(MODELS_YAML)
    size = budget + inventory.allowances.system_reserve_gb
    machine = MachineMemory(memory_gb=size, gpu_memory_gb=size, gpu_unified=True)

    result = check_fit(
        load_profile(profile_id, directory=REPO_ROOT / "profiles"), inventory, machine
    )

    assert result.status == FITS, (
        f"{profile_id}: {result.message}. Its models need more than the {budget} GB budget "
        "plus the system reserve."
    )


# The CPU-only serving classes (#429) share one pool of system memory, so the whole of what Polder
# needs plus the system reserve has to fit the smallest computer each class selects. The budget is
# what Polder may take (model files, context, server overhead, and the stack), in GiB.
CPU_BUDGETS_GIB = {"cpu-16gb": 9, "cpu-32gb": 12, "cpu-48gb": 28}


@pytest.mark.parametrize(("profile_id", "budget"), sorted(CPU_BUDGETS_GIB.items()))
def test_a_cpu_serving_profile_fits_at_its_floor_and_stays_within_its_budget(profile_id, budget):
    inventory = load_inventory(MODELS_YAML)
    profile = load_profile(profile_id, directory=REPO_ROOT / "profiles")
    floor = smallest_machine(profile)

    at_floor = check_fit(profile, inventory, floor)
    within = MachineMemory(
        memory_gb=budget + inventory.allowances.system_reserve_gb,
        gpu_memory_gb=None,
        gpu_unified=False,
    )
    at_budget = check_fit(profile, inventory, within)

    assert profile.runtime["llama"]["backend"] == "cpu"
    assert at_floor.status == FITS, f"{profile_id}: {at_floor.message}"
    assert at_budget.status == FITS, (
        f"{profile_id}: {at_budget.message}. Its models need more than the {budget} GiB budget "
        "plus the system reserve."
    )
