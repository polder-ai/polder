"""Tests for profile contract v2: match rules, selection, state.json, and the CLI.

Every hardware report here is synthetic (no probe runs). The shipped-profile tests load
profiles/ (and profiles/community/) from the repository; everything else writes its own
profiles or state files to tmp_path. Run with:

    uv run pytest packages/sdk/tests/test_profile_selection.py -q
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from polder_sdk import profile as profile_mod
from polder_sdk.hardware import (
    CpuInfo,
    GpuInfo,
    HardwareReport,
    LlamaDevice,
    LlamaProbe,
    MemoryInfo,
)
from polder_sdk.profile import (
    FALLBACK_PROFILE_ID,
    SELECTION_WARNING_CODES,
    Profile,
    ProfileError,
    ProfileState,
    check_recorded_profile,
    evaluate_match,
    hardware_fingerprint,
    load_all_profiles,
    load_profile,
    machine_facts,
    read_profile_state,
    record_profile_state,
    select_profile,
    smaller_alternatives,
    state_file,
)

GIB = 1024**3
REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED_DIR = REPO_ROOT / "profiles"
COMMUNITY_DIR = SHIPPED_DIR / "community"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(SHIPPED_DIR))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("POLDER_PROFILE", raising=False)


# ---------------------------------------------------------------------------
# Fixture reports (synthetic)
# ---------------------------------------------------------------------------


def _gb(value: float) -> int:
    return int(value * GIB)


def mac(chip: str, memory_gb: int) -> HardwareReport:
    return HardwareReport(
        os="macos",
        platform="Darwin",
        arch="arm64",
        cpu=CpuInfo(name=chip, neon=True),
        memory=MemoryInfo(visible_bytes=_gb(memory_gb), installed_bytes=_gb(memory_gb)),
        gpus=[
            GpuInfo(
                source="system_profiler",
                name=chip,
                vendor="apple",
                shared_memory_bytes=_gb(memory_gb),
                unified_memory=True,
            )
        ],
    )


def ryzen_ai_max_windows(carve_out_gb: float = 32, installed_gb: float = 128) -> HardwareReport:
    """DXGI reports the carve-out as dedicated memory; nothing says "unified" directly."""
    visible = installed_gb - carve_out_gb - 0.4
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"),
        memory=MemoryInfo(visible_bytes=_gb(visible), installed_bytes=_gb(installed_gb)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon(TM) 8060S Graphics",
                vendor="amd",
                vendor_id="0x1002",
                dedicated_memory_bytes=_gb(carve_out_gb),
                shared_memory_bytes=_gb(visible / 2),
            )
        ],
    )


def ryzen_ai_max_linux_with_llama() -> HardwareReport:
    """Linux knows no installed memory and drm no GPU name; llama.cpp's Vulkan says uma: 1."""
    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"),
        memory=MemoryInfo(visible_bytes=_gb(95.5)),
        gpus=[
            GpuInfo(
                source="drm",
                vendor="amd",
                vendor_id="0x1002",
                dedicated_memory_bytes=_gb(32),
                shared_memory_bytes=_gb(47),
            )
        ],
        llama=LlamaProbe(
            server_path="llama-server",
            returncode=0,
            devices=[
                LlamaDevice(
                    id="Vulkan0",
                    backend="vulkan",
                    name="AMD Radeon(TM) 8060S Graphics",
                    total_bytes=_gb(108.6),
                    free_bytes=_gb(103),
                    unified_memory=True,
                )
            ],
        ),
    )


def nvidia_8gb_box() -> HardwareReport:
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="Intel(R) Core(TM) i7-12700"),
        memory=MemoryInfo(visible_bytes=_gb(31.8), installed_bytes=_gb(32)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="NVIDIA GeForce RTX 4060",
                vendor="nvidia",
                vendor_id="0x10de",
                dedicated_memory_bytes=_gb(8),
                shared_memory_bytes=_gb(15.9),
            )
        ],
    )


def cpu_only_laptop_12gb() -> HardwareReport:
    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="Intel(R) Core(TM) Example Laptop CPU @ 1.60GHz"),
        memory=MemoryInfo(visible_bytes=_gb(11.6)),
    )


def vm_without_gpu() -> HardwareReport:
    """A virtual display adapter (virtio) is no GPU a profile can target."""
    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="QEMU Virtual CPU version 2.5+"),
        memory=MemoryInfo(visible_bytes=_gb(15.6)),
        gpus=[GpuInfo(source="drm", vendor="unknown", vendor_id="0x1af4")],
    )


def cpu_only_pc(memory_gb: float) -> HardwareReport:
    """A Linux PC with no GPU at all and the given visible memory."""
    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="Intel(R) Core(TM) Example Desktop CPU @ 3.00GHz"),
        memory=MemoryInfo(visible_bytes=_gb(memory_gb)),
    )


def ryzen_8845hs_radeon_780m_64gb() -> HardwareReport:
    """A Windows laptop: Ryzen 7 8845HS, Radeon 780M iGPU, 64 GB installed, 4 GB carved out.

    The DXGI carve-out rule marks the iGPU as unified memory, so only the CPU name keeps it
    out of amd-unified-64gb. It is the hardware class of issue #429.
    """
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD Ryzen 7 8845HS w/ Radeon 780M Graphics"),
        memory=MemoryInfo(visible_bytes=_gb(59.8), installed_bytes=_gb(64)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon(TM) 780M Graphics",
                vendor="amd",
                vendor_id="0x1002",
                dedicated_memory_bytes=_gb(4),
                shared_memory_bytes=_gb(29.9),
            )
        ],
    )


def intel_mac(memory_gb: int) -> HardwareReport:
    """An Intel Mac with an AMD discrete GPU: no Apple Silicon profile applies."""
    return HardwareReport(
        os="macos",
        platform="Darwin",
        arch="x86_64",
        cpu=CpuInfo(name="Intel(R) Core(TM) i9-9980HK CPU @ 2.40GHz"),
        memory=MemoryInfo(visible_bytes=_gb(memory_gb), installed_bytes=_gb(memory_gb)),
        gpus=[
            GpuInfo(
                source="system_profiler",
                name="AMD Radeon Pro 5500M",
                vendor="amd",
                dedicated_memory_bytes=_gb(8),
            )
        ],
    )


def intel_arc_laptop(memory_gb: float) -> HardwareReport:
    """A Windows laptop with an Intel Arc iGPU."""
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="Intel(R) Core(TM) Ultra 7 155H"),
        memory=MemoryInfo(visible_bytes=_gb(memory_gb), installed_bytes=_gb(32)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="Intel(R) Arc(TM) Graphics",
                vendor="intel",
                vendor_id="0x8086",
                dedicated_memory_bytes=_gb(0.5),
                shared_memory_bytes=_gb(15.7),
            )
        ],
    )


