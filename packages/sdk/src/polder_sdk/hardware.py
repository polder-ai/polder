"""Hardware detection: what this machine has, as a JSON report.

Answers the questions a profile choice depends on (operating system and CPU
architecture, memory, CPU features, and GPUs with their memory) without asking
the user. It only reports facts; choosing a profile from them is a separate
step.

Two stages:

1. **System probes** (always): OS and architecture, visible and installed RAM,
   CPU cores and AVX2/AVX-512/NEON, and GPUs from the platform's own sources:
   DXGI on Windows, ``system_profiler`` on macOS, ``/sys/class/drm`` on Linux,
   plus ``nvidia-smi`` when it is on PATH.
2. **llama.cpp devices** (optional, :func:`probe_llama_devices`): runs
   ``llama-server --list-devices`` from an installed llama.cpp and parses the
   devices its backends see, with their total and free memory.

``unified_memory`` is True for a GPU that shares system memory, and None when
nothing says so either way. ``unified_memory_source`` tells how it is known:
``"reported"`` (Vulkan's ``uma`` flag; Apple Silicon) or ``"inferred"`` from
memory figures on Windows, where the pinned llama.cpp builds print no ``uma``
flag (see :func:`infer_unified_memory`).

Every probe is best-effort: a probe that fails or times out adds a line to
``HardwareReport.errors`` and the report carries on with what it has. Nothing
here raises on a machine it does not understand, and every subprocess runs
with a short timeout.

Windows note: ``platform.machine()`` and friends route through WMI on Python
3.12+, which can hang indefinitely when the WMI service is wedged (see
``polder_sdk.device``). This module never calls them, nor WMI itself, on
Windows; it reads the environment and calls kernel32 and DXGI through ctypes.
``Win32_VideoController.AdapterRAM`` is not used either: it is a 32-bit field
that wraps at 4 GB.

Self-contained on purpose: this file imports the standard library only and
nothing from ``polder_sdk``, so ``tools/setup.py`` can load it by path before
the workspace environment exists::

    spec = importlib.util.spec_from_file_location(
        "polder_hardware", "packages/sdk/src/polder_sdk/hardware.py")

Usage::

    python -m polder_sdk.hardware                       # stage 1, JSON on stdout
    python -m polder_sdk.hardware --with-llama runtime/llama.cpp/current/llama-server

    from polder_sdk.hardware import cpu_name, detect_hardware, read_report
    report = detect_hardware()
    name = cpu_name()  # the CPU brand string alone, without the other probes
    saved = read_report("hardware-report.json")  # a saved report; no probes run

A saved report is read back with :meth:`HardwareReport.from_json` or
:func:`read_report`. Both accept every ``schema_version`` up to the current one,
ignore keys they do not know, and raise :class:`HardwareReportError` (naming the
field) for anything else that is not a report.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# Short timeouts: a probe that takes longer is broken, and a missing fact is
# better than a setup that hangs.
SYSCTL_TIMEOUT_S = 5.0
SYSTEM_PROFILER_TIMEOUT_S = 15.0
NVIDIA_SMI_TIMEOUT_S = 10.0
DXGI_TIMEOUT_S = 10.0
# Backend initialization (Vulkan in particular) can take a few seconds.
LLAMA_LIST_DEVICES_TIMEOUT_S = 30.0

MIB = 1024 * 1024

# A real report is a few KB; a file this large is not one, and is refused before it is parsed.
MAX_REPORT_BYTES = 1 * MIB
# Further bounds on a saved report, so a report from a stranger cannot overflow the profile
# arithmetic, make name matching quadratic, or fill a terminal: integers (bytes, cores) lie in
# 0..MAX_REPORT_INT, lists have a fixed number of entries, strings a fixed length.
MAX_REPORT_INT = 2**63
MAX_REPORT_DEVICES = 64  # entries in ``gpus`` and in ``llama.devices``
MAX_REPORT_ERRORS = 256  # entries in ``errors`` and in ``llama.errors``
MAX_REPORT_STRING = 1024  # characters in any string field except an error line
MAX_REPORT_ERROR_STRING = 4096  # characters in one ``errors`` line
# llama-server's exit code: negative for a signal on POSIX, an unsigned 32-bit status on Windows.
MIN_RETURNCODE = -(2**31)
MAX_RETURNCODE = 2**32

VENDOR_MICROSOFT = 0x1414  # Microsoft Basic Render Driver (software rasterizer)
VENDOR_NAMES: dict[int, str] = {
    0x1002: "amd",
    0x1022: "amd",
    0x10DE: "nvidia",
    0x8086: "intel",
    0x106B: "apple",
    0x1414: "microsoft",
    0x5143: "qualcomm",
    0x4D4F4351: "qualcomm",  # "QCOM", as Snapdragon adapters report it through DXGI
}

# Windows IsProcessorFeaturePresent feature ids (winnt.h).
PF_ARM_NEON_INSTRUCTIONS_AVAILABLE = 19
PF_AVX2_INSTRUCTIONS_AVAILABLE = 40
PF_AVX512F_INSTRUCTIONS_AVAILABLE = 41

# IMAGE_FILE_MACHINE_* values that IsWow64Process2 reports.
_WINDOWS_MACHINES: dict[int, str] = {0x8664: "x86_64", 0xAA64: "arm64", 0x014C: "x86"}

DXGI_ADAPTER_FLAG_SOFTWARE = 0x2

# Unified-memory inference on Windows (infer_unified_memory). Only these vendors make integrated
# GPUs whose DXGI memory figures the rules below understand; NVIDIA and others stay unknown.
INTEGRATED_GPU_VENDORS = frozenset({"amd", "intel"})
# A llama.cpp device that can address this much more than the adapter's dedicated memory is
# using system memory: a discrete card's device heap is its own VRAM.
LLAMA_TOTAL_OVER_DEDICATED = 1.1
# The firmware carve-out (installed minus visible RAM) is the adapter's dedicated memory when it
# lies between this share of it and the dedicated memory plus the slack (other firmware
# reservations).
CARVE_OUT_MIN_SHARE = 0.9
CARVE_OUT_SLACK_BYTES = 2 * 1024 * MIB

UNIFIED_REPORTED = "reported"
UNIFIED_INFERRED = "inferred"

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass
class CpuInfo:
    """CPU name, core counts, and the SIMD features llama.cpp builds care about."""

    name: str = ""
    logical_cores: int | None = None
    physical_cores: int | None = None
    avx2: bool | None = None
    avx512f: bool | None = None
    neon: bool | None = None


@dataclass
class MemoryInfo:
    """System memory in bytes.

    ``visible_bytes`` is what the OS can use. ``installed_bytes`` is the
    physical amount where it is cheaply known (Windows; macOS, where nothing is
    reserved); on machines with a firmware GPU carve-out it is larger than
    ``visible_bytes``.
    """

    visible_bytes: int | None = None
    installed_bytes: int | None = None


@dataclass
class GpuInfo:
    """One GPU as a system probe sees it. Unknown values are None."""

    source: str
    name: str | None = None
    vendor: str = "unknown"
    vendor_id: str | None = None
    device_id: str | None = None
    dedicated_memory_bytes: int | None = None
    shared_memory_bytes: int | None = None
    unified_memory: bool | None = None
    # "reported", "inferred", or None while unified_memory is unknown.
    unified_memory_source: str | None = None
    driver: str | None = None
    pci_slot: str | None = None
    cores: int | None = None


@dataclass
class LlamaDevice:
    """One device from ``llama-server --list-devices``."""

    id: str
    backend: str
    name: str
    total_bytes: int | None = None
    free_bytes: int | None = None
    unified_memory: bool | None = None
    # "reported", "inferred", or None while unified_memory is unknown.
    unified_memory_source: str | None = None


@dataclass
class LlamaProbe:
    """Result of stage 2: the devices an installed llama.cpp can use."""

    server_path: str
    returncode: int | None = None
    devices: list[LlamaDevice] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class HardwareReport:
    """Everything the probes found, plus what they could not find in ``errors``.

    ``os`` and ``arch`` use the names of ``tools/llama.yaml`` (``windows``,
    ``macos``, ``linux``; ``x86_64``, ``arm64``); ``platform`` uses the names
    of a profile's ``match.platform`` (``Windows``, ``Darwin``, ``Linux``).
    ``arch`` is the machine's native architecture; ``python_arch`` is the
    interpreter's, which differs under emulation (``translated``).
    """

    os: str
    platform: str
    os_version: str = ""
    arch: str = ""
    python_arch: str = ""
    translated: bool = False
    cpu: CpuInfo = field(default_factory=CpuInfo)
    memory: MemoryInfo = field(default_factory=MemoryInfo)
    gpus: list[GpuInfo] = field(default_factory=list)
    llama: LlamaProbe | None = None
    errors: list[str] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)

    @classmethod
    def from_dict(cls, data: object) -> HardwareReport:
        """Inverse of :meth:`to_dict`, for a report that was saved earlier.

        Applies no limit on the size of ``data``; use :func:`read_report` for a file from
        someone else.

        Accepts every ``schema_version`` from 1 to :data:`SCHEMA_VERSION`, ignores keys it does
        not know, and fills keys an older report lacks with the defaults. Nothing is inferred or
        corrected: ``from_dict(r.to_dict()) == r``. Raises :class:`HardwareReportError`.
        """
        return _report_from(data)

    @classmethod
    def from_json(cls, text: str | bytes) -> HardwareReport:
        """Parse JSON text (or UTF-8/UTF-16/UTF-32 bytes) with :meth:`from_dict`.

        Applies no limit on the size of ``text``; use :func:`read_report` for a file from
        someone else.
        """
        try:
            data = json.loads(text)
        except RecursionError:
            raise HardwareReportError("not valid JSON: nested too deeply") from None
        except ValueError as exc:
            raise HardwareReportError(f"not valid JSON: {exc}") from None
        return _report_from(data)


class HardwareReportError(ValueError):
    """A saved hardware report cannot be read.

    ``field`` is the path of the offending field (``gpus[0].dedicated_memory_bytes``), or None
    when the problem is not about one field (not JSON, too large).
    """

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------------------
# Reading a saved report (the inverse of to_dict)
# ---------------------------------------------------------------------------
# Explicit builders and typed readers instead of type hints: with ``from __future__ import
# annotations`` and loading by path, annotations are strings that cannot always be resolved.


def _kind(value: object) -> str:
    """How a JSON value is named in an error message."""
    if value is None:
        return "null"
    if isinstance(value, str):
        text = value if len(value) <= 40 else value[:37] + "..."
        return json.dumps(text)
    if isinstance(value, (bool, int, float)):
        number = json.dumps(value)
        return number if len(number) <= 40 else number[:37] + "..."
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


def _fail(path: str, problem: str) -> HardwareReportError:
    return HardwareReportError(f"{path}: {problem}", field=path)


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _obj(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(path, f"expected an object, got {_kind(value)}")
    return value


def _check_text(value: str, where: str, limit: int = MAX_REPORT_STRING) -> None:
    """Refuse a string that is too long or would be unsafe to print (control characters)."""
    if len(value) > limit:
        raise _fail(where, f"{len(value)} characters; at most {limit} are allowed")
    # isprintable() is also False for spaces such as U+00A0; those are harmless in a terminal.
    if not all(ch.isprintable() or unicodedata.category(ch) == "Zs" for ch in value):
        raise _fail(where, "contains control characters")


def _str(obj: dict[str, Any], key: str, path: str, default: str | None = None) -> str:
    where = _join(path, key)
    if key not in obj:
        if default is None:
            raise _fail(where, "missing")
        return default
    value = obj[key]
    if not isinstance(value, str):
        raise _fail(where, f"expected a string, got {_kind(value)}")
    _check_text(value, where)
    return value


def _opt_str(obj: dict[str, Any], key: str, path: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    where = _join(path, key)
    if not isinstance(value, str):
        raise _fail(where, f"expected a string or null, got {_kind(value)}")
    _check_text(value, where)
    return value


def _bool(obj: dict[str, Any], key: str, path: str, default: bool) -> bool:
    value = obj.get(key, default)
    if not isinstance(value, bool):
        raise _fail(_join(path, key), f"expected true or false, got {_kind(value)}")
    return value


def _opt_bool(obj: dict[str, Any], key: str, path: str) -> bool | None:
    value = obj.get(key)
    if value is not None and not isinstance(value, bool):
        raise _fail(_join(path, key), f"expected true, false or null, got {_kind(value)}")
    return value


def _opt_int(
    obj: dict[str, Any],
    key: str,
    path: str,
    low: int = 0,
    high: int = MAX_REPORT_INT,
) -> int | None:
    value = obj.get(key)
    if value is None:
        return None
    where = _join(path, key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _fail(where, f"expected a whole number or null, got {_kind(value)}")
    if not low <= value <= high:
        raise _fail(
            where, f"expected a whole number from {low} to {high} or null, got {_kind(value)}"
        )
    return value


def _check_count(value: list[Any], where: str, limit: int) -> None:
    if len(value) > limit:
        raise _fail(where, f"{len(value)} entries; a report has at most {limit}")


def _str_list(obj: dict[str, Any], key: str, path: str) -> list[str]:
    """Error lines: probe text, so newlines are fine, and longer lines are allowed."""
    where = _join(path, key)
    value = obj.get(key, [])
    if not isinstance(value, list):
        raise _fail(where, f"expected a list of strings, got {_kind(value)}")
    _check_count(value, where, MAX_REPORT_ERRORS)
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise _fail(f"{where}[{index}]", f"expected a string, got {_kind(item)}")
        if len(item) > MAX_REPORT_ERROR_STRING:
            raise _fail(
                f"{where}[{index}]",
                f"{len(item)} characters; at most {MAX_REPORT_ERROR_STRING} are allowed",
            )
    return list(value)


def _list_of[T](
    obj: dict[str, Any], key: str, path: str, build: Callable[[dict[str, Any], str], T]
) -> list[T]:
    where = _join(path, key)
    value = obj.get(key, [])
    if not isinstance(value, list):
        raise _fail(where, f"expected a list, got {_kind(value)}")
    _check_count(value, where, MAX_REPORT_DEVICES)
    return [build(_obj(item, f"{where}[{i}]"), f"{where}[{i}]") for i, item in enumerate(value)]


def _cpu_from(obj: dict[str, Any], path: str) -> CpuInfo:
    d = CpuInfo()
    return CpuInfo(
        name=_str(obj, "name", path, d.name),
        logical_cores=_opt_int(obj, "logical_cores", path),
        physical_cores=_opt_int(obj, "physical_cores", path),
        avx2=_opt_bool(obj, "avx2", path),
        avx512f=_opt_bool(obj, "avx512f", path),
        neon=_opt_bool(obj, "neon", path),
    )


def _memory_from(obj: dict[str, Any], path: str) -> MemoryInfo:
    return MemoryInfo(
        visible_bytes=_opt_int(obj, "visible_bytes", path),
        installed_bytes=_opt_int(obj, "installed_bytes", path),
    )


def _gpu_from(obj: dict[str, Any], path: str) -> GpuInfo:
    d = GpuInfo(source="")
    return GpuInfo(
        source=_str(obj, "source", path),
        name=_opt_str(obj, "name", path),
        vendor=_str(obj, "vendor", path, d.vendor),
        vendor_id=_opt_str(obj, "vendor_id", path),
        device_id=_opt_str(obj, "device_id", path),
        dedicated_memory_bytes=_opt_int(obj, "dedicated_memory_bytes", path),
        shared_memory_bytes=_opt_int(obj, "shared_memory_bytes", path),
        unified_memory=_opt_bool(obj, "unified_memory", path),
        unified_memory_source=_opt_str(obj, "unified_memory_source", path),
        driver=_opt_str(obj, "driver", path),
        pci_slot=_opt_str(obj, "pci_slot", path),
        cores=_opt_int(obj, "cores", path),
    )


def _llama_device_from(obj: dict[str, Any], path: str) -> LlamaDevice:
    return LlamaDevice(
        id=_str(obj, "id", path),
        backend=_str(obj, "backend", path),
        name=_str(obj, "name", path),
        total_bytes=_opt_int(obj, "total_bytes", path),
        free_bytes=_opt_int(obj, "free_bytes", path),
        unified_memory=_opt_bool(obj, "unified_memory", path),
        unified_memory_source=_opt_str(obj, "unified_memory_source", path),
    )


def _llama_probe_from(obj: dict[str, Any], path: str) -> LlamaProbe:
    return LlamaProbe(
        server_path=_str(obj, "server_path", path),
        returncode=_opt_int(obj, "returncode", path, MIN_RETURNCODE, MAX_RETURNCODE),
        devices=_list_of(obj, "devices", path, _llama_device_from),
        errors=_str_list(obj, "errors", path),
    )


def _sub_object(obj: dict[str, Any], key: str) -> dict[str, Any]:
    """The object under ``key`` (an empty one when the key is absent)."""
    return _obj(obj.get(key, {}), key)


def _report_from(data: object) -> HardwareReport:
    if not isinstance(data, dict):
        raise HardwareReportError(
            f"not a hardware report: the top level is {_kind(data)}, expected an object"
        )
    if "schema_version" not in data:
        raise _fail(
            "schema_version",
            "missing; this is not a report from python -m polder_sdk.hardware",
        )
    version = data["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise _fail(
            "schema_version",
            f"expected a whole number from 1 to {SCHEMA_VERSION}, got {_kind(version)}",
        )
    if version > SCHEMA_VERSION:
        raise _fail(
            "schema_version",
            f"the report has version {version} and this Polder reads up to {SCHEMA_VERSION}; "
            "make the report with this version or update Polder",
        )
    d = HardwareReport(os="", platform="")
    llama = data.get("llama")
    return HardwareReport(
        os=_str(data, "os", ""),
        platform=_str(data, "platform", ""),
        os_version=_str(data, "os_version", "", d.os_version),
        arch=_str(data, "arch", "", d.arch),
        python_arch=_str(data, "python_arch", "", d.python_arch),
        translated=_bool(data, "translated", "", d.translated),
        cpu=_cpu_from(_sub_object(data, "cpu"), "cpu"),
        memory=_memory_from(_sub_object(data, "memory"), "memory"),
        gpus=_list_of(data, "gpus", "", _gpu_from),
        llama=None if llama is None else _llama_probe_from(_obj(llama, "llama"), "llama"),
        errors=_str_list(data, "errors", ""),
        schema_version=version,
    )


def read_report(path: str | Path) -> HardwareReport:
    """Read a saved report (``python -m polder_sdk.hardware > file``) from ``path``.

    Reads UTF-8, UTF-8 with a BOM, and UTF-16 with a BOM (what Windows PowerShell 5.1 writes for
    ``>``). Raises ``OSError`` when the file cannot be read and :class:`HardwareReportError`
    when it is too large or not a report; no probe runs.
    """
    file = Path(path)
    size = file.stat().st_size
    if size > MAX_REPORT_BYTES:
        raise _too_large(size)
    with file.open("rb") as handle:
        raw = handle.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise _too_large(len(raw))
    return HardwareReport.from_json(raw)


def _too_large(size: int) -> HardwareReportError:
    return HardwareReportError(
        f"{size} bytes is too large for a hardware report (the limit is {MAX_REPORT_BYTES} bytes)"
    )


# ---------------------------------------------------------------------------
# Subprocesses
# ---------------------------------------------------------------------------


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


# A runner executes an argument list with a timeout in seconds. It may raise
# OSError (not found) or subprocess.TimeoutExpired; the probes catch both.
Runner = Callable[[Sequence[str], float], CommandResult]


def run_command(cmd: Sequence[str], timeout: float) -> CommandResult:
    """Default runner: no shell, captured UTF-8 output, killed after ``timeout``."""
    done = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return CommandResult(done.returncode, done.stdout or "", done.stderr or "")


def _try_run(
    runner: Runner, cmd: Sequence[str], timeout: float, errors: list[str], label: str
) -> CommandResult | None:
    """Run ``cmd``; on failure record ``label: reason`` in ``errors`` and return None."""
    try:
        return runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        errors.append(f"{label}: timed out after {timeout:g}s")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors.append(f"{label}: {type(exc).__name__}: {exc}")
    return None


def _call_with_deadline[T](fn: Callable[[], T], timeout: float) -> T:
    """Run ``fn`` in a daemon thread and give up after ``timeout`` seconds.

    For in-process calls (DXGI through ctypes) that cannot be interrupted: on a
    timeout the thread is abandoned and a ``TimeoutError`` is raised.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=target, name="polder-hardware-probe", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"timed out after {timeout:g}s")
    if "error" in box:
        raise box["error"]
    value: T = box["value"]
    return value


