"""Tests for polder_sdk.hardware: probe parsers, injected platform paths, and the report."""

from __future__ import annotations

import ast
import copy
import dataclasses
import importlib.util
import json
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from polder_sdk import hardware
from polder_sdk.hardware import (
    MIB,
    CommandResult,
    CpuInfo,
    DxgiAdapterDesc,
    GpuInfo,
    HardwareReport,
    HardwareReportError,
    LlamaDevice,
    LlamaProbe,
    MemoryInfo,
    WindowsProbes,
)

GIB = 1024 * MIB


# ---------------------------------------------------------------------------
# Fixtures (synthetic)
# ---------------------------------------------------------------------------


def system_profiler_json(chip: str, cores: int) -> str:
    return json.dumps(
        {
            "SPDisplaysDataType": [
                {
                    "_name": chip,
                    "spdisplays_mtlgpufamilysupport": "spdisplays_metal3",
                    "spdisplays_ndrvs": [
                        {
                            "_name": "Example Display",
                            "_spdisplays_display-serial-number": "example-serial",
                        }
                    ],
                    "spdisplays_vendor": "sppci_vendor_Apple",
                    "sppci_bus": "spdisplays_builtin",
                    "sppci_cores": str(cores),
                    "sppci_device_type": "spdisplays_gpu",
                    "sppci_model": chip,
                }
            ]
        }
    )


INTEL_MAC_PROFILER = json.dumps(
    {
        "SPDisplaysDataType": [
            {
                "_name": "Intel UHD Graphics 630",
                "spdisplays_device-id": "0x3e9b",
                "spdisplays_vendor": "Intel",
                "spdisplays_vram_shared": "1536 MB",
                "sppci_model": "Intel UHD Graphics 630",
            },
            {
                "_name": "AMD Radeon Pro 5500M",
                "spdisplays_device-id": "0x7340",
                "spdisplays_vendor": "sppci_vendor_amd",
                "spdisplays_vendor-id": "0x1002",
                "spdisplays_vram": "4 GB",
                "sppci_model": "AMD Radeon Pro 5500M",
            },
        ]
    }
)

CPUINFO_AVX2 = """\
processor\t: 0
vendor_id\t: AuthenticAMD
model name\t: AMD Example 16-Core Processor
physical id\t: 0
core id\t\t: 0
flags\t\t: fpu vme sse sse2 avx avx2 fma avx512f
processor\t: 1
model name\t: AMD Example 16-Core Processor
physical id\t: 0
core id\t\t: 0
flags\t\t: fpu vme sse sse2 avx avx2 fma avx512f
processor\t: 2
model name\t: AMD Example 16-Core Processor
physical id\t: 0
core id\t\t: 1
flags\t\t: fpu vme sse sse2 avx avx2 fma avx512f
"""

CPUINFO_NO_AVX2 = """\
processor\t: 0
model name\t: Intel Example CPU
flags\t\t: fpu vme sse sse2 sse4_2 avx
"""

CPUINFO_ARM64 = """\
processor\t: 0
BogoMIPS\t: 50.00
Features\t: fp asimd evtstrm aes pmull sha1 sha2 crc32
CPU implementer\t: 0x41
"""

MEMINFO = "MemTotal:       65536000 kB\nMemFree:        1000000 kB\n"

NVIDIA_SMI = """\
NVIDIA GeForce RTX 4090, 24564, 00000000:01:00.0
NVIDIA RTX A2000, 6138, 00000000:02:00.0
"""

LLAMA_VULKAN = """\
load_backend: loaded RPC backend from /opt/llama/libggml-rpc.so
ggml_vulkan: Found 1 Vulkan devices:
ggml_vulkan: 0 = AMD Radeon(TM) 8060S Graphics (RADV GFX1151) (radv) | uma: 1 | fp16: 1 | \
bf16: 0 | warp size: 64 | shared memory: 65536 | int dot: 1 | matrix cores: KHR_coopmat
load_backend: loaded Vulkan backend from /opt/llama/libggml-vulkan.so
load_backend: loaded CPU backend from /opt/llama/libggml-cpu-zen4.so
Available devices:
  Vulkan0: AMD Radeon(TM) 8060S Graphics (111227 MiB, 105666 MiB free)
"""

LLAMA_METAL = """\
Available devices:
  MTL0: Apple M3 Pro (27648 MiB, 27647 MiB free)
"""

LLAMA_METAL_OLD = "Available devices:\n  Metal: Apple M1 (10922 MiB, 10922 MiB free)\n"

LLAMA_CPU_ONLY = """\
load_backend: loaded CPU backend from ./libggml-cpu.so
Available devices:
"""

LLAMA_CUDA_TWO = """\
ggml_cuda_init: found 2 CUDA devices:
  Device 0: NVIDIA GeForce RTX 4090, compute capability 8.9, VMM: yes
  Device 1: NVIDIA RTX A2000, compute capability 8.6, VMM: yes
Available devices:
  CUDA0: NVIDIA GeForce RTX 4090 (24080 MiB, 23700 MiB free)
  CUDA1: NVIDIA RTX A2000 (5928 MiB, 5800 MiB free)
main: exiting
"""


class FakeRunner:
    """Answers commands by their first two arguments; records every call."""

    def __init__(self, answers: dict[str, CommandResult | BaseException]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, cmd: Sequence[str], timeout: float) -> CommandResult:
        self.calls.append((list(cmd), timeout))
        key = Path(cmd[0]).name
        answer = self.answers.get(f"{key} {cmd[1]}") or self.answers.get(key)
        if answer is None:
            raise FileNotFoundError(cmd[0])
        if isinstance(answer, BaseException):
            raise answer
        return answer


def ok(stdout: str, stderr: str = "") -> CommandResult:
    return CommandResult(0, stdout, stderr)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("AMD64", "x86_64"),
        ("x86_64", "x86_64"),
        ("win-amd64", "x86_64"),
        ("ARM64", "arm64"),
        ("aarch64", "arm64"),
        ("win-arm64", "arm64"),
        ("i686", "x86"),
        ("win32", "x86"),
        ("riscv64", "riscv64"),
    ],
)
def test_normalize_arch(raw, expected):
    assert hardware.normalize_arch(raw) == expected


def test_parse_size_uses_binary_units():
    assert hardware.parse_size("1536 MB") == 1536 * MIB
    assert hardware.parse_size("4 GB") == 4 * GIB
    assert hardware.parse_size("unknown") is None
    assert hardware.parse_size(None) is None


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("chip", "cores", "memory_gb"), [("Apple M2", 10, 16), ("Apple M3 Pro", 18, 36)]
)
def test_system_profiler_apple_silicon_shares_unified_memory(chip, cores, memory_gb):
    gpus = hardware.parse_system_profiler(system_profiler_json(chip, cores), memory_gb * GIB)
    assert len(gpus) == 1
    gpu = gpus[0]
    assert gpu.name == chip
    assert gpu.vendor == "apple"
    assert gpu.unified_memory is True
    assert gpu.unified_memory_source == "reported"
    assert gpu.shared_memory_bytes == memory_gb * GIB
    assert gpu.dedicated_memory_bytes is None
    assert gpu.cores == cores
    # Attached displays and their serial numbers never reach the report.
    assert "example-serial" not in json.dumps([vars(g) for g in gpus])