def ryzen_desktop_with_small_igpu() -> HardwareReport:
    """AMD unified memory in the 64 GB range, but a desktop CPU with a 2-CU iGPU."""
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD Ryzen 9 7950X 16-Core Processor"),
        memory=MemoryInfo(visible_bytes=_gb(63.2), installed_bytes=_gb(64)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon(TM) Graphics",
                vendor="amd",
                dedicated_memory_bytes=_gb(0.5),
                shared_memory_bytes=_gb(31.6),
            )
        ],
    )


def ryzen_ai_max_windows_with_llama() -> HardwareReport:
    """The Windows Vulkan build prints no `uma` flag; its device heap exceeds the carve-out."""
    report = ryzen_ai_max_windows()
    report.llama = LlamaProbe(
        server_path="llama-server",
        returncode=0,
        devices=[
            LlamaDevice(
                id="Vulkan0",
                backend="vulkan",
                name="AMD Radeon(TM) 8060S Graphics",
                total_bytes=_gb(108.6),
                free_bytes=_gb(103),
            )
        ],
    )
    return report


def discrete_radeon_box(with_llama: bool = False) -> HardwareReport:
    """An AMD card with 24 GB of its own VRAM: not unified, with or without llama.cpp."""
    report = HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"),  # isolates the GPU rules
        memory=MemoryInfo(visible_bytes=_gb(95.8), installed_bytes=_gb(96)),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon RX 7900 XTX",
                vendor="amd",
                dedicated_memory_bytes=_gb(24),
                shared_memory_bytes=_gb(47.9),
            )
        ],
    )
    if with_llama:
        report.llama = LlamaProbe(
            server_path="llama-server",
            returncode=0,
            devices=[
                LlamaDevice(
                    id="Vulkan0",
                    backend="vulkan",
                    name="AMD Radeon RX 7900 XTX",
                    total_bytes=_gb(24),
                    free_bytes=_gb(23),
                )
            ],
        )
    return report


FIXTURES = {
    "m-series-8gb": mac("Apple M1", 8),
    "m-series-16gb": mac("Apple M2", 16),
    "m-series-18gb": mac("Apple M3 Pro", 18),
    "m-series-24gb": mac("Apple M4", 24),
    "m-series-32gb": mac("Apple M2 Max", 32),
    "m-series-36gb": mac("Apple M3 Pro", 36),
    "m-series-48gb": mac("Apple M4 Pro", 48),
    "m-series-64gb": mac("Apple M2 Max", 64),
    "m-series-96gb": mac("Apple M2 Ultra", 96),
    "m-series-128gb": mac("Apple M4 Max", 128),
    "m-series-192gb": mac("Apple M2 Ultra", 192),
    "ryzen-ai-max-windows": ryzen_ai_max_windows(),
    "ryzen-ai-max-linux-llama": ryzen_ai_max_linux_with_llama(),
    "ryzen-ai-max-windows-llama": ryzen_ai_max_windows_with_llama(),
    "discrete-radeon": discrete_radeon_box(),
    "discrete-radeon-llama": discrete_radeon_box(with_llama=True),
    "ryzen-ai-max-96gb-carve-out": ryzen_ai_max_windows(carve_out_gb=96),
    "nvidia-8gb": nvidia_8gb_box(),
    "cpu-only-12gb": cpu_only_laptop_12gb(),
    "vm-no-gpu": vm_without_gpu(),
    "ryzen-desktop-igpu": ryzen_desktop_with_small_igpu(),
    "cpu-only-16gb": cpu_only_pc(15.6),
    "cpu-only-29gb": cpu_only_pc(29.9),
    "cpu-only-30gb": cpu_only_pc(30.0),
    "cpu-only-32gb": cpu_only_pc(31.4),
    "cpu-only-45gb": cpu_only_pc(45.9),
    "cpu-only-46gb": cpu_only_pc(46.0),
    "cpu-only-47gb": cpu_only_pc(46.1),
    "cpu-only-64gb": cpu_only_pc(62.8),
    "cpu-only-256gb": cpu_only_pc(250.0),
    "ryzen-8845hs-radeon-780m-64gb": ryzen_8845hs_radeon_780m_64gb(),
    "intel-mac-32gb": intel_mac(32),
    "intel-arc-laptop-32gb": intel_arc_laptop(31.5),
}


def shipped() -> list[Profile]:
    return load_all_profiles()


def with_community(monkeypatch) -> list[Profile]:
    profiles = shipped()
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(COMMUNITY_DIR))
    profiles += load_all_profiles()
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(SHIPPED_DIR))
    return profiles


# ---------------------------------------------------------------------------
# Selection on the fixture reports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("m-series-8gb", "cpu-16gb"),
        ("m-series-16gb", "apple-silicon-16gb"),
        ("m-series-18gb", "apple-silicon-16gb"),
        ("m-series-24gb", "apple-silicon-16gb"),
        ("m-series-32gb", "apple-silicon-32gb"),
        ("m-series-36gb", "apple-silicon-32gb"),
        ("m-series-48gb", "apple-silicon-48gb"),
        ("m-series-64gb", "apple-silicon-64gb"),
        ("m-series-96gb", "apple-silicon-64gb"),
        ("m-series-128gb", "apple-silicon-64gb"),
        ("m-series-192gb", "apple-silicon-64gb"),
        ("ryzen-ai-max-windows", "amd-unified-64gb"),
        ("ryzen-ai-max-linux-llama", "amd-unified-64gb"),
        ("ryzen-ai-max-windows-llama", "amd-unified-64gb"),
        ("discrete-radeon", "cpu-48gb"),
        ("discrete-radeon-llama", "cpu-48gb"),
        # 128 GB installed, 96 GB carved out for the iGPU: 31.6 GB visible, below amd-unified-64gb
        ("ryzen-ai-max-96gb-carve-out", "cpu-32gb"),
        ("nvidia-8gb", "cpu-32gb"),
        ("cpu-only-12gb", "cpu-16gb"),
        ("vm-no-gpu", "cpu-16gb"),
        ("ryzen-desktop-igpu", "cpu-48gb"),
        # The CPU-only classes (#429)
        ("cpu-only-16gb", "cpu-16gb"),
        ("cpu-only-29gb", "cpu-16gb"),
        ("cpu-only-30gb", "cpu-32gb"),
        ("cpu-only-32gb", "cpu-32gb"),
        ("cpu-only-45gb", "cpu-32gb"),
        ("cpu-only-46gb", "cpu-32gb"),
        ("cpu-only-47gb", "cpu-48gb"),
        ("cpu-only-64gb", "cpu-48gb"),
        ("cpu-only-256gb", "cpu-48gb"),
        ("ryzen-8845hs-radeon-780m-64gb", "cpu-48gb"),
        ("intel-mac-32gb", "cpu-32gb"),
        ("intel-arc-laptop-32gb", "cpu-32gb"),
    ],
)
def test_the_shipped_profiles_pick_the_expected_class(fixture, expected):
    selection = select_profile(FIXTURES[fixture], shipped())

    assert selection.profile_id == expected
    assert selection.profile_to_use == expected
    assert not selection.needs_confirmation
    assert selection.reason.startswith(f"Recommended: {expected}. This computer has ")
    assert ", so " in selection.reason


CPU_CLASSES = ("cpu-32gb", "cpu-48gb")