# ---------------------------------------------------------------------------
# Small helpers (pure)
# ---------------------------------------------------------------------------


def normalize_arch(machine: str) -> str:
    """Map an OS or interpreter machine string to ``x86_64``, ``arm64``, or ``x86``."""
    value = machine.strip().lower()
    if value in ("x86_64", "amd64", "x64", "em64t", "win-amd64"):
        return "x86_64"
    if value in ("arm64", "aarch64", "arm64e", "armv8", "win-arm64"):
        return "arm64"
    if value in ("x86", "i386", "i486", "i586", "i686", "win32"):
        return "x86"
    return value


def vendor_name(vendor_id: int | None) -> str:
    if vendor_id is None:
        return "unknown"
    return VENDOR_NAMES.get(vendor_id, "unknown")


def _hex_id(value: int | None, width: int = 4) -> str | None:
    return None if value is None else f"0x{value:0{width}x}"


def _parse_int(text: str | None) -> int | None:
    """Decimal or ``0x`` hex integer, or None."""
    if text is None:
        return None
    value = text.strip()
    try:
        return int(value, 16) if value.lower().startswith("0x") else int(value)
    except ValueError:
        return None


_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(KB|MB|GB|TB|KiB|MiB|GiB|TiB)", re.IGNORECASE)
_SIZE_FACTORS = {"k": 1024, "m": MIB, "g": 1024 * MIB, "t": 1024 * 1024 * MIB}