def test_system_profiler_intel_mac_with_discrete_amd():
    integrated, discrete = hardware.parse_system_profiler(INTEL_MAC_PROFILER, 32 * GIB)
    assert integrated.vendor == "intel"
    assert integrated.shared_memory_bytes == 1536 * MIB
    assert integrated.unified_memory is None
    assert integrated.device_id == "0x3e9b"
    assert discrete.vendor == "amd"
    assert discrete.vendor_id == "0x1002"
    assert discrete.dedicated_memory_bytes == 4 * GIB


def test_system_profiler_tolerates_unexpected_shapes():
    assert hardware.parse_system_profiler("{}") == []
    assert hardware.parse_system_profiler('{"SPDisplaysDataType": [1, "x"]}') == []
    with pytest.raises(json.JSONDecodeError):
        hardware.parse_system_profiler("not json")


SYSCTL_M3 = """\
hw.memsize: 38654705664
hw.physicalcpu: 12
hw.logicalcpu: 12
machdep.cpu.brand_string: Apple M3 Pro
hw.optional.neon: 1
sysctl.proc_translated: 0
"""


def test_detect_macos_apple_silicon():
    runner = FakeRunner(
        {"sysctl": ok(SYSCTL_M3), "system_profiler": ok(system_profiler_json("Apple M3 Pro", 18))}
    )
    report = hardware.detect_hardware(
        platform="darwin", machine="arm64", runner=runner, which=lambda _: None
    )
    assert report.os == "macos"
    assert report.platform == "Darwin"
    assert report.arch == "arm64"
    assert report.cpu.name == "Apple M3 Pro"
    assert report.cpu.physical_cores == 12
    assert report.cpu.logical_cores == 12
    assert (report.cpu.avx2, report.cpu.neon) == (False, True)
    assert report.memory.visible_bytes == report.memory.installed_bytes == 36 * GIB
    assert report.gpus[0].shared_memory_bytes == 36 * GIB
    assert report.errors == []
    assert all(timeout <= hardware.SYSTEM_PROFILER_TIMEOUT_S for _, timeout in runner.calls)


def test_detect_macos_under_rosetta_reports_the_native_arch():
    sysctl = SYSCTL_M3.replace("sysctl.proc_translated: 0", "sysctl.proc_translated: 1")
    runner = FakeRunner({"sysctl": ok(sysctl), "system_profiler": ok("{}")})
    report = hardware.detect_hardware(platform="darwin", machine="x86_64", runner=runner)
    assert report.arch == "arm64"
    assert report.python_arch == "x86_64"
    assert report.translated is True


def test_detect_macos_records_failed_probes_instead_of_raising():
    runner = FakeRunner(
        {
            "sysctl": subprocess.TimeoutExpired("sysctl", 5),
            "system_profiler": ok("garbage {"),
        }
    )
    report = hardware.detect_hardware(platform="darwin", machine="arm64", runner=runner)
    assert any(e.startswith("sysctl: timed out") for e in report.errors)
    assert any(e.startswith("gpu.system_profiler: JSONDecodeError") for e in report.errors)
    assert report.gpus == []
    assert report.memory.visible_bytes is None


# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------


def test_cpuinfo_with_avx2():
    facts = hardware.parse_cpuinfo(CPUINFO_AVX2)
    assert facts.name == "AMD Example 16-Core Processor"
    assert "avx2" in facts.flags
    assert "avx512f" in facts.flags
    assert facts.physical_cores == 2  # three logical CPUs on two cores


def test_cpuinfo_without_avx2():
    facts = hardware.parse_cpuinfo(CPUINFO_NO_AVX2)
    assert "avx2" not in facts.flags
    assert "avx" in facts.flags
    assert facts.physical_cores is None


def test_cpuinfo_arm64_features():
    facts = hardware.parse_cpuinfo(CPUINFO_ARM64)
    assert "asimd" in facts.flags
    assert facts.name == ""


def test_meminfo_total():
    assert hardware.parse_meminfo_total(MEMINFO) == 65536000 * 1024
    assert hardware.parse_meminfo_total("garbage") is None


def _card(drm: Path, name: str, files: dict[str, str], *, connector: bool = False) -> None:
    device = drm / name / "device"
    device.mkdir(parents=True)
    for filename, content in files.items():
        (device / filename).write_text(content + "\n", encoding="utf-8")
    if connector:
        (drm / f"{name}-DP-1").mkdir()


@pytest.fixture
def sysfs(tmp_path: Path) -> Path:
    """An AMD APU with a small carve-out and large GTT, an NVIDIA card, and simpledrm."""
    drm = tmp_path / "sys" / "class" / "drm"
    _card(
        drm,
        "card1",
        {
            "vendor": "0x1002",
            "device": "0x1586",
            "mem_info_vram_total": str(512 * MIB),
            "mem_info_gtt_total": str(64 * GIB),
            "uevent": "DRIVER=amdgpu\nPCI_SLOT_NAME=0000:C5:00.0",
        },
        connector=True,
    )
    _card(
        drm,
        "card2",
        {
            "vendor": "0x10de",
            "device": "0x2684",
            "uevent": "DRIVER=nvidia\nPCI_SLOT_NAME=0000:01:00.0",
        },
    )
    _card(drm, "card0", {"uevent": "DRIVER=simpledrm"})  # no PCI vendor: skipped
    (drm / "renderD128").mkdir()
    return tmp_path / "sys"


def test_drm_amd_apu_and_nvidia(sysfs):
    amd, nvidia = hardware.probe_drm(sysfs)
    assert amd.vendor == "amd"
    assert amd.vendor_id == "0x1002"
    assert amd.device_id == "0x1586"
    assert amd.dedicated_memory_bytes == 512 * MIB
    assert amd.shared_memory_bytes == 64 * GIB
    assert amd.driver == "amdgpu"
    assert amd.pci_slot == "0000:c5:00.0"
    assert nvidia.vendor == "nvidia"
    assert nvidia.dedicated_memory_bytes is None
    assert nvidia.pci_slot == "0000:01:00.0"


def test_nvidia_smi_parsing():
    first, second = hardware.parse_nvidia_smi(NVIDIA_SMI)
    assert first.name == "NVIDIA GeForce RTX 4090"
    assert first.dedicated_memory_bytes == 24564 * MIB
    assert first.pci_slot == "0000:01:00.0"
    assert second.dedicated_memory_bytes == 6138 * MIB


def test_nvidia_smi_tolerates_missing_columns_and_garbage():
    text = "WARNING: something odd\nNVIDIA Example, [N/A]\nNVIDIA Other, 8192\n\n,,\n"
    gpus = hardware.parse_nvidia_smi(text)
    assert [g.name for g in gpus] == ["NVIDIA Example", "NVIDIA Other"]
    assert gpus[0].dedicated_memory_bytes is None
    assert gpus[1].pci_slot is None
    assert hardware.parse_nvidia_smi("No devices were found") == []


def test_merge_nvidia_enriches_by_pci_slot(sysfs):
    gpus = hardware.merge_nvidia(
        hardware.probe_drm(sysfs), hardware.parse_nvidia_smi(NVIDIA_SMI.splitlines()[0])
    )
    assert len(gpus) == 2
    assert gpus[1].name == "NVIDIA GeForce RTX 4090"
    assert gpus[1].device_id == "0x2684"
    assert gpus[1].source == "drm+nvidia-smi"