@pytest.mark.parametrize("fixture", sorted(f for f in FIXTURES if f.startswith("m-series")))
def test_an_apple_silicon_mac_is_never_a_candidate_for_a_cpu_class(fixture):
    selection = select_profile(FIXTURES[fixture], shipped())

    assert not {c.profile_id for c in selection.candidates} & set(CPU_CLASSES)
    assert not {c.profile_id for c in smaller_alternatives(FIXTURES[fixture], shipped())} & set(
        CPU_CLASSES
    )


@pytest.mark.parametrize(
    "fixture",
    ["ryzen-ai-max-windows", "ryzen-ai-max-linux-llama", "ryzen-ai-max-windows-llama"],
)
def test_a_ryzen_ai_max_keeps_its_own_profile_over_the_cpu_classes(fixture):
    selection = select_profile(FIXTURES[fixture], shipped())
    scores = {c.profile_id: c.score for c in selection.candidates}

    assert selection.profile_id == "amd-unified-64gb"
    assert scores["amd-unified-64gb"] > scores["cpu-48gb"] > scores["cpu-16gb"]


def test_the_radeon_780m_laptop_of_issue_429_gets_the_large_cpu_class():
    selection = select_profile(FIXTURES["ryzen-8845hs-radeon-780m-64gb"], shipped())

    assert machine_facts(FIXTURES["ryzen-8845hs-radeon-780m-64gb"]).gpus[0].unified is True
    assert selection.profile_id == "cpu-48gb"
    assert not selection.fallback
    assert selection.reason.startswith("Recommended: cpu-48gb. This computer has 60 GB of memory")
    assert ", so it runs a large language model on the processor" in selection.reason
    assert not any("meant for at least" in warning for warning in selection.warnings)


def test_a_cpu_class_names_the_next_larger_one_it_just_misses():
    selection = select_profile(FIXTURES["cpu-only-29gb"], shipped())

    assert selection.profile_id == FALLBACK_PROFILE_ID
    assert any(
        warning.startswith("cpu-32gb fits this computer except for its memory")
        for warning in selection.warnings
    )


def test_the_cpu_classes_are_smaller_alternatives_on_a_bigger_computer():
    facts = [c.profile_id for c in smaller_alternatives(FIXTURES["cpu-only-64gb"], shipped())]

    assert facts == ["cpu-32gb"]


def test_a_16_gb_mac_gets_the_apple_silicon_profile_and_says_why():
    selection = select_profile(FIXTURES["m-series-16gb"], shipped())

    assert selection.reason.startswith(
        "Recommended: apple-silicon-16gb. This computer has 16 GB of memory and a graphics "
        "processor that shares that memory (Apple M2), so it runs"
    )


def test_an_8_gb_mac_falls_back_and_hears_about_the_profile_it_misses():
    selection = select_profile(FIXTURES["m-series-8gb"], shipped())

    assert selection.profile_id == FALLBACK_PROFILE_ID
    assert any(
        "cpu-16gb is meant for at least 16 GB of memory and this computer shows 8 GB" in warning
        for warning in selection.warnings
    )
    assert any(
        warning.startswith("apple-silicon-16gb fits this computer except for its memory")
        for warning in selection.warnings
    )


@pytest.mark.parametrize(
    "fixture",
    [
        "m-series-16gb",
        "m-series-18gb",
        "m-series-24gb",
        "m-series-32gb",
        "m-series-36gb",
        "m-series-48gb",
        "m-series-64gb",
        "m-series-96gb",
        "m-series-128gb",
        "m-series-192gb",
    ],
)
def test_a_mac_with_a_profile_hears_about_no_near_miss(fixture):
    """A profile that misses only because of its memory max is no near miss, and a larger
    profile's floor is not one either: the chosen profile is the most specific one."""
    selection = select_profile(FIXTURES[fixture], shipped())

    assert not any("fits this computer except for its memory" in w for w in selection.warnings)


def test_an_8_gb_mac_hears_only_about_the_nearest_profile_above_it():
    selection = select_profile(FIXTURES["m-series-8gb"], shipped())

    near = [w for w in selection.warnings if "fits this computer except for its memory" in w]
    assert len(near) == 1
    assert near[0].startswith("apple-silicon-16gb fits")


def test_a_near_miss_with_no_more_rules_than_the_choice_is_not_mentioned():
    chosen = Profile(id="chosen", role="serving", match={"os": "macos", "arch": "arm64"})
    flat = Profile(id="flat", role="serving", match={"os": "macos", "memory_gb": {"min": 64}})
    above = Profile(
        id="above",
        role="serving",
        match={"os": "macos", "arch": "arm64", "memory_gb": {"min": 64}},
    )

    selection = select_profile(FIXTURES["m-series-16gb"], [chosen, flat, above])

    assert selection.profile_id == "chosen"
    assert [w.split()[0] for w in selection.warnings if "except for its memory" in w] == ["above"]


def test_the_reason_names_memory_and_the_gpu_for_a_unified_amd_machine():
    selection = select_profile(FIXTURES["ryzen-ai-max-windows"], shipped())

    assert selection.reason.startswith(
        "Recommended: amd-unified-64gb. This computer has 96 GB of memory and a graphics "
        "processor that shares that memory (AMD Radeon(TM) 8060S Graphics), so it runs the "
        "language model"
    )
    assert any("--with-llama" in warning for warning in selection.warnings)


def test_the_reason_names_a_discrete_gpu_with_its_own_memory():
    selection = select_profile(FIXTURES["nvidia-8gb"], shipped())

    assert (
        "This computer has 32 GB of memory and a graphics processor with 8 GB of its own "
        "memory (NVIDIA GeForce RTX 4060), so it runs a larger language model on the processor"
    ) in selection.reason


def test_a_machine_without_a_gpu_is_told_so():
    selection = select_profile(FIXTURES["vm-no-gpu"], shipped())

    assert "and no graphics processor Polder can use, so" in selection.reason


def test_below_the_fallback_memory_there_is_a_warning():
    selection = select_profile(FIXTURES["cpu-only-12gb"], shipped())

    assert selection.profile_id == FALLBACK_PROFILE_ID
    assert "This computer has 12 GB of memory" in selection.reason
    assert any(
        "cpu-16gb is meant for at least 16 GB of memory and this computer shows 12 GB" in warning
        for warning in selection.warnings
    )


def test_enough_memory_gives_no_memory_warning():
    selection = select_profile(FIXTURES["nvidia-8gb"], shipped())

    assert not any("meant for at least" in warning for warning in selection.warnings)


def test_a_large_carve_out_names_the_profile_it_almost_matched():
    selection = select_profile(FIXTURES["ryzen-ai-max-96gb-carve-out"], shipped())

    assert any(
        warning.startswith(
            "amd-unified-64gb fits this computer except for its memory: it is for 64-128 GB"
        )
        for warning in selection.warnings
    )