def parse_size(text: str | None) -> int | None:
    """``"1536 MB"`` or ``"4 GB"`` (binary units, as macOS reports them) to bytes."""
    if not text:
        return None
    match = _SIZE.search(text)
    if not match:
        return None
    return int(float(match.group(1)) * _SIZE_FACTORS[match.group(2)[0].lower()])


# ---------------------------------------------------------------------------
# Linux: /proc and /sys parsers
# ---------------------------------------------------------------------------


@dataclass
class CpuinfoFacts:
    name: str = ""
    flags: frozenset[str] = frozenset()
    physical_cores: int | None = None


def parse_cpuinfo(text: str) -> CpuinfoFacts:
    """Name, feature flags, and physical core count from ``/proc/cpuinfo``.

    x86 lists features under ``flags``, arm64 under ``Features`` (where NEON is
    ``asimd``). Physical cores are the distinct ``(physical id, core id)``
    pairs, when the kernel reports them.
    """
    name = ""
    flags: frozenset[str] | None = None
    cores: set[tuple[str, str]] = set()
    physical_id = "0"
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip().lower()
        value = value.strip()
        if key == "model name" and not name:
            name = value
        elif key in ("flags", "features") and flags is None:
            flags = frozenset(value.lower().split())
        elif key == "physical id":
            physical_id = value
        elif key == "core id":
            cores.add((physical_id, value))
    return CpuinfoFacts(name=name, flags=flags or frozenset(), physical_cores=len(cores) or None)