def test_merge_nvidia_replaces_unmatched_cards(sysfs):
    gpus = hardware.merge_nvidia(hardware.probe_drm(sysfs), hardware.parse_nvidia_smi(NVIDIA_SMI))
    assert [g.source for g in gpus] == ["drm", "nvidia-smi", "nvidia-smi"]


def _proc(tmp_path: Path, cpuinfo: str) -> Path:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "cpuinfo").write_text(cpuinfo, encoding="utf-8")
    (proc / "meminfo").write_text(MEMINFO, encoding="utf-8")
    return proc


def test_detect_linux(tmp_path, sysfs):
    runner = FakeRunner({"nvidia-smi": ok(NVIDIA_SMI.splitlines()[0])})
    report = hardware.detect_hardware(
        platform="linux",
        machine="x86_64",
        runner=runner,
        which=lambda name: f"/usr/bin/{name}",
        sysfs_root=sysfs,
        proc_root=_proc(tmp_path, CPUINFO_AVX2),
    )
    assert (report.os, report.platform, report.arch) == ("linux", "Linux", "x86_64")
    assert (report.cpu.avx2, report.cpu.avx512f, report.cpu.neon) == (True, True, False)
    assert report.memory.visible_bytes == 65536000 * 1024
    assert report.memory.installed_bytes is None
    assert [g.vendor for g in report.gpus] == ["amd", "nvidia"]
    assert report.gpus[1].name == "NVIDIA GeForce RTX 4090"
    assert report.errors == []
    assert runner.calls[0][1] == hardware.NVIDIA_SMI_TIMEOUT_S


def test_detect_linux_arm64_without_sysfs(tmp_path):
    report = hardware.detect_hardware(
        platform="linux",
        machine="aarch64",
        which=lambda _: None,
        sysfs_root=tmp_path / "missing-sys",
        proc_root=_proc(tmp_path, CPUINFO_ARM64),
    )
    assert report.arch == "arm64"
    assert (report.cpu.avx2, report.cpu.neon) == (False, True)
    assert report.gpus == []
    assert any(e.startswith("gpu.drm: FileNotFoundError") for e in report.errors)


def test_detect_linux_nvidia_smi_timeout_is_recorded(tmp_path, sysfs):
    runner = FakeRunner({"nvidia-smi": subprocess.TimeoutExpired("nvidia-smi", 10)})
    report = hardware.detect_hardware(
        platform="linux",
        machine="x86_64",
        runner=runner,
        which=lambda name: name,
        sysfs_root=sysfs,
        proc_root=_proc(tmp_path, CPUINFO_NO_AVX2),
    )
    assert report.cpu.avx2 is False
    assert "gpu.nvidia-smi: timed out after 10s" in report.errors
    assert len(report.gpus) == 2  # the drm results stay


# ---------------------------------------------------------------------------
# Windows (through injected API calls)
# ---------------------------------------------------------------------------

AMD_APU = DxgiAdapterDesc(
    description="AMD Radeon(TM) 8060S Graphics",
    vendor_id=0x1002,
    device_id=0x1586,
    dedicated_video_memory=96 * GIB,
    dedicated_system_memory=0,
    shared_system_memory=16 * GIB,
)
BASIC_RENDER = DxgiAdapterDesc(
    description="Microsoft Basic Render Driver",
    vendor_id=0x1414,
    device_id=0x8C,
    dedicated_video_memory=0,
    dedicated_system_memory=0,
    shared_system_memory=16 * GIB,
    flags=2,
)


def fake_windows(**overrides) -> WindowsProbes:
    probes = WindowsProbes(
        visible_memory=lambda: 31 * GIB,
        installed_memory=lambda: 128 * GIB,
        feature_present=lambda feature: feature == hardware.PF_AVX2_INSTRUCTIONS_AVAILABLE,
        physical_cores=lambda: 16,
        native_machine=lambda: None,
        cpu_name=lambda: "AMD Ryzen AI Max Example",
        dxgi_adapters=lambda: [AMD_APU, BASIC_RENDER],
        os_version=lambda: "10.0.26100",
    )
    for name, value in overrides.items():
        setattr(probes, name, value)
    return probes


def test_dxgi_skips_basic_render_driver_and_software_adapters():
    software = DxgiAdapterDesc(
        "WARP", 0x1234, 1, 0, 0, 0, flags=hardware.DXGI_ADAPTER_FLAG_SOFTWARE
    )
    gpus = hardware.gpus_from_dxgi([BASIC_RENDER, AMD_APU, software])
    assert len(gpus) == 1
    gpu = gpus[0]
    assert gpu.source == "dxgi"
    assert gpu.vendor == "amd"
    assert gpu.vendor_id == "0x1002"
    assert gpu.dedicated_memory_bytes == 96 * GIB
    assert gpu.shared_memory_bytes == 16 * GIB


def test_detect_windows_amd_apu():
    report = hardware.detect_hardware(
        platform="win32",
        machine="win-amd64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        windows=fake_windows(),
        which=lambda _: pytest.fail("nvidia-smi must not run when DXGI worked"),
    )
    assert (report.os, report.platform, report.os_version) == ("windows", "Windows", "10.0.26100")
    assert (report.arch, report.python_arch, report.translated) == ("x86_64", "x86_64", False)
    assert report.cpu.name == "AMD Ryzen AI Max Example"
    assert report.cpu.physical_cores == 16
    assert (report.cpu.avx2, report.cpu.avx512f, report.cpu.neon) == (True, False, False)
    # A firmware carve-out: installed RAM exceeds what Windows sees.
    assert report.memory.visible_bytes == 31 * GIB
    assert report.memory.installed_bytes == 128 * GIB
    assert [g.name for g in report.gpus] == ["AMD Radeon(TM) 8060S Graphics"]
    assert report.errors == []


def test_detect_windows_wow64_uses_architew6432():
    report = hardware.detect_hardware(
        platform="win32",
        machine="win32",
        environ={"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "AMD64"},
        windows=fake_windows(),
    )
    assert (report.arch, report.python_arch, report.translated) == ("x86_64", "x86", True)


def test_detect_windows_x64_python_on_arm64():
    report = hardware.detect_hardware(
        platform="win32",
        machine="win-amd64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        windows=fake_windows(
            native_machine=lambda: "arm64",
            feature_present=lambda f: f == hardware.PF_ARM_NEON_INSTRUCTIONS_AVAILABLE,
        ),
    )
    assert (report.arch, report.python_arch, report.translated) == ("arm64", "x86_64", True)
    assert (report.cpu.neon, report.cpu.avx2) == (True, False)