def test_a_desktop_ryzen_igpu_does_not_count_as_the_unified_class():
    facts = machine_facts(FIXTURES["ryzen-desktop-igpu"])
    amd = load_profile("amd-unified-64gb")

    matched, failed = evaluate_match(amd.match, facts)

    assert facts.gpus[0].unified is True  # the carve-out rule sees the iGPU
    assert failed == ["cpu_contains"]
    assert "unified_memory" in matched


def test_ingest_selection_only_considers_ingest_profiles():
    on_mac = select_profile(FIXTURES["m-series-36gb"], shipped(), role="ingest")
    on_vm = select_profile(FIXTURES["vm-no-gpu"], shipped(), role="ingest")

    assert on_mac.profile_id == "apple-silicon-36gb"
    assert on_vm.profile_id is None
    assert on_vm.profile_to_use is None
    assert "Choose one with --profile <id>" in on_vm.reason


def test_without_any_matching_profile_the_fallback_is_used_with_a_warning():
    picky = Profile(id="picky", role="serving", match={"os": "windows"})
    fallback = Profile(id=FALLBACK_PROFILE_ID, role="serving", match={"os": "linux"})

    selection = select_profile(FIXTURES["m-series-16gb"], [picky, fallback])

    assert selection.profile_id == FALLBACK_PROFILE_ID
    assert selection.fallback
    assert any("no profile matches" in warning for warning in selection.warnings)


# ---------------------------------------------------------------------------
# Specificity and ties
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["serving", "ingest"])
@pytest.mark.parametrize("fixture", sorted(FIXTURES))
def test_no_two_shipped_profiles_tie(monkeypatch, fixture, role):
    """CI guard: a new profile must not match a hardware class as well as an existing one."""
    for profiles in (shipped(), with_community(monkeypatch)):
        selection = select_profile(FIXTURES[fixture], profiles, role=role)

        assert selection.ties == [], f"{fixture} ({role}): {selection.warnings}"


def test_a_tie_is_reported_and_the_first_id_wins():
    first = Profile(id="b-profile", role="serving", match={"os": "macos"})
    second = Profile(id="a-profile", role="serving", match={"arch": "arm64"})

    selection = select_profile(FIXTURES["m-series-16gb"], [first, second])

    assert selection.ties == ["a-profile", "b-profile"]
    assert selection.profile_id == "a-profile"
    assert any("match this computer equally well" in warning for warning in selection.warnings)


def test_the_most_specific_profile_wins():
    broad = Profile(id="broad", role="serving", match={"os": "macos"})
    narrow = Profile(
        id="narrow", role="serving", match={"os": "macos", "memory_gb": {"min": 8, "max": 24}}
    )

    selection = select_profile(FIXTURES["m-series-16gb"], [broad, narrow])

    assert selection.profile_id == "narrow"
    assert [(c.profile_id, c.score) for c in selection.candidates] == [("narrow", 3), ("broad", 1)]


# ---------------------------------------------------------------------------
# Match rules
# ---------------------------------------------------------------------------


def test_gpu_rules_must_hold_for_one_and_the_same_gpu():
    report = nvidia_8gb_box()
    report.gpus.append(
        GpuInfo(
            source="dxgi",
            name="Intel(R) UHD Graphics",
            vendor="intel",
            dedicated_memory_bytes=_gb(0.1),
            shared_memory_bytes=_gb(15.8),
        )
    )
    report.memory.installed_bytes = _gb(32)
    report.memory.visible_bytes = _gb(31.7)
    facts = machine_facts(report)

    matched, failed = evaluate_match({"gpu_vendor": "nvidia", "unified_memory": True}, facts)

    assert matched == ["gpu_vendor", "unified_memory"]  # nvidia exists, a unified GPU exists
    assert failed == ["gpu"]  # but they are not the same GPU


def test_gpu_vendor_none_matches_only_without_a_usable_gpu():
    rule = {"gpu_vendor": "none"}

    assert evaluate_match(rule, machine_facts(vm_without_gpu())) == (["gpu_vendor"], [])
    assert evaluate_match(rule, machine_facts(nvidia_8gb_box())) == ([], ["gpu_vendor"])


def test_backends_come_from_llama_cpp_when_it_was_probed():
    report = nvidia_8gb_box()
    report.llama = LlamaProbe(server_path="llama-server", returncode=0, devices=[])

    facts = machine_facts(report)
    selection = select_profile(report, shipped())

    assert facts.backends == {"cpu"}
    assert facts.backends_probed
    assert any("lists no graphics device" in warning for warning in selection.warnings)


def test_backends_are_inferred_without_llama_cpp():
    assert machine_facts(mac("Apple M3 Pro", 36)).backends == {"cpu", "metal"}
    assert machine_facts(nvidia_8gb_box()).backends == {"cpu", "vulkan", "cuda"}
    assert machine_facts(vm_without_gpu()).backends == {"cpu"}


def test_memory_bounds_have_slack_below_and_none_above():
    facts = machine_facts(cpu_only_laptop_12gb())  # 11.6 GB visible

    assert evaluate_match({"memory_gb": {"min": 13}}, facts)[1] == []
    assert evaluate_match({"memory_gb": {"min": 14}}, facts)[1] == ["memory_gb.min"]
    assert evaluate_match({"memory_gb": {"max": 11}}, facts)[1] == ["memory_gb.max"]