def parse_meminfo_total(text: str) -> int | None:
    """``MemTotal`` from ``/proc/meminfo`` in bytes."""
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                factor = 1024 if len(parts) < 3 or parts[2].lower() == "kb" else 1
                return int(parts[1]) * factor
    return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _uevent(text: str | None) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


_CARD = re.compile(r"^card(\d+)$")


def probe_drm(sysfs_root: Path) -> list[GpuInfo]:
    """GPUs from ``<sysfs_root>/class/drm/card*/device``.

    amdgpu also exposes ``mem_info_vram_total`` (dedicated, or the firmware
    carve-out on an APU) and ``mem_info_gtt_total`` (system memory the GPU can
    map), both in bytes. Connector entries (``card0-DP-1``) are skipped.
    """
    drm = sysfs_root / "class" / "drm"
    cards: list[tuple[int, Path]] = []
    for entry in drm.iterdir():
        match = _CARD.match(entry.name)
        if match:
            cards.append((int(match.group(1)), entry))
    gpus: list[GpuInfo] = []
    for _, card in sorted(cards):
        device = card / "device"
        vendor_id = _parse_int(_read(device / "vendor"))
        if vendor_id is None:
            continue  # not a PCI device (simpledrm and similar)
        uevent = _uevent(_read(device / "uevent"))
        product = _read(device / "product_name")
        gpus.append(
            GpuInfo(
                source="drm",
                name=product or None,
                vendor=vendor_name(vendor_id),
                vendor_id=_hex_id(vendor_id),
                device_id=_hex_id(_parse_int(_read(device / "device"))),
                dedicated_memory_bytes=_parse_int(_read(device / "mem_info_vram_total")),
                shared_memory_bytes=_parse_int(_read(device / "mem_info_gtt_total")),
                driver=uevent.get("DRIVER") or None,
                pci_slot=(uevent.get("PCI_SLOT_NAME") or "").lower() or None,
            )
        )
    return gpus


# ---------------------------------------------------------------------------
# NVIDIA
# ---------------------------------------------------------------------------

NVIDIA_SMI_QUERY = ("--query-gpu=name,memory.total,pci.bus_id", "--format=csv,noheader,nounits")


def parse_nvidia_smi(text: str) -> list[GpuInfo]:
    """Parse ``nvidia-smi --query-gpu=name,memory.total[,pci.bus_id]`` CSV output.

    ``memory.total`` is in MiB with ``nounits``. Lines that do not fit (warnings,
    ``[N/A]`` values) are skipped or keep the value as None.
    """
    gpus: list[GpuInfo] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            continue
        memory = _parse_int(parts[1])
        if memory is None and not re.fullmatch(r"\[?N/A\]?", parts[1], re.IGNORECASE):
            continue
        bus = parts[2].lower() if len(parts) > 2 else ""
        gpus.append(
            GpuInfo(
                source="nvidia-smi",
                name=parts[0],
                vendor="nvidia",
                vendor_id=_hex_id(0x10DE),
                dedicated_memory_bytes=memory * MIB if memory is not None else None,
                driver="nvidia",
                # nvidia-smi prints a 32-bit domain (00000000:01:00.0); sysfs a 16-bit one.
                pci_slot=bus[-12:] if re.search(r"[0-9a-f]{2}:[0-9a-f]{2}\.\d$", bus) else None,
            )
        )
    return gpus


def merge_nvidia(gpus: list[GpuInfo], smi: list[GpuInfo]) -> list[GpuInfo]:
    """Fold ``nvidia-smi`` results into GPUs another probe found.

    A GPU with the same PCI slot is enriched with the name and memory from
    nvidia-smi. NVIDIA GPUs that cannot be matched are replaced by the
    nvidia-smi list as a whole, so no card is reported twice.
    """
    if not smi:
        return gpus
    by_slot = {gpu.pci_slot: gpu for gpu in smi if gpu.pci_slot}
    nvidia = [gpu for gpu in gpus if gpu.vendor == "nvidia"]
    pairs = [(gpu, by_slot.get(gpu.pci_slot or "")) for gpu in nvidia]
    if nvidia and len(nvidia) == len(smi):
        matched = [(gpu, found) for gpu, found in pairs if found is not None]
        if len(matched) == len(nvidia):
            for gpu, found in matched:
                gpu.name = found.name
                gpu.dedicated_memory_bytes = found.dedicated_memory_bytes
                gpu.source = f"{gpu.source}+nvidia-smi"
            return gpus
    return [gpu for gpu in gpus if gpu.vendor != "nvidia"] + smi


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------

SYSCTL_KEYS = (
    "hw.memsize",
    "hw.physicalcpu",
    "hw.logicalcpu",
    "machdep.cpu.brand_string",
    "hw.optional.avx2_0",
    "hw.optional.avx512f",
    "hw.optional.neon",
    "sysctl.proc_translated",
)