def test_detect_windows_records_api_failures_and_falls_back_to_nvidia_smi():
    def broken() -> list[DxgiAdapterDesc]:
        raise OSError("CreateDXGIFactory1 failed: 0x887A0004")

    def no_memory() -> int:
        raise OSError("GetPhysicallyInstalledSystemMemory failed: 1168")

    runner = FakeRunner({"nvidia-smi.exe": ok("NVIDIA GeForce RTX 4090, 24564\n")})
    report = hardware.detect_hardware(
        platform="win32",
        machine="win-amd64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        windows=fake_windows(dxgi_adapters=broken, installed_memory=no_memory),
        runner=runner,
        which=lambda _: "C:/Windows/System32/nvidia-smi.exe",
    )
    assert "gpu.dxgi: OSError: CreateDXGIFactory1 failed: 0x887A0004" in report.errors
    assert any(e.startswith("memory.installed: OSError") for e in report.errors)
    assert report.memory.installed_bytes is None
    assert report.memory.visible_bytes == 31 * GIB
    assert [g.source for g in report.gpus] == ["nvidia-smi"]


def test_detect_windows_dxgi_hang_times_out(monkeypatch):
    monkeypatch.setattr(hardware, "DXGI_TIMEOUT_S", 0.2)

    def hang() -> list[DxgiAdapterDesc]:
        time.sleep(5)
        return []

    started = time.monotonic()
    report = hardware.detect_hardware(
        platform="win32",
        machine="win-amd64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        windows=fake_windows(dxgi_adapters=hang),
        which=lambda _: None,
    )
    assert time.monotonic() - started < 3
    assert "gpu.dxgi: TimeoutError: timed out after 0.2s" in report.errors


# ---------------------------------------------------------------------------
# cpu_name: the CPU-name probe alone
# ---------------------------------------------------------------------------

RYZEN_BRAND = "AMD RYZEN AI MAX+ PRO 395 w/ Radeon 8060S"


def _only_the_cpu_probe(**overrides) -> WindowsProbes:
    """Windows probes where everything but the CPU name fails the test when called."""

    def forbidden(*_args):
        pytest.fail("cpu_name must run only the CPU-name probe")

    probes = WindowsProbes(
        visible_memory=forbidden,
        installed_memory=forbidden,
        feature_present=forbidden,
        physical_cores=forbidden,
        native_machine=forbidden,
        cpu_name=lambda: RYZEN_BRAND,
        dxgi_adapters=forbidden,
        os_version=forbidden,
    )
    for name, value in overrides.items():
        setattr(probes, name, value)
    return probes


def test_cpu_name_on_windows_is_the_brand_string(monkeypatch):
    # The environment's family string is not the brand; the registry probe is.
    monkeypatch.setenv("PROCESSOR_IDENTIFIER", "AMD64 Family 26 Model 112 Stepping 0, AuthenticAMD")

    assert hardware.cpu_name(platform="win32", windows=_only_the_cpu_probe()) == RYZEN_BRAND


def test_cpu_name_on_macos_runs_only_sysctl():
    runner = FakeRunner({"sysctl": ok(SYSCTL_M3)})

    assert hardware.cpu_name(platform="darwin", runner=runner) == "Apple M3 Pro"
    assert [Path(cmd[0]).name for cmd, _ in runner.calls] == ["sysctl"]
    assert all(timeout <= hardware.SYSCTL_TIMEOUT_S for _, timeout in runner.calls)


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_cpu_name_is_the_name_detect_hardware_reports(tmp_path, platform):
    proc = _proc(tmp_path, CPUINFO_AVX2)
    runner = FakeRunner({"sysctl": ok(SYSCTL_M3), "system_profiler": ok("{}")})
    report = hardware.detect_hardware(
        platform=platform,
        machine="x86_64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        runner=runner,
        which=lambda _: None,
        sysfs_root=tmp_path / "missing-sys",
        proc_root=proc,
        windows=fake_windows(),
    )

    name = hardware.cpu_name(
        platform=platform, runner=runner, proc_root=proc, windows=fake_windows()
    )

    assert name
    assert name == report.cpu.name


def _raise_os_error(*_args):
    raise OSError("probe failed")


@pytest.mark.parametrize(
    ("platform", "kwargs"),
    [
        ("win32", {"windows": _only_the_cpu_probe(cpu_name=_raise_os_error)}),
        ("darwin", {"runner": FakeRunner({"sysctl": subprocess.TimeoutExpired("sysctl", 5)})}),
        ("darwin", {"runner": FakeRunner({})}),
        ("linux", {}),  # proc_root: a missing folder under tmp_path
        ("sunos5", {}),
    ],
)
def test_cpu_name_never_raises(tmp_path, platform, kwargs):
    kwargs = {"proc_root": tmp_path / "missing-proc", **kwargs}

    assert hardware.cpu_name(platform=platform, **kwargs) == ""


# ---------------------------------------------------------------------------
# Stage 2: llama-server --list-devices
# ---------------------------------------------------------------------------


def test_llama_devices_vulkan_with_uma():
    (device,) = hardware.parse_llama_devices(LLAMA_VULKAN)
    assert device.id == "Vulkan0"
    assert device.backend == "vulkan"
    assert device.name == "AMD Radeon(TM) 8060S Graphics"
    assert device.total_bytes == 111227 * MIB
    assert device.free_bytes == 105666 * MIB
    assert device.unified_memory is True
    assert device.unified_memory_source == "reported"


@pytest.mark.parametrize(
    ("text", "device_id", "name", "total_mib"),
    [
        (LLAMA_METAL, "MTL0", "Apple M3 Pro", 27648),
        (LLAMA_METAL_OLD, "Metal", "Apple M1", 10922),
    ],
)
def test_llama_devices_metal(text, device_id, name, total_mib):
    (device,) = hardware.parse_llama_devices(text)
    assert (device.id, device.backend, device.name) == (device_id, "metal", name)
    assert device.total_bytes == total_mib * MIB
    assert device.unified_memory is None
    assert device.unified_memory_source is None


def test_llama_devices_cpu_only_is_empty():
    assert hardware.parse_llama_devices(LLAMA_CPU_ONLY) == []


def test_llama_devices_cuda_ignores_the_init_log():
    devices = hardware.parse_llama_devices(LLAMA_CUDA_TWO)
    assert [(d.id, d.backend) for d in devices] == [("CUDA0", "cuda"), ("CUDA1", "cuda")]
    assert devices[1].free_bytes == 5800 * MIB


def test_llama_devices_without_memory_figures():
    text = "Available devices:\n  ROCm0: AMD Radeon Example\n  SYCL0: Intel Arc Example\ndone\n"
    devices = hardware.parse_llama_devices(text)
    assert [(d.id, d.backend, d.total_bytes) for d in devices] == [
        ("ROCm0", "rocm", None),
        ("SYCL0", "sycl", None),
    ]


def test_llama_devices_garbage():
    garbage = "error: unknown argument: --list-devices\n\x00\xff random: text (12 MB)\n"
    assert hardware.parse_llama_devices(garbage) == []
    assert hardware.parse_llama_devices("") == []