@pytest.mark.parametrize(
    ("match", "message"),
    [
        ({"gpu": "amd"}, "unknown key match.gpu"),
        ({"os": "darwin"}, "match.os must be a name or a list"),
        ({"gpu_vendor": ["amd", "matrox"]}, "match.gpu_vendor"),
        ({"backends": "vulkan"}, "match.backends must be a list"),
        ({"memory_gb": {"min": 64, "max": 32}}, "min is larger than max"),
        ({"memory_gb": {"minimum": 64}}, "mapping with min and/or max"),
        ({"unified_memory": "yes"}, "true or false"),
        ({"platform": "macOS"}, "match.platform"),
    ],
)
def test_an_invalid_match_block_stops_the_profile_from_loading(
    tmp_path, monkeypatch, match, message
):
    document = {"profile": {"id": "example-v2", "role": "serving", "match": match}}
    (tmp_path / "example-v2.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))

    with pytest.raises(ProfileError, match=message):
        load_profile("example-v2")


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"model": ""}, "inference.model"),
        ({"ctx_size": 0}, "inference.ctx_size"),
        ({"ctx_size": "8192"}, "inference.ctx_size"),
        ({"context": 8192}, "unknown key inference.context"),
        ({}, "inference"),
    ],
)
def test_an_invalid_inference_block_stops_the_profile_from_loading(
    tmp_path, monkeypatch, block, message
):
    document = {"profile": {"id": "example-v2", "role": "serving", "inference": block}}
    (tmp_path / "example-v2.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))

    with pytest.raises(ProfileError, match=message):
        load_profile("example-v2")


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"context_budget_tokens": 0}, "fusion.context_budget_tokens"),
        ({"context_budget_tokens": "12800"}, "fusion.context_budget_tokens"),
        ({"context_budget_tokens": True}, "fusion.context_budget_tokens"),
        ({"max_tokens": 0}, "fusion.max_tokens"),
        ({"max_tokens": "1536"}, "fusion.max_tokens"),
        ({"max_tokens": 1.5}, "fusion.max_tokens"),
        ({"max_concurrent_answers": 0}, "fusion.max_concurrent_answers"),
        ({"temperature": 0.3}, "unknown key fusion.temperature"),
        ({}, "fusion"),
        ([12800], "fusion"),
    ],
)
def test_an_invalid_fusion_block_stops_the_profile_from_loading(
    tmp_path, monkeypatch, block, message
):
    document = {"profile": {"id": "example-v2", "role": "serving", "fusion": block}}
    (tmp_path / "example-v2.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))

    with pytest.raises(ProfileError, match=message):
        load_profile("example-v2")


def test_the_fusion_block_is_a_runtime_block():
    loaded = load_profile("apple-silicon-32gb")

    assert loaded.runtime["fusion"] == {"context_budget_tokens": 12800, "max_tokens": 1536}


def test_a_v1_profile_still_loads_and_keeps_its_runtime_blocks(tmp_path, monkeypatch):
    document = {
        "profile": {
            "id": "example-v1",
            "role": "ingest",
            "match": {"platform": "Linux", "cpu_contains": "AMD"},
            "expect": {"unified_memory_gb_min": 96},
            "llama": {"backend": "vulkan"},
        }
    }
    (tmp_path / "example-v1.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(tmp_path))

    loaded = load_profile("example-v1")

    assert loaded.match == {"platform": "Linux", "cpu_contains": "AMD"}
    assert loaded.runtime["llama"] == {"backend": "vulkan"}
    assert loaded.reason == ""
    assert "reason" not in loaded.runtime


def test_the_inference_block_is_a_runtime_block():
    loaded = load_profile("cpu-16gb")

    assert loaded.runtime["inference"] == {"model": "qwen3.5-4b-q4_k_m", "ctx_size": 8192}
    assert loaded.reason


# ---------------------------------------------------------------------------
# Fingerprint and state.json
# ---------------------------------------------------------------------------


def test_the_fingerprint_ignores_memory_noise_and_follows_real_changes():
    base = cpu_only_laptop_12gb()
    noisy = cpu_only_laptop_12gb()
    noisy.memory.visible_bytes = _gb(11.7)
    upgraded = cpu_only_laptop_12gb()
    upgraded.memory.visible_bytes = _gb(31.4)

    assert hardware_fingerprint(base) == hardware_fingerprint(noisy)
    assert hardware_fingerprint(base) != hardware_fingerprint(upgraded)
    assert hardware_fingerprint(base).startswith("sha256:")


def test_the_state_file_lives_in_the_data_dir_or_the_checkout(tmp_path):
    assert state_file({"POLDER_DATA_DIR": str(tmp_path / "d")}) == tmp_path / "d" / "state.json"
    assert state_file({}, root=tmp_path) == tmp_path / "data" / "state.json"


def test_recording_keeps_other_entries_and_writes_the_fingerprint(tmp_path):
    path = tmp_path / "data" / "state.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"ports": {"api": 3000}}), encoding="utf-8")
    report = mac("Apple M3 Pro", 36)

    record_profile_state(
        "apple-silicon-32gb",
        report,
        chosen="auto",
        path=path,
        now=datetime(2026, 11, 14, 9, 30, tzinfo=UTC),
    )

    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["ports"] == {"api": 3000}
    assert document["profile"]["id"] == "apple-silicon-32gb"
    assert document["profile"]["chosen"] == "auto"
    assert document["profile"]["recorded_at"] == "2026-11-14T09:30:00+00:00"
    assert document["profile"]["hardware_fingerprint"] == hardware_fingerprint(report)
    assert document["profile"]["hardware"]["memory_gb"] == 36
    state = read_profile_state(path)
    assert state is not None
    assert state.profile_id == "apple-silicon-32gb"
    assert not list(path.parent.glob("*.tmp"))


def test_a_corrupt_state_file_is_reported_and_left_alone(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ProfileError, match="not readable JSON"):
        read_profile_state(path)
    with pytest.raises(ProfileError, match="not readable JSON"):
        record_profile_state("cpu-16gb", mac("Apple M2", 16), path=path)
    assert path.read_text(encoding="utf-8") == "{not json"


def test_no_state_file_means_nothing_recorded(tmp_path):
    assert read_profile_state(tmp_path / "missing.json") is None


def _state_for(report: HardwareReport, profile_id: str, tmp_path: Path) -> ProfileState:
    path = tmp_path / "state.json"
    record_profile_state(profile_id, report, path=path)
    state = read_profile_state(path)
    assert state is not None
    return state


def test_a_hardware_change_proposes_but_does_not_switch(tmp_path):
    state = _state_for(mac("Apple M2", 16), "cpu-16gb", tmp_path)

    selection = select_profile(mac("Apple M2", 36), shipped(), state=state)

    assert selection.profile_id == "apple-silicon-32gb"  # the proposal
    assert selection.current_profile_id == "cpu-16gb"
    assert selection.needs_confirmation
    assert selection.profile_to_use is None
    assert selection.hardware_changes == ["memory 16 GB -> 36 GB"]
    assert any("Polder keeps cpu-16gb" in warning for warning in selection.warnings)


def test_a_hardware_change_that_keeps_the_same_profile_needs_no_confirmation(tmp_path):
    # Recorded with a 96 GB carve-out (32 GB visible); now 32 GB carve-out (96 GB visible).
    state = _state_for(ryzen_ai_max_windows(carve_out_gb=96), "amd-unified-64gb", tmp_path)

    selection = select_profile(ryzen_ai_max_windows(), shipped(), state=state)

    assert selection.profile_id == "amd-unified-64gb"
    assert not selection.needs_confirmation
    assert selection.profile_to_use == "amd-unified-64gb"
    assert selection.hardware_changed
    assert "memory 32 GB -> 96 GB" in selection.hardware_changes
    assert len(selection.notices) == 1
    notice = selection.notices[0]
    assert "hardware changed since amd-unified-64gb was chosen" in notice
    assert "memory 32 GB -> 96 GB" in notice
    assert "amd-unified-64gb still fits and stays" in notice
    assert not any("Polder keeps" in warning for warning in selection.warnings)
    assert not any("hardware changed" in warning for warning in selection.warnings)
    # The same notice as a code with its values, for a page in another language (#261).
    [detail] = selection.notice_details
    assert detail["code"] == "hardware_changed_kept"
    assert detail["text"] == notice
    assert detail["params"]["profile"] == "amd-unified-64gb"
    assert {"field": "memory_gb", "before": 32, "after": 96} in detail["params"]["changes"]
    assert selection.to_dict()["notice_details"] == [detail]


def test_a_hardware_change_the_recorded_profile_no_longer_fits_needs_confirmation(tmp_path):
    state = _state_for(ryzen_ai_max_windows(), "amd-unified-64gb", tmp_path)

    selection = select_profile(ryzen_ai_max_windows(carve_out_gb=96), shipped(), state=state)

    assert selection.profile_id == "cpu-32gb"
    assert selection.needs_confirmation
    assert selection.profile_to_use is None
    assert selection.hardware_changed
    assert selection.notices == []
    assert any("Polder keeps amd-unified-64gb" in warning for warning in selection.warnings)


def test_a_kept_profile_still_shows_the_warnings_that_apply(tmp_path):
    state = _state_for(cpu_only_laptop_12gb(), FALLBACK_PROFILE_ID, tmp_path)
    grown = cpu_only_laptop_12gb()
    grown.memory.visible_bytes = _gb(13.6)

    selection = select_profile(grown, shipped(), state=state)

    assert selection.profile_to_use == FALLBACK_PROFILE_ID
    assert not selection.needs_confirmation
    assert selection.notices
    assert any("meant for at least 16 GB" in warning for warning in selection.warnings)


def test_a_kept_fallback_is_not_said_to_fit(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / f"{FALLBACK_PROFILE_ID}.yaml").write_text(
        yaml.safe_dump(
            {"profile": {"id": FALLBACK_PROFILE_ID, "role": "serving", "match": {"os": "macos"}}}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    state = _state_for(cpu_only_laptop_12gb(), FALLBACK_PROFILE_ID, tmp_path)
    grown = cpu_only_laptop_12gb()
    grown.memory.visible_bytes = _gb(31.4)

    selection = select_profile(grown, load_all_profiles(), state=state)

    assert selection.fallback
    assert selection.profile_to_use == FALLBACK_PROFILE_ID
    assert selection.notices == [
        f"This computer's hardware changed since {FALLBACK_PROFILE_ID} was chosen "
        f"(memory 12 GB -> 31 GB); {FALLBACK_PROFILE_ID} is still the fallback and stays."
    ]
    [detail] = selection.notice_details
    assert detail["code"] == "hardware_changed_fallback_kept"
    assert detail["params"]["profile"] == FALLBACK_PROFILE_ID


def test_the_same_hardware_reports_no_hardware_change(tmp_path):
    report = ryzen_ai_max_windows()
    state = _state_for(report, "amd-unified-64gb", tmp_path)

    selection = select_profile(report, shipped(), state=state)

    assert not selection.hardware_changed
    assert selection.notices == []
    assert selection.notice_details == []


def test_the_same_hardware_keeps_the_recorded_choice(tmp_path):
    report = mac("Apple M3 Pro", 36)
    state = _state_for(report, "cpu-16gb", tmp_path)

    selection = select_profile(report, shipped(), state=state)

    assert not selection.needs_confirmation
    assert selection.profile_id == "apple-silicon-32gb"
    assert selection.profile_to_use == "cpu-16gb"
    assert any("Choose it explicitly to switch" in warning for warning in selection.warnings)


def test_a_recorded_profile_that_no_longer_exists_needs_a_choice(tmp_path):
    report = mac("Apple M3 Pro", 36)
    state = _state_for(report, "removed-profile", tmp_path)

    selection = select_profile(report, shipped(), state=state)

    assert selection.needs_confirmation
    assert selection.profile_to_use is None


def test_a_recorded_ingest_profile_is_kept_on_the_same_hardware(tmp_path):
    report = mac("Apple M3 Pro", 36)
    state = _state_for(report, "apple-silicon-36gb", tmp_path)

    selection = select_profile(report, shipped(), state=state)

    assert selection.profile_to_use == "apple-silicon-36gb"


def test_check_recorded_profile_warns_only_on_a_change(tmp_path):
    state = _state_for(ryzen_ai_max_windows(), "amd-unified-64gb", tmp_path)

    assert check_recorded_profile("amd-unified-64gb", ryzen_ai_max_windows(), state) is None
    warning = check_recorded_profile(
        "amd-unified-64gb", ryzen_ai_max_windows(carve_out_gb=64), state
    )
    assert warning is not None
    assert "memory 96 GB -> 64 GB" in warning
    assert "it stays active" in warning


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _fake_detect(report: HardwareReport):
    calls: list[object] = []

    def detect(*, llama_server=None):
        calls.append(llama_server)
        return report

    return detect, calls


def test_cli_select_prints_the_recommendation(capsys):
    detect, calls = _fake_detect(ryzen_ai_max_windows())

    rc = profile_mod.main(["select"], detect=detect)

    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("Recommended: amd-unified-64gb. This computer has 96 GB")
    assert "Matching profiles: amd-unified-64gb" in out
    assert calls == [None]


def test_cli_select_json_and_with_llama(capsys, tmp_path):
    detect, calls = _fake_detect(mac("Apple M3 Pro", 36))

    rc = profile_mod.main(
        ["select", "--json", "--with-llama", str(tmp_path / "llama-server")], detect=detect
    )

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["profile_id"] == "apple-silicon-32gb"
    assert data["profile_to_use"] == "apple-silicon-32gb"
    assert data["needs_confirmation"] is False
    assert data["state_file"] == str(tmp_path / "data" / "state.json")
    assert calls == [tmp_path / "llama-server"]


def test_cli_record_then_select_after_a_hardware_change_exits_2(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(profile_mod, "_is_windows", lambda: False)
    detect_old, _ = _fake_detect(mac("Apple M2", 16))
    detect_new, _ = _fake_detect(mac("Apple M2", 36))

    assert profile_mod.main(["record", "cpu-16gb", "--chosen", "auto"], detect=detect_old) == 0
    assert (tmp_path / "data" / "state.json").is_file()
    capsys.readouterr()

    rc = profile_mod.main(["select"], detect=detect_new)

    out = capsys.readouterr().out
    assert rc == 2
    assert "Current: cpu-16gb" in out
    assert "Not switched. To use the recommendation: python3 tools/setup.py --profile" in out


def test_cli_select_after_a_change_that_keeps_the_profile_exits_0(capsys):
    detect_old, _ = _fake_detect(ryzen_ai_max_windows(carve_out_gb=96))
    detect_new, _ = _fake_detect(ryzen_ai_max_windows())
    assert profile_mod.main(["record", "amd-unified-64gb"], detect=detect_old) == 0
    capsys.readouterr()

    rc = profile_mod.main(["select"], detect=detect_new)

    out = capsys.readouterr().out
    assert rc == 0
    assert "Current: amd-unified-64gb" in out
    assert "Not switched" not in out
    notice_lines = [line for line in out.splitlines() if "hardware changed since" in line]
    assert len(notice_lines) == 1
    assert "memory 32 GB -> 96 GB" in notice_lines[0]
    assert "WARNING" not in notice_lines[0]

    rc = profile_mod.main(["select", "--json"], detect=detect_new)

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["needs_confirmation"] is False
    assert data["profile_to_use"] == "amd-unified-64gb"
    assert data["hardware_changed"] is True
    assert "memory 32 GB -> 96 GB" in data["hardware_changes"]
    assert len(data["notices"]) == 1
    assert "amd-unified-64gb still fits and stays" in data["notices"][0]


def test_cli_record_refuses_an_unknown_profile(capsys):
    detect, _ = _fake_detect(mac("Apple M2", 16))

    assert profile_mod.main(["record", "no-such-profile"], detect=detect) == 1
    assert "unknown profile 'no-such-profile'" in capsys.readouterr().err


@pytest.mark.parametrize("fixture", ["discrete-radeon", "discrete-radeon-llama"])
def test_a_discrete_card_fails_only_the_unified_memory_rule(fixture):
    facts = machine_facts(FIXTURES[fixture])

    _, failed = evaluate_match(load_profile("amd-unified-64gb").match, facts)

    assert facts.gpus[0].unified is None
    assert failed == ["unified_memory"]


def test_unified_memory_comes_from_the_hardware_module_and_the_report_is_left_alone():
    report = ryzen_ai_max_windows()
    assert report.gpus[0].unified_memory is None

    facts = machine_facts(report)

    assert facts.gpus[0].unified is True  # hardware.infer_unified_memory, on a copy
    assert report.gpus[0].unified_memory is None
    assert report.gpus[0].unified_memory_source is None


def test_a_uma_0_from_llama_cpp_outranks_the_carve_out_inference():
    report = ryzen_ai_max_windows_with_llama()
    assert report.llama is not None
    report.llama.devices[0].unified_memory = False

    # The inference is undone, and the device's reported value applies to its GPU.
    assert machine_facts(report).gpus[0].unified is False
    assert select_profile(report, shipped()).profile_id == "cpu-48gb"


# ---------------------------------------------------------------------------
# select --report FILE: a saved hardware report instead of this computer
# ---------------------------------------------------------------------------


def _write_report(tmp_path: Path, report: HardwareReport, name: str = "report.json") -> Path:
    path = tmp_path / name
    path.write_text(report.to_json(), encoding="utf-8")
    return path


def _no_probe(*_args, **_kwargs):
    raise AssertionError("--report must not probe this computer")


@pytest.mark.parametrize("fixture", sorted(FIXTURES))
def test_every_fixture_survives_a_json_round_trip(fixture):
    report = FIXTURES[fixture]

    assert HardwareReport.from_json(report.to_json()) == report
    assert HardwareReport.from_json(report.to_json(indent=None)) == report


def test_cli_select_report_selects_without_probing_or_state(capsys, monkeypatch, tmp_path):
    from polder_sdk import hardware

    recorded, _ = _fake_detect(mac("Apple M2", 16))
    assert profile_mod.main(["record", "cpu-16gb", "--chosen", "auto"], detect=recorded) == 0
    state_path = tmp_path / "data" / "state.json"
    before = state_path.read_bytes()
    capsys.readouterr()
    report_path = _write_report(tmp_path, ryzen_ai_max_windows())
    monkeypatch.setattr(hardware, "detect_hardware", _no_probe)
    monkeypatch.setattr(hardware, "cpu_name", _no_probe)

    rc = profile_mod.main(["select", "--report", str(report_path)], detect=_no_probe)

    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines()[0] == f"Report: {report_path}"
    assert "Recommended: amd-unified-64gb" in out
    assert "Current:" not in out
    assert "Not switched" not in out
    assert state_path.read_bytes() == before


def test_cli_select_report_json_has_no_state(capsys, tmp_path):
    report_path = _write_report(tmp_path, ryzen_ai_max_windows())

    rc = profile_mod.main(["select", "--report", str(report_path), "--json"], detect=_no_probe)

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["profile_id"] == "amd-unified-64gb"
    assert data["current_profile_id"] is None
    assert data["hardware_changed"] is False
    assert data["needs_confirmation"] is False
    assert "state_file" not in data
    assert data["report_file"] == str(report_path)


def test_cli_select_report_honors_role(capsys, tmp_path):
    report = FIXTURES["m-series-36gb"]
    report_path = _write_report(tmp_path, report)
    expected = select_profile(report, shipped(), role="ingest")

    rc = profile_mod.main(
        ["select", "--report", str(report_path), "--role", "ingest", "--json"], detect=_no_probe
    )

    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert data["profile_id"] == expected.profile_id
    assert data["reason"] == expected.reason


def test_cli_select_report_does_not_resolve_the_state_file(capsys, monkeypatch, tmp_path):
    report_path = _write_report(tmp_path, FIXTURES["m-series-36gb"])
    monkeypatch.setenv("POLDER_DATA_DIR", "relative/data")

    rc = profile_mod.main(["select", "--report", str(report_path)], detect=_no_probe)

    assert rc == 0
    assert "Recommended: apple-silicon-32gb" in capsys.readouterr().out
    assert not (tmp_path / "data").exists()


def test_cli_select_report_uses_the_saved_llama_block(capsys, tmp_path):
    report_path = _write_report(tmp_path, FIXTURES["ryzen-ai-max-linux-llama"])

    rc = profile_mod.main(["select", "--report", str(report_path)], detect=_no_probe)

    out = capsys.readouterr().out
    assert rc == 0
    assert "Recommended: amd-unified-64gb" in out
    assert "llama.cpp was not asked" not in out
    assert "WARNING" not in out


def test_cli_select_report_missing_file_exits_1(capsys, tmp_path):
    missing = tmp_path / "no-such-report.json"

    rc = profile_mod.main(["select", "--report", str(missing)], detect=_no_probe)

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert captured.err.startswith("error: cannot read the hardware report ")
    assert "no-such-report.json" in captured.err


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("[]", "the top level is a list"),
        ("this is not json", "not valid JSON"),
        ('{"profile_id": "cpu-16gb", "chosen": "auto"}', "schema_version"),
        ('{"schema_version": 1}', "os: missing"),
        (
            r'{"schema_version": 1, "os": "lin\u001bux", "platform": "Linux"}',
            "os: contains control",
        ),
        (
            '{"schema_version": 1, "os": "linux", "platform": "Linux", '
            '"memory": {"visible_bytes": ' + "9" * 400 + "}}",
            "memory.visible_bytes: expected a whole number from 0 to",
        ),
        ('{"schema_version": 1, "os": "linux", "platform": "Linux", "gpus": 7}', "gpus: expected"),
    ],
)
def test_cli_select_report_that_is_not_a_hardware_report_exits_1(
    capsys, tmp_path, content, expected
):
    report_path = tmp_path / "report.json"
    report_path.write_text(content, encoding="utf-8")

    rc = profile_mod.main(["select", "--report", str(report_path)], detect=_no_probe)

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert f"error: {report_path} is not a hardware report Polder can read: " in captured.err
    assert expected in captured.err


def test_cli_select_report_with_a_newer_schema_version_exits_1(capsys, tmp_path):
    data = FIXTURES["m-series-16gb"].to_dict()
    data["schema_version"] = 99
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(data), encoding="utf-8")

    rc = profile_mod.main(["select", "--report", str(report_path)], detect=_no_probe)

    err = capsys.readouterr().err
    assert rc == 1
    assert "schema_version: the report has version 99" in err
    assert "update Polder" in err


def test_cli_select_report_and_with_llama_are_mutually_exclusive(capsys, tmp_path):
    report_path = _write_report(tmp_path, FIXTURES["m-series-16gb"])

    with pytest.raises(SystemExit) as excinfo:
        profile_mod.main(
            [
                "select",
                "--report",
                str(report_path),
                "--with-llama",
                str(tmp_path / "llama-server"),
            ],
            detect=_no_probe,
        )

    assert excinfo.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_cpu_16gb_does_not_claim_a_mac_runs_the_model_on_the_processor_only():
    # #263: llama.cpp's Metal build offloads to the GPU by its own defaults.
    selection = select_profile(FIXTURES["m-series-8gb"], shipped())
    assert selection.profile_id == "cpu-16gb"
    assert "(on a Mac, on its graphics processor through Metal)" in selection.reason


# ---------------------------------------------------------------------------
# Smaller serving profiles that can run here (#279)
# ---------------------------------------------------------------------------


def _alternatives(report: HardwareReport, role: str | None = "serving") -> list[str]:
    selection = select_profile(report, shipped(), role=role)
    exclude = [c.profile_id for c in selection.candidates]
    return [
        c.profile_id for c in smaller_alternatives(report, shipped(), role=role, exclude=exclude)
    ]


def test_a_32_gb_mac_is_also_offered_the_16_gb_profile_but_no_ingest_profile():
    report = FIXTURES["m-series-32gb"]
    selection = select_profile(report, shipped())

    assert selection.profile_id == "apple-silicon-32gb"
    assert _alternatives(report) == ["apple-silicon-16gb"]  # not apple-silicon-36gb (ingest)


def test_the_alternatives_are_the_largest_first_and_never_a_candidate():
    report = mac("Apple M2 Ultra", 64)
    selection = select_profile(report, shipped())

    assert selection.profile_id == "apple-silicon-64gb"
    assert [c.profile_id for c in selection.candidates] == ["apple-silicon-64gb", "cpu-16gb"]
    assert _alternatives(report) == [
        "apple-silicon-48gb",
        "apple-silicon-32gb",
        "apple-silicon-16gb",
    ]


def test_a_profile_the_machine_is_too_small_for_is_not_an_alternative():
    assert _alternatives(FIXTURES["m-series-16gb"]) == []
    assert "apple-silicon-32gb" not in _alternatives(FIXTURES["m-series-24gb"])


def test_a_profile_for_another_platform_or_gpu_is_not_an_alternative():
    assert not [p for p in _alternatives(mac("Apple M2 Ultra", 192)) if p.startswith("amd")]
    assert not [
        p
        for p in _alternatives(ryzen_ai_max_windows(carve_out_gb=32, installed_gb=128))
        if p.startswith("apple")
    ]


def test_the_role_decides_which_profiles_are_alternatives():
    # A synthetic ingest profile with a memory maximum: on a 32 GB Mac it fits like
    # apple-silicon-16gb does, so only its role keeps it out of the serving alternatives.
    small_ingest = Profile(
        id="small-ingest",
        role="ingest",
        match={"os": "macos", "arch": "arm64", "memory_gb": {"min": 16, "max": 28}},
    )
    profiles = [*shipped(), small_ingest]
    report = FIXTURES["m-series-32gb"]

    def alternatives(role: str | None) -> list[str]:
        selection = select_profile(report, profiles, role=role)
        exclude = [c.profile_id for c in selection.candidates]
        return [
            c.profile_id for c in smaller_alternatives(report, profiles, role=role, exclude=exclude)
        ]

    assert alternatives("serving") == ["apple-silicon-16gb"]
    assert "small-ingest" in alternatives("ingest")
    assert "apple-silicon-16gb" not in alternatives("ingest")
    assert {"apple-silicon-16gb", "small-ingest"} <= set(alternatives(None))


# ---------------------------------------------------------------------------
# The sentence and the warnings as codes, for a page in another language (#391)
# ---------------------------------------------------------------------------


def test_the_reason_comes_with_its_code_and_values():
    selection = select_profile(FIXTURES["ryzen-ai-max-windows"], shipped())

    assert selection.reason_code == "recommended"
    params = selection.reason_params
    assert params["profile"] == "amd-unified-64gb"
    assert params["memory_gb"] == 96
    assert params["gpu"] == "unified"
    assert params["gpu_name"] == "AMD Radeon(TM) 8060S Graphics"
    assert params["gpu_memory_gb"] is None
    # The English ending of the sentence, as the profile words it.
    assert selection.reason.endswith(params["because"])


def test_the_reason_values_name_a_discrete_gpu_and_a_missing_one():
    discrete = select_profile(FIXTURES["nvidia-8gb"], shipped()).reason_params
    assert (discrete["gpu"], discrete["gpu_memory_gb"]) == ("dedicated", 8)
    assert discrete["gpu_name"] == "NVIDIA GeForce RTX 4060"

    none = select_profile(FIXTURES["vm-no-gpu"], shipped()).reason_params
    assert (none["gpu"], none["gpu_name"], none["gpu_memory_gb"]) == ("none", None, None)


def test_no_match_has_its_own_code():
    selection = select_profile(FIXTURES["vm-no-gpu"], [], role="serving")

    assert selection.profile_id is None
    assert selection.reason_code == "no_match"
    assert selection.reason_params["role"] == "serving"
    assert "profile" not in selection.reason_params


def test_every_warning_has_a_detail_with_a_known_code_in_the_same_order():
    selection = select_profile(FIXTURES["cpu-only-12gb"], shipped())

    assert selection.warnings
    assert [d["text"] for d in selection.warning_details] == selection.warnings
    assert {d["code"] for d in selection.warning_details} <= set(SELECTION_WARNING_CODES)
    floor = next(d for d in selection.warning_details if d["code"] == "below_floor")
    assert floor["params"] == {"profile": "cpu-16gb", "floor_gb": 16.0, "memory_gb": 12}


def test_the_llama_cpp_warnings_have_codes():
    inferred = select_profile(FIXTURES["ryzen-ai-max-windows"], shipped())
    assert "backends_inferred" in [d["code"] for d in inferred.warning_details]

    report = nvidia_8gb_box()
    report.llama = LlamaProbe(server_path="llama-server", returncode=0, devices=[])
    probed = select_profile(report, shipped())
    assert "llama_lists_no_gpu" in [d["code"] for d in probed.warning_details]


def test_a_hardware_change_names_the_changed_fields_as_data(tmp_path):
    state = _state_for(mac("Apple M2", 16), "cpu-16gb", tmp_path)

    selection = select_profile(mac("Apple M2", 36), shipped(), state=state)

    detail = next(d for d in selection.warning_details if d["code"] == "hardware_changed")
    assert detail["params"] == {
        "profile": "cpu-16gb",
        "changes": [{"field": "memory_gb", "before": 16, "after": 36}],
    }


def test_the_codes_reach_the_json_of_select():
    selection = select_profile(FIXTURES["ryzen-ai-max-windows"], shipped()).to_dict()

    assert selection["reason_code"] == "recommended"
    assert selection["reason_params"]["memory_gb"] == 96
    assert len(selection["warning_details"]) == len(selection["warnings"])