def parse_sysctl(text: str) -> dict[str, str]:
    """``key: value`` lines from ``sysctl <keys>``. Unknown keys are simply absent."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and " " not in key.strip():
            values[key.strip()] = value.strip()
    return values


def _vendor_from_text(text: str) -> str:
    lowered = text.lower()
    for vendor in ("apple", "amd", "ati", "nvidia", "intel"):
        if vendor in lowered:
            return "amd" if vendor == "ati" else vendor
    return "unknown"


def parse_system_profiler(text: str, unified_memory_bytes: int | None = None) -> list[GpuInfo]:
    """GPUs from ``system_profiler SPDisplaysDataType -json``.

    Apple Silicon GPUs have no VRAM field; they share the unified memory, which
    the caller passes in (``hw.memsize``). Intel Macs report ``spdisplays_vram``
    or ``spdisplays_vram_shared`` as text (``"1536 MB"``). Only GPU fields are
    read: attached displays (and their serial numbers) are ignored.
    """
    data = json.loads(text)
    entries = data.get("SPDisplaysDataType") if isinstance(data, dict) else None
    gpus: list[GpuInfo] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("sppci_model") or entry.get("_name") or "") or None
        vendor_text = str(entry.get("spdisplays_vendor") or entry.get("sppci_vendor") or "")
        vendor_id = _parse_int(str(entry.get("spdisplays_vendor-id") or "") or None)
        vendor = vendor_name(vendor_id) if vendor_id is not None else "unknown"
        if vendor == "unknown":
            vendor = _vendor_from_text(f"{vendor_text} {name or ''}")
        dedicated = parse_size(str(entry.get("spdisplays_vram") or "") or None)
        shared = parse_size(str(entry.get("spdisplays_vram_shared") or "") or None)
        apple = vendor == "apple"
        if apple and shared is None:
            shared = unified_memory_bytes
        gpus.append(
            GpuInfo(
                source="system_profiler",
                name=name,
                vendor=vendor,
                vendor_id=_hex_id(vendor_id),
                device_id=_hex_id(_parse_int(str(entry.get("spdisplays_device-id") or "") or None)),
                dedicated_memory_bytes=dedicated,
                shared_memory_bytes=shared,
                unified_memory=True if apple else None,
                unified_memory_source=UNIFIED_REPORTED if apple else None,
                cores=_parse_int(str(entry.get("sppci_cores") or "") or None),
            )
        )
    return gpus


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


@dataclass
class DxgiAdapterDesc:
    """The fields of ``DXGI_ADAPTER_DESC1`` that the report uses."""

    description: str
    vendor_id: int
    device_id: int
    dedicated_video_memory: int
    dedicated_system_memory: int
    shared_system_memory: int
    flags: int = 0


def gpus_from_dxgi(adapters: Iterable[DxgiAdapterDesc]) -> list[GpuInfo]:
    """GpuInfo per hardware adapter; skips the Basic Render Driver and software adapters."""
    gpus: list[GpuInfo] = []
    for adapter in adapters:
        if adapter.vendor_id == VENDOR_MICROSOFT or adapter.flags & DXGI_ADAPTER_FLAG_SOFTWARE:
            continue
        gpus.append(
            GpuInfo(
                source="dxgi",
                name=adapter.description.strip() or None,
                vendor=vendor_name(adapter.vendor_id),
                vendor_id=_hex_id(adapter.vendor_id),
                device_id=_hex_id(adapter.device_id),
                dedicated_memory_bytes=adapter.dedicated_video_memory,
                shared_memory_bytes=adapter.shared_system_memory,
            )
        )
    return gpus


@dataclass
class WindowsProbes:
    """The Windows API calls the report needs, injectable so tests run on any OS.

    Each callable may raise; :func:`detect_hardware` records the error.
    """

    visible_memory: Callable[[], int | None]
    installed_memory: Callable[[], int | None]
    feature_present: Callable[[int], bool]
    physical_cores: Callable[[], int | None]
    native_machine: Callable[[], str | None]
    cpu_name: Callable[[], str]
    dxgi_adapters: Callable[[], list[DxgiAdapterDesc]]
    os_version: Callable[[], str]


def _win_visible_memory() -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes

    class _MemStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemStatus()
    status.dwLength = ctypes.sizeof(_MemStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError(f"GlobalMemoryStatusEx failed: {ctypes.GetLastError()}")
    return int(status.ullTotalPhys)


def _win_installed_memory() -> int | None:
    """``GetPhysicallyInstalledSystemMemory``: installed RAM from SMBIOS, in bytes."""
    if sys.platform != "win32":
        return None
    import ctypes

    kilobytes = ctypes.c_ulonglong(0)
    function = ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory
    function.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
    function.restype = ctypes.c_int
    if not function(ctypes.byref(kilobytes)):
        raise OSError(f"GetPhysicallyInstalledSystemMemory failed: {ctypes.GetLastError()}")
    return int(kilobytes.value) * 1024


def _win_feature_present(feature: int) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    function = ctypes.windll.kernel32.IsProcessorFeaturePresent
    function.argtypes = [ctypes.c_uint]
    function.restype = ctypes.c_int
    return bool(function(feature))


def _win_physical_cores() -> int | None:
    """Count ``RelationProcessorCore`` records from ``GetLogicalProcessorInformationEx``."""
    if sys.platform != "win32":
        return None
    import ctypes

    function = ctypes.windll.kernel32.GetLogicalProcessorInformationEx
    function.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    function.restype = ctypes.c_int
    relation_processor_core = 0
    length = ctypes.c_ulong(0)
    function(relation_processor_core, None, ctypes.byref(length))
    if not length.value:
        raise OSError(f"GetLogicalProcessorInformationEx failed: {ctypes.GetLastError()}")
    buffer = ctypes.create_string_buffer(length.value)
    if not function(relation_processor_core, buffer, ctypes.byref(length)):
        raise OSError(f"GetLogicalProcessorInformationEx failed: {ctypes.GetLastError()}")
    raw = buffer.raw[: length.value]
    count = 0
    offset = 0
    while offset + 8 <= len(raw):
        relationship = int.from_bytes(raw[offset : offset + 4], "little")
        size = int.from_bytes(raw[offset + 4 : offset + 8], "little")
        if size <= 0:
            break
        if relationship == relation_processor_core:
            count += 1
        offset += size
    return count or None


def _win_native_machine() -> str | None:
    """Native architecture from ``IsWow64Process2`` (sees through x64 emulation on ARM64)."""
    if sys.platform != "win32":
        return None
    import ctypes

    kernel32 = ctypes.windll.kernel32
    function = getattr(kernel32, "IsWow64Process2", None)
    if function is None:
        return None  # older than Windows 10 1709
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    function.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ushort),
        ctypes.POINTER(ctypes.c_ushort),
    ]
    function.restype = ctypes.c_int
    process_machine = ctypes.c_ushort(0)
    native_machine = ctypes.c_ushort(0)
    if not function(
        kernel32.GetCurrentProcess(), ctypes.byref(process_machine), ctypes.byref(native_machine)
    ):
        raise OSError(f"IsWow64Process2 failed: {ctypes.GetLastError()}")
    return _WINDOWS_MACHINES.get(native_machine.value)


def _win_cpu_name() -> str:
    """CPU brand string from the registry, else ``PROCESSOR_IDENTIFIER``. No WMI."""
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            if isinstance(value, str) and value.strip():
                return value.strip()
    except OSError:
        pass
    return os.environ.get("PROCESSOR_IDENTIFIER", "")


def _win_os_version() -> str:
    if sys.platform != "win32":
        return ""
    version = sys.getwindowsversion()
    return f"{version.major}.{version.minor}.{version.build}"


def _win_dxgi_adapters() -> list[DxgiAdapterDesc]:
    """Enumerate adapters with ``IDXGIFactory1::EnumAdapters1`` through raw COM vtables."""
    if sys.platform != "win32":
        raise OSError("DXGI is only available on Windows")
    import ctypes

    class _Guid(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_ulong),
            ("Data2", ctypes.c_ushort),
            ("Data3", ctypes.c_ushort),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _Luid(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_ulong), ("HighPart", ctypes.c_long)]

    class _AdapterDesc1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint),
            ("DeviceId", ctypes.c_uint),
            ("SubSysId", ctypes.c_uint),
            ("Revision", ctypes.c_uint),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", _Luid),
            ("Flags", ctypes.c_uint),
        ]

    # IID_IDXGIFactory1 {770aae78-f26f-4dba-a829-253c83d1b387}
    iid_factory1 = _Guid(
        0x770AAE78,
        0xF26F,
        0x4DBA,
        (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
    )
    # vtable slots: IUnknown 0-2, IDXGIObject 3-6, IDXGIFactory 7-11, IDXGIFactory1 12-13;
    # IDXGIAdapter 7-9, IDXGIAdapter1::GetDesc1 10.
    slot_release = 2
    slot_enum_adapters1 = 12
    slot_get_desc1 = 10
    dxgi_error_not_found = 0x887A0002

    release_type = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    enum_type = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
    )
    desc_type = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_AdapterDesc1))

    def slot(obj: ctypes.c_void_p, index: int) -> int:
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        address: int = vtable[index]
        return address

    create = ctypes.WinDLL("dxgi").CreateDXGIFactory1
    create.argtypes = [ctypes.POINTER(_Guid), ctypes.POINTER(ctypes.c_void_p)]
    create.restype = ctypes.c_long
    factory = ctypes.c_void_p()
    hr = create(ctypes.byref(iid_factory1), ctypes.byref(factory))
    if hr < 0 or not factory.value:
        raise OSError(f"CreateDXGIFactory1 failed: 0x{hr & 0xFFFFFFFF:08X}")
    adapters: list[DxgiAdapterDesc] = []
    try:
        enum_adapters1 = enum_type(slot(factory, slot_enum_adapters1))
        for index in range(64):
            adapter = ctypes.c_void_p()
            hr = enum_adapters1(factory, index, ctypes.byref(adapter))
            if (hr & 0xFFFFFFFF) == dxgi_error_not_found:
                break
            if hr < 0 or not adapter.value:
                raise OSError(f"EnumAdapters1({index}) failed: 0x{hr & 0xFFFFFFFF:08X}")
            try:
                desc = _AdapterDesc1()
                hr = desc_type(slot(adapter, slot_get_desc1))(adapter, ctypes.byref(desc))
                if hr < 0:
                    raise OSError(f"GetDesc1 failed: 0x{hr & 0xFFFFFFFF:08X}")
                adapters.append(
                    DxgiAdapterDesc(
                        description=str(desc.Description),
                        vendor_id=int(desc.VendorId),
                        device_id=int(desc.DeviceId),
                        dedicated_video_memory=int(desc.DedicatedVideoMemory),
                        dedicated_system_memory=int(desc.DedicatedSystemMemory),
                        shared_system_memory=int(desc.SharedSystemMemory),
                        flags=int(desc.Flags),
                    )
                )
            finally:
                release_type(slot(adapter, slot_release))(adapter)
    finally:
        release_type(slot(factory, slot_release))(factory)
    return adapters


def windows_probes() -> WindowsProbes:
    """The real Windows API calls (only usable on Windows)."""
    return WindowsProbes(
        visible_memory=_win_visible_memory,
        installed_memory=_win_installed_memory,
        feature_present=_win_feature_present,
        physical_cores=_win_physical_cores,
        native_machine=_win_native_machine,
        cpu_name=_win_cpu_name,
        dxgi_adapters=_win_dxgi_adapters,
        os_version=_win_os_version,
    )


# ---------------------------------------------------------------------------
# Stage 2: llama-server --list-devices
# ---------------------------------------------------------------------------

# "  Vulkan0: AMD Radeon(TM) 8060S Graphics (111227 MiB, 105666 MiB free)"
_LLAMA_DEVICE = re.compile(
    r"^\s*(?P<id>[A-Za-z][\w.-]*)\s*:\s*(?P<name>.*?)\s*"
    r"\(\s*(?P<total>\d+)\s*MiB\s*,\s*(?P<free>\d+)\s*MiB\s+free\s*\)\s*$"
)
# After the "Available devices:" header, a device line without memory figures.
_LLAMA_DEVICE_BARE = re.compile(r"^\s+(?P<id>[A-Za-z][\w.-]*\d)\s*:\s*(?P<name>\S.*?)\s*$")
# "ggml_vulkan: 0 = AMD Radeon(TM) 8060S Graphics (...) | uma: 1 | fp16: 1 | ..."
_VULKAN_UMA = re.compile(r"ggml_vulkan:\s*(?P<index>\d+)\s*=.*?\buma:\s*(?P<uma>[01])\b")

_BACKEND_PREFIXES = (
    ("vulkan", "vulkan"),
    ("metal", "metal"),
    ("mtl", "metal"),
    ("cuda", "cuda"),
    ("rocm", "rocm"),
    ("hip", "rocm"),
    ("sycl", "sycl"),
    ("opencl", "opencl"),
    ("cann", "cann"),
    ("blas", "blas"),
    ("cpu", "cpu"),
)


def _llama_backend(device_id: str) -> str:
    lowered = device_id.lower()
    for prefix, backend in _BACKEND_PREFIXES:
        if lowered.startswith(prefix):
            return backend
    return re.sub(r"\d+$", "", lowered) or lowered


def parse_llama_devices(text: str) -> list[LlamaDevice]:
    """Devices from ``llama-server --list-devices`` (stdout and stderr together).

    Reads every ``<Id>: <name> (<total> MiB, <free> MiB free)`` line, and, after
    the ``Available devices:`` header, ``<Id>N: <name>`` lines without memory
    figures. The Vulkan backend's ``uma: 1`` log flag marks a device that shares
    system memory. A CPU-only build lists no devices; that is an empty list,
    not an error. Lines in any other shape are ignored.
    """
    devices: list[LlamaDevice] = []
    seen: set[str] = set()
    uma: dict[str, bool] = {}
    in_list = False
    for line in text.splitlines():
        if line.strip().lower().startswith("available devices"):
            in_list = True
            continue
        flag = _VULKAN_UMA.search(line)
        if flag:
            uma[f"vulkan{flag.group('index')}"] = flag.group("uma") == "1"
            continue
        match = _LLAMA_DEVICE.match(line)
        if match:
            total: int | None = int(match.group("total")) * MIB
            free: int | None = int(match.group("free")) * MIB
        elif in_list and (match := _LLAMA_DEVICE_BARE.match(line)):
            total = free = None
        else:
            if in_list and line.strip() and not line[:1].isspace():
                in_list = False  # the list ended; later log lines are not devices
            continue
        device_id = match.group("id")
        if device_id.lower().startswith("ggml_") or device_id in seen:
            continue
        seen.add(device_id)
        devices.append(
            LlamaDevice(
                id=device_id,
                backend=_llama_backend(device_id),
                name=match.group("name").strip(),
                total_bytes=total,
                free_bytes=free,
            )
        )
    for device in devices:
        device.unified_memory = uma.get(device.id.lower())
        if device.unified_memory is not None:
            device.unified_memory_source = UNIFIED_REPORTED
    return devices


def probe_llama_devices(
    llama_server_path: str | Path,
    *,
    runner: Runner = run_command,
    timeout: float = LLAMA_LIST_DEVICES_TIMEOUT_S,
) -> LlamaProbe:
    """Run ``llama-server --list-devices`` and parse its device list. Never raises."""
    path = str(llama_server_path)
    probe = LlamaProbe(server_path=path)
    result = _try_run(runner, [path, "--list-devices"], timeout, probe.errors, "llama")
    if result is None:
        return probe
    probe.returncode = result.returncode
    probe.devices = parse_llama_devices(f"{result.stdout}\n{result.stderr}")
    if result.returncode != 0:
        probe.errors.append(f"llama: --list-devices exited with {result.returncode}")
    return probe


# ---------------------------------------------------------------------------
# Unified memory on Windows
# ---------------------------------------------------------------------------


def _device_name_key(name: str | None) -> str:
    """A GPU name for matching across sources: case, trademarks, and spacing ignored."""
    text = re.sub(r"\((?:tm|r)\)", "", (name or "").casefold())
    return " ".join(text.split())


def _carve_out_is_dedicated(gpu: GpuInfo, memory: MemoryInfo) -> bool:
    """Whether the firmware carve-out is this AMD/Intel adapter's dedicated memory."""
    dedicated, shared = gpu.dedicated_memory_bytes, gpu.shared_memory_bytes
    installed, visible = memory.installed_bytes, memory.visible_bytes
    if gpu.vendor not in INTEGRATED_GPU_VENDORS or dedicated is None or not shared:
        return False
    if installed is None or visible is None:
        return False
    carve_out = installed - visible
    return dedicated * CARVE_OUT_MIN_SHARE <= carve_out <= dedicated + CARVE_OUT_SLACK_BYTES