def test_probe_llama_devices_reads_stdout_and_stderr():
    # The device list goes to stdout, the backend log (with the uma flag) to stderr.
    stdout = "Available devices:\n  Vulkan0: Example GPU (100 MiB, 90 MiB free)\n"
    stderr = LLAMA_VULKAN.split("Available")[0]
    runner = FakeRunner({"llama-server": CommandResult(0, stdout, stderr)})
    probe = hardware.probe_llama_devices("/opt/llama/llama-server", runner=runner)
    assert probe.returncode == 0
    assert probe.errors == []
    assert [d.id for d in probe.devices] == ["Vulkan0"]
    assert probe.devices[0].unified_memory is True
    assert runner.calls == [
        (["/opt/llama/llama-server", "--list-devices"], hardware.LLAMA_LIST_DEVICES_TIMEOUT_S)
    ]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (subprocess.TimeoutExpired("llama-server", 30), "llama: timed out after 30s"),
        (FileNotFoundError("llama-server"), "llama: FileNotFoundError: llama-server"),
        (CommandResult(1, "", "error: unknown argument"), "llama: --list-devices exited with 1"),
    ],
)
def test_probe_llama_devices_never_raises(answer, expected):
    probe = hardware.probe_llama_devices(
        "llama-server", runner=FakeRunner({"llama-server": answer})
    )
    assert probe.devices == []
    assert probe.errors == [expected]


def test_detect_with_llama_adds_stage_two(tmp_path):
    runner = FakeRunner(
        {
            "sysctl": ok(SYSCTL_M3),
            "system_profiler": ok("{}"),
            "llama-server": ok(LLAMA_METAL),
        }
    )
    report = hardware.detect_hardware(
        platform="darwin", machine="arm64", runner=runner, llama_server=tmp_path / "llama-server"
    )
    assert report.llama is not None
    assert report.llama.server_path == str(tmp_path / "llama-server")
    assert [d.id for d in report.llama.devices] == ["MTL0"]


# ---------------------------------------------------------------------------
# Unified memory on Windows (inferred where nothing reports it)
# ---------------------------------------------------------------------------

# From a beta report: AMD Ryzen AI Max (Radeon 8060S) on Windows. The pinned Vulkan build prints
# its device list without any "uma" flag.
STRIX_DXGI = DxgiAdapterDesc(
    description="AMD Radeon(TM) 8060S Graphics",
    vendor_id=0x1002,
    device_id=0x1586,
    dedicated_video_memory=34172461056,
    dedicated_system_memory=0,
    shared_system_memory=82270751948,
)
STRIX_LLAMA_WINDOWS = """\
load_backend: loaded Vulkan backend from .\\ggml-vulkan.dll
Available devices:
  Vulkan0: AMD Radeon(TM) 8060S Graphics (111227 MiB, 105665 MiB free)
"""
RTX_4090_DXGI = DxgiAdapterDesc(
    description="NVIDIA GeForce RTX 4090",
    vendor_id=0x10DE,
    device_id=0x2684,
    dedicated_video_memory=25393692672,
    dedicated_system_memory=0,
    shared_system_memory=34282305536,
)
RX_7900_DXGI = DxgiAdapterDesc(
    description="AMD Radeon RX 7900 XTX",
    vendor_id=0x1002,
    device_id=0x744C,
    dedicated_video_memory=25753026560,
    dedicated_system_memory=0,
    # More than its VRAM: Windows grants every adapter half of a large RAM.
    shared_system_memory=68564779008,
)
DESKTOP_IGPU_DXGI = DxgiAdapterDesc(
    description="AMD Radeon(TM) Graphics",
    vendor_id=0x1002,
    device_id=0x164E,
    dedicated_video_memory=512 * MIB,
    dedicated_system_memory=0,
    shared_system_memory=63 * GIB,
)
DISCRETE_LLAMA = """\
Available devices:
  CUDA0: NVIDIA GeForce RTX 4090 (24076 MiB, 22528 MiB free)
  Vulkan0: AMD Radeon RX 7900 XTX (24560 MiB, 24000 MiB free)
"""


def _windows_report(adapters, *, visible, installed, llama=None):
    runner = FakeRunner({"llama-server": ok(llama)} if llama is not None else {})
    return hardware.detect_hardware(
        platform="win32",
        machine="win-amd64",
        environ={"PROCESSOR_ARCHITECTURE": "AMD64"},
        windows=fake_windows(
            dxgi_adapters=lambda: adapters,
            visible_memory=lambda: visible,
            installed_memory=lambda: installed,
        ),
        runner=runner,
        which=lambda _: None,
        llama_server=None if llama is None else "llama-server",
    )


def test_the_windows_vulkan_list_has_no_uma_flag():
    (device,) = hardware.parse_llama_devices(STRIX_LLAMA_WINDOWS)
    assert device.total_bytes == 116629962752
    assert (device.unified_memory, device.unified_memory_source) == (None, None)


def test_an_8060s_without_a_uma_flag_is_inferred_unified_through_llama():
    # Visible RAM leaves the carve-out rule out of it: only llama.cpp's total can tell.
    report = _windows_report(
        [STRIX_DXGI, BASIC_RENDER],
        visible=128 * GIB,
        installed=128 * GIB,
        llama=STRIX_LLAMA_WINDOWS,
    )
    assert report.llama is not None
    (device,) = report.llama.devices
    (gpu,) = report.gpus
    assert device.total_bytes == 116629962752
    assert device.free_bytes == 105665 * MIB
    assert (device.unified_memory, device.unified_memory_source) == (True, "inferred")
    assert (gpu.unified_memory, gpu.unified_memory_source) == (True, "inferred")


def test_an_8060s_is_inferred_unified_from_the_carve_out_alone():
    """Installed minus visible RAM is the adapter's dedicated memory: a firmware carve-out."""
    visible = 128 * GIB - 34172461056 - 300 * MIB
    report = _windows_report([STRIX_DXGI], visible=visible, installed=128 * GIB)
    (gpu,) = report.gpus
    assert (gpu.unified_memory, gpu.unified_memory_source) == (True, "inferred")


def test_a_large_carve_out_with_little_shared_memory_is_still_unified():
    """A 96 GB carve-out leaves less shared than dedicated memory; it is unified all the same."""
    report = _windows_report([AMD_APU], visible=31 * GIB, installed=128 * GIB)
    assert report.gpus[0].unified_memory is True


@pytest.mark.parametrize("llama", [None, DISCRETE_LLAMA])
def test_discrete_cards_are_never_inferred_unified(llama):
    # 128 GiB, nothing carved out: shared exceeds dedicated for both cards.
    report = _windows_report(
        [RTX_4090_DXGI, RX_7900_DXGI], visible=127 * GIB, installed=128 * GIB, llama=llama
    )
    assert [(g.vendor, g.unified_memory, g.unified_memory_source) for g in report.gpus] == [
        ("nvidia", None, None),
        ("amd", None, None),
    ]
    for device in report.llama.devices if report.llama else []:
        assert (device.unified_memory, device.unified_memory_source) == (None, None)


def test_an_igpu_next_to_a_discrete_card_is_told_apart():
    report = _windows_report(
        [DESKTOP_IGPU_DXGI, RX_7900_DXGI], visible=127 * GIB + 200 * MIB, installed=128 * GIB
    )
    assert [(g.name, g.unified_memory) for g in report.gpus] == [
        ("AMD Radeon(TM) Graphics", True),
        ("AMD Radeon RX 7900 XTX", None),
    ]


def test_a_carve_out_of_another_adapter_does_not_count():
    """An external 8 GB card next to a 32 GB carve-out: the carve-out is not its memory."""
    egpu = DxgiAdapterDesc("AMD Radeon RX 7600", 0x1002, 0x7480, 8 * GIB, 0, 48 * GIB)
    report = _windows_report(
        [STRIX_DXGI, egpu], visible=128 * GIB - 34172461056, installed=128 * GIB
    )
    assert [g.unified_memory for g in report.gpus] == [True, None]