def _llama_sees_shared_memory(gpu: GpuInfo, device: LlamaDevice) -> bool:
    """Whether llama.cpp sees well beyond this AMD/Intel adapter's dedicated memory."""
    dedicated, shared = gpu.dedicated_memory_bytes, gpu.shared_memory_bytes
    if gpu.vendor not in INTEGRATED_GPU_VENDORS or dedicated is None or not shared:
        return False
    total = device.total_bytes
    return total is not None and total > dedicated * LLAMA_TOTAL_OVER_DEDICATED


def infer_unified_memory(report: HardwareReport) -> None:
    """Fill in ``unified_memory`` that no source reports, for the DXGI GPUs of a Windows report.

    DXGI has no unified-memory field, and on Windows the pinned Vulkan builds of llama.cpp print
    no ``uma`` flag, so an AMD Ryzen AI Max (Radeon 8060S) would stay unknown. An AMD or Intel
    adapter with shared system memory counts as unified (``unified_memory_source:
    "inferred"``) when either:

    * the firmware carve-out, installed minus visible RAM, is its dedicated memory: an
      integrated GPU's "dedicated" memory is system RAM set aside by the firmware, a discrete
      card's is its own VRAM and leaves the visible RAM alone; or
    * a llama.cpp device with the same name has a total over ``LLAMA_TOTAL_OVER_DEDICATED``
      times the dedicated memory: a discrete card's device heap is its VRAM.

    A llama.cpp device takes the value of the adapter with its name (only when exactly one has
    it), and the adapter that of a device reporting ``uma: 1``; a device reporting ``uma: 0``
    undoes an inference for its adapter. A reported value is never changed, and nothing here
    sets False: a GPU that matches neither rule, which includes every discrete card, stays None
    (unknown). ``SharedSystemMemory`` alone proves nothing, as Windows grants every adapter,
    discrete ones too, a share of system RAM.
    """
    gpus = [g for g in report.gpus if g.source == "dxgi"]
    for gpu in gpus:
        if gpu.unified_memory is None and _carve_out_is_dedicated(gpu, report.memory):
            gpu.unified_memory, gpu.unified_memory_source = True, UNIFIED_INFERRED
    if report.llama is None:
        return
    for device in report.llama.devices:
        key = _device_name_key(device.name)
        named = [g for g in gpus if key and _device_name_key(g.name) == key]
        if len(named) != 1:
            continue
        gpu = named[0]
        if device.unified_memory is False:
            # Reported by llama.cpp for this very device: it outranks an inference.
            if gpu.unified_memory_source == UNIFIED_INFERRED:
                gpu.unified_memory, gpu.unified_memory_source = None, None
            continue
        shared = _llama_sees_shared_memory(gpu, device)
        if device.unified_memory is None and (shared or gpu.unified_memory is True):
            device.unified_memory, device.unified_memory_source = True, UNIFIED_INFERRED
        if gpu.unified_memory is None and (shared or device.unified_memory is True):
            gpu.unified_memory, gpu.unified_memory_source = True, UNIFIED_INFERRED


# ---------------------------------------------------------------------------
# Stage 1: the system probes
# ---------------------------------------------------------------------------


def _os_names(platform: str) -> tuple[str, str]:
    if platform == "win32":
        return "windows", "Windows"
    if platform == "darwin":
        return "macos", "Darwin"
    if platform.startswith("linux"):
        return "linux", "Linux"
    return platform, platform


def _interpreter_machine() -> str:
    """The interpreter's architecture, without WMI on Windows."""
    if sys.platform == "win32":
        # win-amd64, win-arm64, or win32: compiled in, so no WMI round trip.
        return sysconfig.get_platform()
    import platform

    return platform.machine()


def _os_version() -> str:
    if sys.platform == "win32":
        return _win_os_version()
    import platform

    if sys.platform == "darwin":
        return platform.mac_ver()[0]
    return platform.release()


def _guard[T](errors: list[str], label: str, fn: Callable[[], T], default: T) -> T:
    """Call a probe; on any exception record ``label: reason`` and return ``default``."""
    try:
        return fn()
    except Exception as exc:
        errors.append(f"{label}: {type(exc).__name__}: {exc}")
        return default


def _fill_arch_defaults(cpu: CpuInfo, arch: str) -> None:
    """Features that follow from the architecture alone."""
    if arch == "arm64":
        cpu.avx2 = False if cpu.avx2 is None else cpu.avx2
        cpu.avx512f = False if cpu.avx512f is None else cpu.avx512f
        cpu.neon = True if cpu.neon is None else cpu.neon  # mandatory in AArch64
    elif arch in ("x86_64", "x86"):
        cpu.neon = False


def _probe_linux(report: HardwareReport, sysfs_root: Path, proc_root: Path, machine: str) -> None:
    report.arch = normalize_arch(machine)
    errors = report.errors
    cpuinfo_text = _guard(
        errors,
        "cpu.cpuinfo",
        lambda: (proc_root / "cpuinfo").read_text(encoding="utf-8", errors="replace"),
        "",
    )
    facts = parse_cpuinfo(cpuinfo_text)
    report.cpu.name = facts.name
    report.cpu.physical_cores = facts.physical_cores
    if facts.flags:
        if report.arch in ("x86_64", "x86"):
            report.cpu.avx2 = "avx2" in facts.flags
            report.cpu.avx512f = "avx512f" in facts.flags
        else:
            report.cpu.neon = "asimd" in facts.flags or "neon" in facts.flags
    meminfo_text = _guard(
        errors,
        "memory.meminfo",
        lambda: (proc_root / "meminfo").read_text(encoding="utf-8", errors="replace"),
        "",
    )
    report.memory.visible_bytes = parse_meminfo_total(meminfo_text)
    report.gpus = _guard(errors, "gpu.drm", lambda: probe_drm(sysfs_root), [])


def _probe_macos(report: HardwareReport, runner: Runner, machine: str) -> None:
    errors = report.errors
    result = _try_run(runner, ["sysctl", *SYSCTL_KEYS], SYSCTL_TIMEOUT_S, errors, "sysctl")
    values = parse_sysctl(result.stdout) if result else {}
    translated = values.get("sysctl.proc_translated") == "1"
    report.translated = translated
    report.arch = "arm64" if translated else normalize_arch(machine)
    report.cpu.name = values.get("machdep.cpu.brand_string", "")
    report.cpu.physical_cores = _parse_int(values.get("hw.physicalcpu"))
    report.cpu.logical_cores = _parse_int(values.get("hw.logicalcpu")) or report.cpu.logical_cores
    for key, attr in (
        ("hw.optional.avx2_0", "avx2"),
        ("hw.optional.avx512f", "avx512f"),
        ("hw.optional.neon", "neon"),
    ):
        if key in values:
            setattr(report.cpu, attr, values[key] == "1")
    memsize = _parse_int(values.get("hw.memsize"))
    report.memory.visible_bytes = memsize
    report.memory.installed_bytes = memsize  # nothing is carved out of unified memory
    profiler = _try_run(
        runner,
        ["system_profiler", "SPDisplaysDataType", "-json"],
        SYSTEM_PROFILER_TIMEOUT_S,
        errors,
        "gpu.system_profiler",
    )
    if profiler is not None:
        report.gpus = _guard(
            errors,
            "gpu.system_profiler",
            lambda: parse_system_profiler(profiler.stdout, memsize),
            [],
        )