def test_a_reported_uma_flag_wins_and_names_the_adapter():
    reported_on = LLAMA_VULKAN
    report = _windows_report(
        [STRIX_DXGI], visible=128 * GIB, installed=128 * GIB, llama=reported_on
    )
    assert report.llama is not None
    assert report.llama.devices[0].unified_memory_source == "reported"
    assert (report.gpus[0].unified_memory, report.gpus[0].unified_memory_source) == (
        True,
        "inferred",
    )

    reported_off = LLAMA_VULKAN.replace("uma: 1", "uma: 0")
    visible = 128 * GIB - 34172461056
    report = _windows_report([STRIX_DXGI], visible=visible, installed=128 * GIB, llama=reported_off)
    assert report.llama is not None
    assert (report.llama.devices[0].unified_memory, report.gpus[0].unified_memory) == (False, None)


def test_without_memory_figures_nothing_is_inferred():
    report = _windows_report([STRIX_DXGI], visible=None, installed=None)
    assert report.gpus[0].unified_memory is None


def test_only_windows_adapters_are_inferred():
    report = HardwareReport(os="linux", platform="Linux")
    report.memory = hardware.MemoryInfo(visible_bytes=96 * GIB, installed_bytes=128 * GIB)
    report.gpus.append(
        GpuInfo(source="drm", vendor="amd", dedicated_memory_bytes=32 * GIB, shared_memory_bytes=1)
    )
    hardware.infer_unified_memory(report)
    assert report.gpus[0].unified_memory is None


# ---------------------------------------------------------------------------
# Subprocess timeouts (real processes, any OS)
# ---------------------------------------------------------------------------