def _probe_windows(
    report: HardwareReport, probes: WindowsProbes, environ: Mapping[str, str]
) -> bool:
    """Fill the report from Windows APIs; returns whether DXGI enumeration worked."""
    errors = report.errors
    # PROCESSOR_ARCHITEW6432 is set in a 32-bit process on 64-bit Windows and names the OS's
    # architecture; IsWow64Process2 also sees through x64 emulation on ARM64.
    env_arch = environ.get("PROCESSOR_ARCHITEW6432") or environ.get("PROCESSOR_ARCHITECTURE", "")
    native = _guard(errors, "arch.IsWow64Process2", probes.native_machine, None)
    report.arch = native or normalize_arch(env_arch) or report.python_arch
    report.translated = bool(report.python_arch) and report.arch != report.python_arch
    report.os_version = _guard(errors, "os.version", probes.os_version, "")
    report.cpu.name = _guard(errors, "cpu.name", probes.cpu_name, "")
    report.cpu.physical_cores = _guard(errors, "cpu.physical_cores", probes.physical_cores, None)
    if report.arch in ("x86_64", "x86"):
        # Windows builds that predate these feature ids report False even on capable CPUs.
        report.cpu.avx2 = _guard(
            errors, "cpu.avx2", lambda: probes.feature_present(PF_AVX2_INSTRUCTIONS_AVAILABLE), None
        )
        report.cpu.avx512f = _guard(
            errors,
            "cpu.avx512f",
            lambda: probes.feature_present(PF_AVX512F_INSTRUCTIONS_AVAILABLE),
            None,
        )
    elif report.arch == "arm64":
        report.cpu.neon = _guard(
            errors,
            "cpu.neon",
            lambda: probes.feature_present(PF_ARM_NEON_INSTRUCTIONS_AVAILABLE),
            None,
        )
    report.memory.visible_bytes = _guard(errors, "memory.visible", probes.visible_memory, None)
    report.memory.installed_bytes = _guard(
        errors, "memory.installed", probes.installed_memory, None
    )
    try:
        adapters = _call_with_deadline(probes.dxgi_adapters, DXGI_TIMEOUT_S)
    except Exception as exc:
        errors.append(f"gpu.dxgi: {type(exc).__name__}: {exc}")
        return False
    report.gpus = gpus_from_dxgi(adapters)
    return True


def detect_hardware(
    *,
    llama_server: str | Path | None = None,
    platform: str | None = None,
    machine: str | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Runner = run_command,
    which: Callable[[str], str | None] = shutil.which,
    sysfs_root: Path = Path("/sys"),
    proc_root: Path = Path("/proc"),
    windows: WindowsProbes | None = None,
) -> HardwareReport:
    """Probe this machine (stage 1) and, with ``llama_server``, its llama.cpp devices.

    Every keyword besides ``llama_server`` exists for tests: ``platform`` is a
    ``sys.platform`` value, ``machine`` the interpreter's architecture, and the
    rest replace the subprocess runner, PATH lookup, ``/sys`` and ``/proc``, and
    the Windows API calls. Never raises; failed probes are listed in ``errors``.
    """
    current = platform is None
    platform = sys.platform if platform is None else platform
    os_name, platform_name = _os_names(platform)
    report = HardwareReport(os=os_name, platform=platform_name)
    errors = report.errors
    if machine is None:
        machine = _guard(errors, "arch.interpreter", _interpreter_machine, "")
    report.python_arch = normalize_arch(machine)
    report.cpu.logical_cores = os.cpu_count()
    if current and platform != "win32":
        report.os_version = _guard(errors, "os.version", _os_version, "")

    windows_gpus_ok = False
    if os_name == "windows":
        probes = windows if windows is not None else windows_probes()
        windows_gpus_ok = _probe_windows(report, probes, os.environ if environ is None else environ)
    elif os_name == "macos":
        _probe_macos(report, runner, machine)
    elif os_name == "linux":
        _probe_linux(report, sysfs_root, proc_root, machine)
    else:
        report.arch = report.python_arch
        errors.append(f"platform: no probes for {platform!r}")
    _fill_arch_defaults(report.cpu, report.arch)

    # DXGI already reports NVIDIA cards with their memory; nvidia-smi fills in elsewhere.
    if os_name != "macos" and not windows_gpus_ok:
        smi = which("nvidia-smi")
        if smi:
            result = _try_run(
                runner, [smi, *NVIDIA_SMI_QUERY], NVIDIA_SMI_TIMEOUT_S, errors, "gpu.nvidia-smi"
            )
            if result is not None and result.returncode == 0:
                report.gpus = merge_nvidia(report.gpus, parse_nvidia_smi(result.stdout))
            elif result is not None:
                errors.append(f"gpu.nvidia-smi: exited with {result.returncode}")

    if llama_server is not None:
        report.llama = probe_llama_devices(llama_server, runner=runner)
    infer_unified_memory(report)
    return report


def cpu_name(
    *,
    platform: str | None = None,
    runner: Runner = run_command,
    proc_root: Path = Path("/proc"),
    windows: WindowsProbes | None = None,
) -> str:
    """The CPU brand string :func:`detect_hardware` reports, from the CPU-name probe alone.

    For callers that only need the name (the profile fingerprint check in every process
    banner): no DXGI, ``system_profiler``, or ``nvidia-smi``. Windows reads the registry's
    ``ProcessorNameString`` (``PROCESSOR_IDENTIFIER`` names only the family), macOS runs
    ``sysctl machdep.cpu.brand_string`` with a short timeout, Linux reads ``cpuinfo``. Never
    calls WMI and never raises: an unknown name is ``""``. The keywords exist for tests, as
    in :func:`detect_hardware`.
    """
    os_name, _ = _os_names(sys.platform if platform is None else platform)
    try:
        if os_name == "windows":
            probes = windows if windows is not None else windows_probes()
            return probes.cpu_name()
        if os_name == "macos":
            result = _try_run(
                runner, ["sysctl", "machdep.cpu.brand_string"], SYSCTL_TIMEOUT_S, [], "sysctl"
            )
            if result is None:
                return ""
            return parse_sysctl(result.stdout).get("machdep.cpu.brand_string", "")
        if os_name == "linux":
            text = (proc_root / "cpuinfo").read_text(encoding="utf-8", errors="replace")
            return parse_cpuinfo(text).name
    except Exception:
        return ""
    return ""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m polder_sdk.hardware",
        description="Report this machine's hardware (OS, CPU, memory, GPUs) as JSON.",
    )
    parser.add_argument(
        "--with-llama",
        metavar="PATH",
        type=Path,
        help="also run PATH (llama-server) with --list-devices and report its devices",
    )
    parser.add_argument(
        "--compact", action="store_true", help="print the JSON on one line instead of indented"
    )
    args = parser.parse_args(argv)
    report = detect_hardware(llama_server=args.with_llama)
    print(report.to_json(indent=None if args.compact else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