def test_run_command_kills_a_hanging_process():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        hardware.run_command([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
    assert time.monotonic() - started < 15


def test_try_run_records_a_real_timeout():
    errors: list[str] = []
    result = hardware._try_run(
        hardware.run_command,
        [sys.executable, "-c", "import time; time.sleep(30)"],
        0.5,
        errors,
        "probe",
    )
    assert result is None
    assert errors == ["probe: timed out after 0.5s"]


def test_run_command_captures_output():
    result = hardware.run_command([sys.executable, "-c", "print('hello')"], 30)
    assert result.returncode == 0
    assert result.stdout.strip() == "hello"


# ---------------------------------------------------------------------------
# Report shape and CLI
# ---------------------------------------------------------------------------


def test_report_json_shape():
    report = HardwareReport(os="linux", platform="Linux", arch="x86_64")
    report.gpus.append(GpuInfo(source="drm", vendor="amd", dedicated_memory_bytes=512 * MIB))
    data = json.loads(report.to_json())
    assert set(data) == {
        "os",
        "platform",
        "os_version",
        "arch",
        "python_arch",
        "translated",
        "cpu",
        "memory",
        "gpus",
        "llama",
        "errors",
        "schema_version",
    }
    assert data["schema_version"] == hardware.SCHEMA_VERSION == 1
    assert set(data["cpu"]) == {
        "name",
        "logical_cores",
        "physical_cores",
        "avx2",
        "avx512f",
        "neon",
    }
    assert set(data["memory"]) == {"visible_bytes", "installed_bytes"}
    assert set(data["gpus"][0]) == {
        "source",
        "name",
        "vendor",
        "vendor_id",
        "device_id",
        "dedicated_memory_bytes",
        "shared_memory_bytes",
        "unified_memory",
        "unified_memory_source",
        "driver",
        "pci_slot",
        "cores",
    }
    assert data["llama"] is None
    assert "\n" not in report.to_json(indent=None)


def test_cli_prints_the_report(monkeypatch, capsys, tmp_path):
    seen: dict[str, object] = {}

    def fake_detect(*, llama_server=None):
        seen["llama_server"] = llama_server
        return HardwareReport(os="linux", platform="Linux")

    monkeypatch.setattr(hardware, "detect_hardware", fake_detect)
    assert hardware.main(["--with-llama", str(tmp_path / "llama-server"), "--compact"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["os"] == "linux"
    assert seen["llama_server"] == tmp_path / "llama-server"


# ---------------------------------------------------------------------------
# Reading a saved report back
# ---------------------------------------------------------------------------


def _full_report() -> HardwareReport:
    """Every field of every dataclass set to something other than its default."""
    return HardwareReport(
        os="linux",
        platform="Linux",
        os_version="6.1.0-example",
        arch="x86_64",
        python_arch="arm64",
        translated=True,
        cpu=CpuInfo(
            name="Example CPU",
            logical_cores=16,
            physical_cores=8,
            avx2=True,
            avx512f=False,
            neon=True,
        ),
        memory=MemoryInfo(visible_bytes=16 * GIB, installed_bytes=32 * GIB),
        gpus=[
            GpuInfo(
                source="drm",
                name="Example GPU",
                vendor="amd",
                vendor_id="0x1002",
                device_id="0x1586",
                dedicated_memory_bytes=8 * GIB,
                shared_memory_bytes=4 * GIB,
                unified_memory=False,
                unified_memory_source="reported",
                driver="example-driver 1.0",
                pci_slot="0000:c1:00.0",
                cores=40,
            )
        ],
        llama=LlamaProbe(
            server_path="llama-server",
            returncode=3,
            devices=[
                LlamaDevice(
                    id="Vulkan0",
                    backend="vulkan",
                    name="Example GPU",
                    total_bytes=8 * GIB,
                    free_bytes=7 * GIB,
                    unified_memory=True,
                    unified_memory_source="inferred",
                )
            ],
            errors=["llama.devices: example"],
        ),
        errors=["gpu.drm: example", "gpu.dxgi: example"],
    )


def _assert_no_field_is_default(obj: object, path: str = "report") -> None:
    """Fail when a field still has its default, so a new field cannot dodge the round trip."""
    assert dataclasses.is_dataclass(obj)
    for f in dataclasses.fields(obj):
        value = getattr(obj, f.name)
        if f.name == "schema_version":
            continue  # 1 is the only version there is
        if f.default is not dataclasses.MISSING:
            assert value != f.default, f"{path}.{f.name} is still its default"
        elif f.default_factory is not dataclasses.MISSING:
            assert value != f.default_factory(), f"{path}.{f.name} is still its default"
        if dataclasses.is_dataclass(value):
            _assert_no_field_is_default(value, f"{path}.{f.name}")
        elif isinstance(value, list):
            for i, item in enumerate(value):
                if dataclasses.is_dataclass(item):
                    _assert_no_field_is_default(item, f"{path}.{f.name}[{i}]")


@pytest.mark.parametrize("indent", [2, None])
def test_from_json_round_trips_a_report_with_every_field_set(indent):
    report = _full_report()
    _assert_no_field_is_default(report)

    assert HardwareReport.from_json(report.to_json(indent=indent)) == report
    assert HardwareReport.from_dict(report.to_dict()) == report


def test_from_dict_ignores_unknown_keys_at_every_level():
    data = _full_report().to_dict()
    data["future"] = {"anything": 1}
    data["cpu"]["future"] = 1
    data["memory"]["future"] = 1
    data["gpus"][0]["future"] = [1]
    data["llama"]["future"] = None
    data["llama"]["devices"][0]["future"] = "x"

    assert HardwareReport.from_dict(data) == _full_report()


def test_from_dict_fills_missing_optional_keys_with_defaults():
    data = {
        "schema_version": 1,
        "os": "windows",
        "platform": "Windows",
        "gpus": [{"source": "dxgi", "name": "Example GPU", "dedicated_memory_bytes": GIB}],
        "memory": {"visible_bytes": 8 * GIB},
        "llama": {
            "server_path": "llama-server",
            "devices": [{"id": "A0", "backend": "a", "name": "n"}],
        },
    }

    report = HardwareReport.from_dict(data)

    assert report.arch == ""
    assert report.translated is False
    assert report.cpu == CpuInfo()
    assert report.memory == MemoryInfo(visible_bytes=8 * GIB)
    assert report.gpus == [GpuInfo(source="dxgi", name="Example GPU", dedicated_memory_bytes=GIB)]
    assert report.llama == LlamaProbe(
        server_path="llama-server", devices=[LlamaDevice(id="A0", backend="a", name="n")]
    )
    assert report.errors == []


def test_from_dict_does_not_infer_unified_memory():
    report = _full_report()
    report.gpus[0].unified_memory = None
    report.gpus[0].unified_memory_source = None
    report.gpus[0].vendor = "amd"

    assert HardwareReport.from_json(report.to_json()).gpus[0].unified_memory is None


def test_from_dict_refuses_a_newer_schema_version():
    data = _full_report().to_dict()
    data["schema_version"] = hardware.SCHEMA_VERSION + 1

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(data)

    assert excinfo.value.field == "schema_version"
    message = str(excinfo.value)
    assert f"version {hardware.SCHEMA_VERSION + 1}" in message
    assert f"reads up to {hardware.SCHEMA_VERSION}" in message


@pytest.mark.parametrize("version", [0, -1, "1", True, 1.0, None, [1]])
def test_from_dict_refuses_an_invalid_schema_version(version):
    data = _full_report().to_dict()
    data["schema_version"] = version

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(data)

    assert excinfo.value.field == "schema_version"
    assert "expected a whole number from 1 to" in str(excinfo.value)


@pytest.mark.parametrize(
    ("data", "field", "text"),
    [
        ([], None, "the top level is a list"),
        ("report", None, "the top level is"),
        ({}, "schema_version", "not a report from python -m polder_sdk.hardware"),
        ({"schema_version": 1}, "os", "os: missing"),
        ({"schema_version": 1, "os": "linux"}, "platform", "platform: missing"),
        (
            {"profile_id": "cpu-16gb", "chosen": "auto", "recorded_at": "2026-01-01T00:00:00Z"},
            "schema_version",
            "schema_version: missing",
        ),
        (
            {"schema_version": 1, "os": "linux", "platform": "Linux", "gpus": [{"name": "x"}]},
            "gpus[0].source",
            "gpus[0].source: missing",
        ),
        (
            {"schema_version": 1, "os": "linux", "platform": "Linux", "llama": {}},
            "llama.server_path",
            "llama.server_path: missing",
        ),
        (
            {
                "schema_version": 1,
                "os": "linux",
                "platform": "Linux",
                "llama": {"server_path": "x", "devices": [{"id": "a", "name": "n"}]},
            },
            "llama.devices[0].backend",
            "llama.devices[0].backend: missing",
        ),
    ],
)
def test_from_dict_names_the_missing_field_when_not_a_report(data, field, text):
    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(data)

    assert excinfo.value.field == field
    assert text in str(excinfo.value)


def _with(path: list[object], value: object) -> dict:
    """The full report as a dict with the value at ``path`` replaced."""
    data = copy.deepcopy(_full_report().to_dict())
    node: object = data
    for step in path[:-1]:
        node = node[step]  # type: ignore[index]
    node[path[-1]] = value  # type: ignore[index]
    return data


@pytest.mark.parametrize(
    ("path", "value", "field", "text"),
    [
        (
            ["gpus", 0, "dedicated_memory_bytes"],
            "8 GB",
            "gpus[0].dedicated_memory_bytes",
            'got "8 GB"',
        ),
        (["gpus", 0, "dedicated_memory_bytes"], 1.5, "gpus[0].dedicated_memory_bytes", "got 1.5"),
        (
            ["gpus", 0, "dedicated_memory_bytes"],
            float("nan"),
            "gpus[0].dedicated_memory_bytes",
            "got NaN",
        ),
        (["gpus", 0, "dedicated_memory_bytes"], True, "gpus[0].dedicated_memory_bytes", "got true"),
        (["cpu", "avx2"], 1, "cpu.avx2", "expected true, false or null, got 1"),
        (["memory", "visible_bytes"], True, "memory.visible_bytes", "got true"),
        (["llama", "devices", 0, "id"], None, "llama.devices[0].id", "expected a string, got null"),
        (["errors", 1], 5, "errors[1]", "expected a string, got 5"),
        (["gpus"], {"source": "drm"}, "gpus", "expected a list, got an object"),
        (["gpus", 0], "drm", "gpus[0]", 'expected an object, got "drm"'),
        (["cpu"], [], "cpu", "expected an object, got a list"),
        (["translated"], None, "translated", "expected true or false, got null"),
        (["os"], 5, "os", "expected a string, got 5"),
    ],
)
def test_from_dict_names_the_field_path_of_a_wrong_type(path, value, field, text):
    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(_with(path, value))

    assert excinfo.value.field == field
    assert str(excinfo.value).startswith(f"{field}: ")
    assert text in str(excinfo.value)


@pytest.mark.parametrize(
    ("path", "value", "field"),
    [
        (["gpus", 0, "name"], "Radeon\x1b]0;owned\x07", "gpus[0].name"),
        (["cpu", "name"], "Example \u202e CPU", "cpu.name"),
        (["llama", "devices", 0, "name"], "Example \ud800 GPU", "llama.devices[0].name"),
        (["gpus", 0, "driver"], "1.0\n2.0", "gpus[0].driver"),
        (["os"], "lin\x00ux", "os"),
    ],
)
def test_from_dict_refuses_control_characters_in_strings(path, value, field):
    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(_with(path, value))

    assert excinfo.value.field == field
    assert str(excinfo.value) == f"{field}: contains control characters"


def test_from_json_refuses_an_escaped_lone_surrogate():
    text = _full_report().to_json().replace("Example GPU", r"Example \ud800 GPU", 1)
    assert r"\ud800" in text

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_json(text)

    assert excinfo.value.field == "gpus[0].name"


def test_from_dict_keeps_ordinary_non_ascii_text():
    report = _full_report()
    report.gpus[0].name = "AMD Radeon\u2122\u00a08060S \u00e9\u00e8 \u30c6\u30b9\u30c8"

    assert HardwareReport.from_json(report.to_json()) == report


def test_error_lines_may_contain_newlines():
    report = _full_report()
    report.errors = ["probe said:\nline two\x1b[0m"]
    assert report.llama is not None
    report.llama.errors = ["tab\there\r\n"]

    assert HardwareReport.from_json(report.to_json()) == report


@pytest.mark.parametrize(
    ("path", "ok", "bad", "field"),
    [
        (["memory", "visible_bytes"], 2**63, 2**63 + 1, "memory.visible_bytes"),
        (["memory", "installed_bytes"], 0, -1, "memory.installed_bytes"),
        (["gpus", 0, "dedicated_memory_bytes"], 2**63, -5, "gpus[0].dedicated_memory_bytes"),
        (["gpus", 0, "cores"], 0, -1, "gpus[0].cores"),
        (["cpu", "logical_cores"], 2**63, 10**400, "cpu.logical_cores"),
        (["llama", "devices", 0, "total_bytes"], 2**63, 2**64, "llama.devices[0].total_bytes"),
        (["llama", "returncode"], 2**32, 2**32 + 1, "llama.returncode"),
        (["llama", "returncode"], -(2**31), -(2**31) - 1, "llama.returncode"),
    ],
)
def test_from_dict_bounds_whole_numbers(path, ok, bad, field):
    assert HardwareReport.from_dict(_with(path, ok)) is not None

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(_with(path, bad))

    assert excinfo.value.field == field
    assert "expected a whole number from " in str(excinfo.value)
    assert len(str(excinfo.value)) < 200  # a 400-digit number is not echoed in full


def test_from_json_refuses_a_huge_number_with_a_named_field():
    data = _full_report().to_dict()
    data["memory"]["visible_bytes"] = 0
    text = json.dumps(data).replace('"visible_bytes": 0', '"visible_bytes": ' + "9" * 400)

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_json(text)

    assert excinfo.value.field == "memory.visible_bytes"


def _gpu_dict() -> dict:
    return _full_report().to_dict()["gpus"][0]


def _device_dict() -> dict:
    return _full_report().to_dict()["llama"]["devices"][0]


@pytest.mark.parametrize(
    ("path", "make", "limit"),
    [
        (["gpus"], _gpu_dict, hardware.MAX_REPORT_DEVICES),
        (["llama", "devices"], _device_dict, hardware.MAX_REPORT_DEVICES),
        (["errors"], lambda: "line", hardware.MAX_REPORT_ERRORS),
        (["llama", "errors"], lambda: "line", hardware.MAX_REPORT_ERRORS),
    ],
)
def test_from_dict_bounds_the_length_of_lists(path, make, limit):
    field = ".".join(str(step) for step in path)
    HardwareReport.from_dict(_with(path, [make() for _ in range(limit)]))

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(_with(path, [make() for _ in range(limit + 1)]))

    assert excinfo.value.field == field
    assert str(excinfo.value) == f"{field}: {limit + 1} entries; a report has at most {limit}"


def test_the_list_limits_are_the_documented_numbers():
    assert hardware.MAX_REPORT_DEVICES == 64
    assert hardware.MAX_REPORT_ERRORS == 256


@pytest.mark.parametrize(
    ("path", "limit", "field"),
    [
        (["cpu", "name"], hardware.MAX_REPORT_STRING, "cpu.name"),
        (["gpus", 0, "driver"], hardware.MAX_REPORT_STRING, "gpus[0].driver"),
        (["llama", "server_path"], hardware.MAX_REPORT_STRING, "llama.server_path"),
        (["errors", 0], hardware.MAX_REPORT_ERROR_STRING, "errors[0]"),
        (["llama", "errors", 0], hardware.MAX_REPORT_ERROR_STRING, "llama.errors[0]"),
    ],
)
def test_from_dict_bounds_the_length_of_strings(path, limit, field):
    assert HardwareReport.from_dict(_with(path, "x" * limit)) is not None

    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_dict(_with(path, "x" * (limit + 1)))

    assert excinfo.value.field == field
    assert f"at most {limit}" in str(excinfo.value)


def test_the_string_limits_are_the_documented_numbers():
    assert hardware.MAX_REPORT_STRING == 1024
    assert hardware.MAX_REPORT_ERROR_STRING == 4096


@pytest.mark.parametrize("text", ["", "not json", "{", '{"schema_version": 1,}', "[" * 100000])
def test_from_json_refuses_text_that_is_not_json(text):
    with pytest.raises(HardwareReportError) as excinfo:
        HardwareReport.from_json(text)

    assert str(excinfo.value).startswith("not valid JSON: ")
    assert excinfo.value.field is None


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_read_report_accepts_utf8_bom_and_utf16(tmp_path, encoding):
    report = _full_report()
    report.cpu.name = "Example CPU \u00e9"
    file = tmp_path / "report.json"
    file.write_bytes(report.to_json().encode(encoding))

    assert hardware.read_report(file) == report
    assert hardware.read_report(str(file)) == report


def test_read_report_refuses_an_oversized_file(tmp_path, monkeypatch):
    monkeypatch.setattr(hardware, "MAX_REPORT_BYTES", 100)
    file = tmp_path / "report.json"
    file.write_text(_full_report().to_json(), encoding="utf-8")

    with pytest.raises(HardwareReportError) as excinfo:
        hardware.read_report(file)

    assert "is too large for a hardware report" in str(excinfo.value)


def test_read_report_raises_oserror_for_a_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        hardware.read_report(tmp_path / "missing.json")


# ---------------------------------------------------------------------------
# Self-contained: loadable by path before the workspace environment exists
# ---------------------------------------------------------------------------

MODULE_PATH = Path(hardware.__file__)


def test_module_imports_only_the_standard_library():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports break loading by path"
            imported.add((node.module or "").split(".")[0])
    imported.discard("__future__")
    assert imported <= sys.stdlib_module_names, imported - sys.stdlib_module_names


def test_module_loads_by_path_like_setup_py(monkeypatch):
    name = "polder_hardware_by_path"
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    assert module.parse_llama_devices(LLAMA_VULKAN)[0].id == "Vulkan0"
    report = _full_report()
    # The by-path module reads what the installed one wrote, with its own classes.
    loaded = module.HardwareReport.from_json(report.to_json())
    assert loaded.to_dict() == report.to_dict()
    assert isinstance(loaded, module.HardwareReport)


# ---------------------------------------------------------------------------
# Real hardware (each runs on its own platform only)
# ---------------------------------------------------------------------------


def _assert_real_report(report: HardwareReport) -> None:
    json.loads(report.to_json())
    assert (report.memory.visible_bytes or 0) > 256 * MIB
    assert (report.cpu.logical_cores or 0) >= 1
    assert report.arch in ("x86_64", "arm64", "x86")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_real_macos():
    report = hardware.detect_hardware()
    _assert_real_report(report)
    assert report.os == "macos"
    assert not any(e.startswith("sysctl") for e in report.errors), report.errors


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_real_linux():
    report = hardware.detect_hardware()
    _assert_real_report(report)
    assert report.os == "linux"
    assert report.cpu.avx2 is not None or report.arch == "arm64"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_real_windows():
    report = hardware.detect_hardware()
    _assert_real_report(report)
    assert report.os == "windows"
    assert report.cpu.physical_cores
    assert report.memory.installed_bytes is None or report.memory.installed_bytes > 0
    # DXGI enumeration itself must work; a CI runner may only have the Basic Render Driver.
    assert not any(e.startswith("gpu.dxgi") for e in report.errors), report.errors
