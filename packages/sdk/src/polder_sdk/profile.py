"""Machine profiles: per-machine configuration overlays.

One deployment can span machines with materially different hardware, for
example a CPU-only 16 GB serving box, an AMD unified-memory ingest machine
with an integrated GPU, and an Apple Silicon laptop running MLX. Roughly a
dozen knobs differ between them: embedding device, batch size, whether the
shared embedding server is used, which classifier model and transport, the
VLM-OCR model, and scheduler activation.

Without profiles those differences end up in ad-hoc places: values baked
into the shared ``config.yaml`` files, a gitignored ``.env`` with
environment overrides, and manual edits on the ingest machine. That last one
is the painful part: ``config.yaml`` is tracked, so an ingest machine carries
local edits to a file every ``git pull`` wants to touch, and the
configuration a pipeline actually ran with is nowhere in git.

A profile is a sparse overlay: ``profiles/<id>.yaml`` names the machine and
deep-merges a handful of values over each component's ``config.yaml``. The
base config stays complete and runnable on its own, so with no profile
active the behavior is byte-identical to running without profiles.

Contract (this keeps the effective configuration explicit and reviewable):

* An overlay may only override keys that ALREADY EXIST in the base config.
  An unknown key is a hard error, never a silent no-op; otherwise a typo
  in a profile means a machine runs for months with a setting everyone
  believes is on. Set ``POLDER_PROFILE_STRICT=0`` to downgrade to warnings.
* Lists are replaced wholesale, never merged element-wise.
* Every component logs which profile is active and which paths it overrode.

Deliberately stdlib + PyYAML only: this module is imported by every config
loader, so it must never be able to drag ML libraries (or the fork-safety
hazards they bring on macOS) into a pipeline process.

Profile contract v2 (ADR 0010) adds selection: ``match`` rules describe the
hardware class a profile is for, :func:`select_profile` picks the most
specific profile for a :class:`~polder_sdk.hardware.HardwareReport`, and
``state.json`` records the choice with a hardware fingerprint so a hardware
change is proposed to the user instead of switching silently::

    python -m polder_sdk.profile select [--with-llama PATH | --report FILE] [--json]
    python -m polder_sdk.profile record <profile-id>

``select --report FILE`` selects for the hardware saved in FILE (the JSON from
``python -m polder_sdk.hardware``) instead of this computer: no probe runs and
state.json is neither read nor written.

``fit`` checks that the models a profile downloads fit in this computer's memory
(:mod:`polder_sdk.model_fit`); it takes the same ``--with-llama`` and ``--report``::

    python -m polder_sdk.profile fit <profile-id> [--with-llama PATH | --report FILE] [--json]

Usage:
    from polder_sdk.profile import apply_overlay
    raw = apply_overlay(raw, "confluence")
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from polder_sdk import paths

if TYPE_CHECKING:
    from polder_sdk.hardware import GpuInfo, HardwareReport, LlamaDevice

logger = logging.getLogger(__name__)

ENV_ROOT = "POLDER_ROOT"
ROOT_FILE_MARKERS = ("polder.yaml", "polder.example.yaml")
ENV_PROFILE = "POLDER_PROFILE"
ENV_PROFILES_DIR = "POLDER_PROFILES_DIR"
ENV_STRICT = "POLDER_PROFILE_STRICT"

#: How a checkout runs setup, as the fixes name it (the README: on Windows `py -3` in place of
#: `python3`, since `python3` there is often only the Microsoft Store's stub). Only for texts a
#: checkout reads; a bundle has no tools/setup.py and points to its browser or Polder.cmd.
SETUP_COMMAND = "python3 tools/setup.py"
SETUP_COMMAND_WINDOWS = "py -3 tools/setup.py"


def _is_windows() -> bool:
    return os.name == "nt"


def setup_invocation(windows: bool | None = None) -> str:
    """The command that runs ``tools/setup.py`` here, or on Windows if ``windows`` is set."""
    return (
        SETUP_COMMAND_WINDOWS if (_is_windows() if windows is None else windows) else SETUP_COMMAND
    )


def setup_command(profile: str, windows: bool | None = None) -> str:
    """The command that runs setup with ``profile`` on this platform, or on ``windows`` if set."""
    return f"{setup_invocation(windows)} --profile {profile}"


VALID_ROLES = ("serving", "ingest")
# Keys of `profile:` that describe the profile itself; every other key is a runtime block.
HEADER_KEYS = ("id", "role", "description", "match", "expect", "reason")

# Profiles already applied in this process, so a run that loads several
# components logs the banner once instead of once per config load.
_LOGGED: set[str] = set()


class ProfileError(RuntimeError):
    """A profile could not be loaded or is structurally invalid."""


class ProfileKeyError(ProfileError):
    """An overlay names a key that does not exist in the base config."""


@dataclass
class Profile:
    """One machine profile, as loaded from ``profiles/<id>.yaml``."""

    id: str
    role: str
    description: str = ""
    match: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)
    components: dict[str, Any] = field(default_factory=dict)
    # Runtime blocks that are not component overlays (llama, mlx, ...).
    # Kept raw so tools/ scripts can read them without this module needing
    # to know about every runner.
    runtime: dict[str, Any] = field(default_factory=dict)
    path: Path | None = None
    # Contract v2: the end of the user-facing recommendation sentence ("so ...").
    reason: str = ""

    @property
    def is_ingest(self) -> bool:
        return self.role == "ingest"

    @property
    def is_serving(self) -> bool:
        return self.role == "serving"


def strict_mode() -> bool:
    """Whether an unknown overlay key is fatal (default) or a warning."""
    return os.environ.get(ENV_STRICT, "1").strip() not in ("0", "false", "no")


def project_root(start: Path | None = None) -> Path:
    """Root of the Polder installation that holds ``profiles/`` and component configs.

    The SDK is an installed package, so its own location says nothing about where the
    deployment lives. Resolution order: ``POLDER_ROOT``; otherwise the nearest ancestor of
    ``start`` (default: the working directory) that contains a root marker (a ``profiles/``
    directory, ``polder.yaml`` or ``polder.example.yaml``); otherwise ``start`` itself.
    The TypeScript API gateway resolves the root with the same rules.
    """
    override = os.environ.get(ENV_ROOT, "").strip()
    if override:
        return Path(override).expanduser()
    origin = (start or Path.cwd()).resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / "profiles").is_dir() or any(
            (candidate / marker).is_file() for marker in ROOT_FILE_MARKERS
        ):
            return candidate
    return origin


def profiles_dir() -> Path:
    """Directory holding the profile YAMLs: ``POLDER_PROFILES_DIR`` or ``<root>/profiles``."""
    override = os.environ.get(ENV_PROFILES_DIR, "").strip()
    return Path(override).expanduser() if override else project_root() / "profiles"


def active_profile_id() -> str | None:
    """Return the profile id from ``POLDER_PROFILE``, or None when unset.

    Unset is a first-class state, not an error: it means "use the base
    config exactly as committed", which is how a machine without a profile
    has always behaved.
    """
    value = os.environ.get(ENV_PROFILE, "").strip()
    return value or None


def available_profiles(directory: Path | None = None) -> list[str]:
    """Profile ids present in ``directory`` (default: :func:`profiles_dir`), sorted."""
    directory = directory if directory is not None else profiles_dir()
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.yaml"))


#: A profile id is a file name: no separators, no leading dot, so it cannot leave the folder.
_PROFILE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def check_profile_id(profile_id: str) -> None:
    """Raise :class:`ProfileError` unless ``profile_id`` is a plain name (no path parts)."""
    if _PROFILE_ID_RE.fullmatch(profile_id) is None:
        raise ProfileError(
            f"invalid profile id {profile_id!a}: use letters, digits, '.', '_' and '-' only"
        )


def load_profile(profile_id: str, *, directory: Path | None = None) -> Profile:
    """Load and validate ``<directory>/<profile_id>.yaml`` (default: :func:`profiles_dir`).

    Raises:
        ProfileError: the id is not a plain name, the file is missing or unparseable, or it
            lacks a valid ``profile.id`` / ``profile.role``.
    """
    check_profile_id(profile_id)
    directory = directory if directory is not None else profiles_dir()
    path = directory / f"{profile_id}.yaml"
    if not path.is_file():
        known = ", ".join(available_profiles(directory)) or "(none)"
        raise ProfileError(
            f"unknown profile '{profile_id}': {path} does not exist. Available: {known}"
        )

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ProfileError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProfileError(f"{path}: the top level must be a mapping")

    header = raw.get("profile") or {}
    if not isinstance(header, dict):
        raise ProfileError(f"{path}: `profile:` must be a mapping")

    declared_id = str(header.get("id", "")).strip()
    if declared_id and declared_id != profile_id:
        raise ProfileError(
            f"{path}: profile.id is '{declared_id}' but the file is named "
            f"'{profile_id}.yaml'; keep them identical"
        )

    role = str(header.get("role", "")).strip()
    if role not in VALID_ROLES:
        raise ProfileError(
            f"{path}: profile.role must be {' or '.join(VALID_ROLES)}, "
            f"not '{role or '(empty)'}'. Code branches on role, never on id."
        )

    components = raw.get("components") or {}
    if not isinstance(components, dict):
        raise ProfileError(f"{path}: `components:` must be a mapping")

    match = validate_match(header.get("match"), str(path))
    validate_inference(header.get("inference"), str(path))
    validate_fusion(header.get(FUSION_PROFILE_BLOCK), str(path))

    runtime = {key: value for key, value in raw.items() if key not in ("profile", "components")}
    # The machine-level blocks (llama:, mlx:) are nested under `profile:`
    # in the schema; lift them so tools/ can read profile.runtime["llama"].
    for key, value in header.items():
        if key not in HEADER_KEYS:
            runtime[key] = value

    return Profile(
        id=profile_id,
        role=role,
        description=str(header.get("description", "")),
        match=match,
        expect=header.get("expect") or {},
        components=components,
        runtime=runtime,
        path=path,
        reason=str(header.get("reason") or "").strip(),
    )


def load_active_profile() -> Profile | None:
    """Load the profile named by ``POLDER_PROFILE``, or None when unset."""
    profile_id = active_profile_id()
    if profile_id is None:
        return None
    return load_profile(profile_id)


# ---------------------------------------------------------------------------
# Overlay merge
# ---------------------------------------------------------------------------


def _merge(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    trail: tuple[str, ...],
    applied: list[str],
    strict: bool,
    origin: str,
) -> dict[str, Any]:
    """Recursively merge ``overlay`` into ``base``, validating every path.

    ``base`` is mutated in place; callers pass a deep copy. Returns ``base``
    so the top-level call reads naturally.
    """
    for key, value in overlay.items():
        path = (*trail, str(key))
        dotted = ".".join(path)

        if key not in base:
            message = (
                f"{origin}: key '{dotted}' does not exist in the base config. "
                "An overlay may only override existing keys "
                "(typo? wrong component?)."
            )
            if strict:
                raise ProfileKeyError(message)
            logger.warning("%s — ignored (POLDER_PROFILE_STRICT=0)", message)
            continue

        current = base[key]
        if isinstance(value, dict):
            if not isinstance(current, dict):
                message = (
                    f"{origin}: '{dotted}' is a {type(current).__name__} in the "
                    "base config, but the overlay provides a mapping."
                )
                if strict:
                    raise ProfileKeyError(message)
                logger.warning("%s — ignored (POLDER_PROFILE_STRICT=0)", message)
                continue
            _merge(
                current,
                value,
                trail=path,
                applied=applied,
                strict=strict,
                origin=origin,
            )
            continue

        # Scalars and lists replace wholesale. Merging lists element-wise
        # would make "which sources are enabled" depend on ordering, which
        # is exactly the kind of invisible behavior profiles exist to avoid.
        base[key] = value
        applied.append(dotted)

    return base


def apply_overlay(
    raw: dict[str, Any] | None,
    component: str,
    *,
    profile: Profile | None = None,
) -> dict[str, Any] | None:
    """Deep-merge the active profile's overlay for ``component`` into ``raw``.

    Call this in a component's ``load_config`` directly after
    ``yaml.safe_load`` (and after env-var resolution, so a profile value is
    not itself subject to ``${VAR}`` substitution).

    Args:
        raw: the parsed base config. Returned unchanged when no profile is
            active, so existing behavior is preserved exactly.
        component: the component key inside ``components:``; use the folder
            id (``confluence``, ``filesystem``, ``jira``, ...).
        profile: pre-loaded profile; loaded from the environment when None.

    Returns:
        A new dict with the overlay applied, or ``raw`` itself when there is
        nothing to apply.

    Raises:
        ProfileError: unknown profile id.
        ProfileKeyError: the overlay names a key absent from the base config
            (unless ``POLDER_PROFILE_STRICT=0``).
    """
    if raw is None:
        return raw

    if profile is None:
        profile = load_active_profile()
    if profile is None:
        return raw

    _log_banner(profile)

    overlay = profile.components.get(component)
    if not overlay:
        logger.debug(
            "profile '%s' has no overlay for %s; base config unchanged",
            profile.id,
            component,
        )
        return raw
    if not isinstance(overlay, dict):
        raise ProfileError(f"{profile.path}: components.{component} must be a mapping")

    merged = copy.deepcopy(raw)
    applied: list[str] = []
    _merge(
        merged,
        overlay,
        trail=(),
        applied=applied,
        strict=strict_mode(),
        origin=f"{profile.path} (component {component})",
    )

    if applied:
        logger.info(
            "profile '%s' overrides %d key(s) in %s: %s",
            profile.id,
            len(applied),
            component,
            ", ".join(sorted(applied)),
        )
    return merged


def _log_banner(profile: Profile) -> None:
    """Log the active profile once per process."""
    if profile.id in _LOGGED:
        return
    _LOGGED.add(profile.id)
    logger.info(
        "machine profile active: %s (role=%s) from %s%s",
        profile.id,
        profile.role,
        profile.path,
        f" — {profile.description}" if profile.description else "",
    )
    for problem in fingerprint_problems(profile):
        logger.warning("profile '%s': %s", profile.id, problem)


# ---------------------------------------------------------------------------
# Machine fingerprint
# ---------------------------------------------------------------------------


def _cpu_name() -> str:
    """The CPU brand string, from the probe profile selection uses; never blocks or raises.

    :func:`polder_sdk.hardware.cpu_name` runs only the CPU-name probe: on Windows the
    registry's brand string, not ``PROCESSOR_IDENTIFIER`` (a family string without the
    brand), and never WMI (``platform.processor()`` hangs when Winmgmt is wedged, the hazard
    ``polder_sdk.device`` documents). Looked up through the module so tests can replace it.
    """
    from polder_sdk import hardware

    return hardware.cpu_name()


def _platform_name() -> str:
    if sys.platform == "win32":
        return "Windows"
    if sys.platform == "darwin":
        return "Darwin"
    return "Linux"


def _total_memory_gb() -> float | None:
    """Installed physical memory in GB, or None when it cannot be read."""
    try:
        if sys.platform == "win32":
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
                return None
            return float(status.ullTotalPhys) / (1024**3)
        return (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) / (1024**3)
    except (OSError, ValueError, AttributeError):
        return None


def fingerprint_problems(profile: Profile) -> list[str]:
    """Check the machine against ``profile.match`` and ``profile.expect``.

    Returns human-readable, operator-facing problems; never raises and never
    blocks. An explicit ``--profile`` always wins: running the wrong profile
    is loud, not forbidden, because a legitimate reason to do so exists
    (rebuilding an ingest shard from a spare machine).
    """
    problems: list[str] = []

    expected_platform = str(profile.match.get("platform", "")).strip()
    if expected_platform and expected_platform != _platform_name():
        problems.append(
            f"expected platform {expected_platform}, this machine is {_platform_name()}"
        )

    needle = str(profile.match.get("cpu_contains", "")).strip()
    if needle:
        cpu = _cpu_name()
        if cpu and needle.lower() not in cpu.lower():
            problems.append(f"CPU '{cpu}' does not contain '{needle}'")

    minimum = profile.expect.get("unified_memory_gb_min")
    if isinstance(minimum, (int, float)):
        total = _total_memory_gb()
        if total is not None and total + 2 < float(minimum):
            problems.append(
                f"profile expects >= {minimum} GB of memory, measured "
                f"{total:.0f} GB; models from this profile may not fit"
            )

    return problems


def overlay_paths(overlay: dict[str, Any], trail: tuple[str, ...] = ()) -> list[str]:
    """Dotted paths of the leaf values an overlay sets (``classifier.model``)."""
    paths: list[str] = []
    for key, value in overlay.items():
        path = (*trail, str(key))
        if isinstance(value, dict):
            paths.extend(overlay_paths(value, path))
        else:
            paths.append(".".join(path))
    return paths


def summary_lines(profile: Profile | None) -> list[str]:
    """Operator banner for the process runners.

    Besides the profile and machine it names, per component, which config
    paths the overlay overrides, so a machine setting (for example the
    classifier model on a CPU-only serving box) is visible in the startup
    output and not only in git.
    """
    if profile is None:
        return ["profile: (none) — base config as committed"]
    lines = [f"profile: {profile.id} (role={profile.role})"]
    if profile.description:
        lines.append(f"machine: {profile.description}")
    for component, overlay in sorted(profile.components.items()):
        if isinstance(overlay, dict) and overlay:
            lines.append(f"overrides {component}: {', '.join(sorted(overlay_paths(overlay)))}")
    for problem in fingerprint_problems(profile):
        lines.append(f"WARNING: {problem}")
    return lines


# ---------------------------------------------------------------------------
# Contract v2: match rules and the inference block
# ---------------------------------------------------------------------------

#: The value of ``--profile`` that asks for automatic selection (tools/setup.py, run-all).
AUTO_PROFILE = "auto"
#: The documented fallback (profiles/README.md): chosen when no profile matches. The only
#: profile id code may name.
FALLBACK_PROFILE_ID = "cpu-16gb"
#: A machine reports a little less memory than is installed (kernel, firmware reservations).
MEMORY_SLACK_GB = 2.0
GIB = 1024**3

MATCH_PLATFORMS = ("Linux", "Darwin", "Windows")
MATCH_OS = ("macos", "windows", "linux")
MATCH_ARCH = ("x86_64", "arm64")
MATCH_GPU_VENDORS = ("apple", "amd", "nvidia", "intel", "none")
MATCH_BACKENDS = ("metal", "vulkan", "cuda", "cpu")
MATCH_KEYS = (
    "platform",
    "cpu_contains",
    "os",
    "arch",
    "gpu_vendor",
    "backends",
    "memory_gb",
    "gpu_memory_gb_min",
    "unified_memory",
)
#: GPU vendors a profile can target; any other adapter (software, virtual) counts as none.
GPU_VENDORS = tuple(vendor for vendor in MATCH_GPU_VENDORS if vendor != "none")
INFERENCE_KEYS = ("model", "ctx_size")
#: The runtime block under ``profile:`` that the fusion service reads (#381), and its keys: the
#: fusion settings a profile may set because they follow its hardware (``inference.ctx_size``,
#: ``llama.parallel``).
FUSION_PROFILE_BLOCK = "fusion"
FUSION_KEYS = ("context_budget_tokens", "max_tokens", "max_concurrent_answers")


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _names(value: object) -> list[str]:
    """A match value that may be one name or a list of names, as a list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return []


def validate_match(match: object, origin: str) -> dict[str, Any]:
    """Check a profile's ``match`` block against contract v2; return it as a dict.

    Raises:
        ProfileError: unknown key, wrong type, or a value outside the documented names.
    """
    if match is None:
        return {}
    if not isinstance(match, dict):
        raise ProfileError(f"{origin}: `match:` must be a mapping")
    for key, value in match.items():
        where = f"{origin}: match.{key}"
        if key not in MATCH_KEYS:
            raise ProfileError(f"{origin}: unknown key match.{key}; known: {', '.join(MATCH_KEYS)}")
        if key == "platform":
            if value not in MATCH_PLATFORMS:
                raise ProfileError(f"{where} must be one of {', '.join(MATCH_PLATFORMS)}")
        elif key == "cpu_contains":
            if not isinstance(value, str) or not value.strip():
                raise ProfileError(f"{where} must be a non-empty string")
        elif key in ("os", "arch", "gpu_vendor", "backends"):
            allowed = {
                "os": MATCH_OS,
                "arch": MATCH_ARCH,
                "gpu_vendor": MATCH_GPU_VENDORS,
                "backends": MATCH_BACKENDS,
            }[key]
            names = _names(value)
            if key == "backends" and not isinstance(value, list):
                names = []
            if not names or any(name not in allowed for name in names):
                shape = "a list" if key == "backends" else "a name or a list"
                raise ProfileError(f"{where} must be {shape} of {', '.join(allowed)}")
        elif key == "memory_gb":
            if not isinstance(value, dict) or not value or set(value) - {"min", "max"}:
                raise ProfileError(f"{where} must be a mapping with min and/or max")
            for bound, number in value.items():
                if not _is_number(number) or number < 0:
                    raise ProfileError(f"{where}.{bound} must be a number >= 0")
            if "min" in value and "max" in value and value["min"] > value["max"]:
                raise ProfileError(f"{where}.min is larger than max")
        elif key == "gpu_memory_gb_min":
            if not _is_number(value) or value < 0:
                raise ProfileError(f"{where} must be a number >= 0")
        elif key == "unified_memory" and not isinstance(value, bool):
            raise ProfileError(f"{where} must be true or false")
    return match


def validate_inference(block: object, origin: str) -> None:
    """Check a profile's ``inference`` block: ``model`` (a tools/models.yaml name), ``ctx_size``.

    Raises:
        ProfileError: not a mapping, an unknown key, or a value of the wrong type.
    """
    if block is None:
        return
    if not isinstance(block, dict) or not block:
        raise ProfileError(f"{origin}: `inference:` must be a mapping with model and/or ctx_size")
    for key, value in block.items():
        if key not in INFERENCE_KEYS:
            raise ProfileError(
                f"{origin}: unknown key inference.{key}; known: {', '.join(INFERENCE_KEYS)}"
            )
        if key == "model" and (not isinstance(value, str) or not value.strip()):
            raise ProfileError(f"{origin}: inference.model must be a tools/models.yaml name")
        if key == "ctx_size" and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            raise ProfileError(f"{origin}: inference.ctx_size must be a whole number > 0")


def validate_fusion(block: object, origin: str) -> None:
    """Check a profile's ``fusion`` block: the keys of :data:`FUSION_KEYS`.

    Each is a whole number > 0: the prompt's token budget and the answer's length limit for the
    profile's ``inference.ctx_size``, and how many answers may run at once, which fusion keeps
    within ``llama.parallel`` (1 when unset, #529).

    The fusion service applies the block over the ``fusion`` section of ``polder.yaml``
    (polder_fusion.config), so an unknown key here would be a setting nobody reads.

    Raises:
        ProfileError: not a mapping, an unknown key, or a value of the wrong type.
    """
    if block is None:
        return
    if not isinstance(block, dict) or not block:
        raise ProfileError(f"{origin}: `fusion:` must be a mapping with {', '.join(FUSION_KEYS)}")
    for key, value in block.items():
        if key not in FUSION_KEYS:
            raise ProfileError(
                f"{origin}: unknown key fusion.{key}; known: {', '.join(FUSION_KEYS)}"
            )
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ProfileError(f"{origin}: fusion.{key} must be a whole number > 0")


def load_all_profiles() -> list[Profile]:
    """Every profile in :func:`profiles_dir`, loaded and validated, sorted by id."""
    return [load_profile(profile_id) for profile_id in available_profiles()]


# ---------------------------------------------------------------------------
# Contract v2: hardware facts as the match rules see them
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GpuFacts:
    """One GPU a profile can target (apple, amd, nvidia, intel)."""

    name: str
    vendor: str
    memory_gb: float | None
    unified: bool | None


@dataclass(frozen=True)
class MachineFacts:
    """What the match rules check, derived from a :class:`HardwareReport`."""

    os: str
    arch: str
    platform: str
    cpu_name: str
    memory_gb: float | None
    gpus: tuple[GpuFacts, ...]
    backends: frozenset[str]
    #: True when ``backends`` come from ``llama-server --list-devices``, False when they
    #: were inferred from the GPUs because llama.cpp was not probed (or the probe failed).
    backends_probed: bool


def _gb(value: int | None) -> float | None:
    return None if value is None else value / GIB


def _llama_device_for(gpu: GpuInfo, report: HardwareReport) -> LlamaDevice | None:
    """The llama.cpp device that is ``gpu``: same name, or the only GPU and the only device.

    Names compare as :mod:`polder_sdk.hardware` compares them. The second rule covers Linux,
    where ``/sys/class/drm`` often has no name for an integrated GPU.
    """
    from polder_sdk.hardware import _device_name_key

    if report.llama is None:
        return None
    devices = [device for device in report.llama.devices if device.backend != "cpu"]
    wanted = _device_name_key(gpu.name)
    if wanted:
        for device in devices:
            if _device_name_key(device.name) == wanted:
                return device
    usable = [other for other in report.gpus if other.vendor in GPU_VENDORS]
    if len(usable) == 1 and usable[0] is gpu and len(devices) == 1:
        return devices[0]
    return None


def _gpu_unified(gpu: GpuInfo, report: HardwareReport) -> bool | None:
    """Whether ``gpu`` shares system memory, as :mod:`polder_sdk.hardware` determined it.

    The GPU's own ``unified_memory`` (reported, or inferred by
    :func:`~polder_sdk.hardware.infer_unified_memory`), else that of its llama.cpp device.
    None (unknown) otherwise: a rule on unified memory then does not hold.
    """
    if gpu.unified_memory is not None:
        return gpu.unified_memory
    device = _llama_device_for(gpu, report)
    if device is not None and device.unified_memory is not None:
        return bool(device.unified_memory)
    return None


def _gpu_memory_gb(gpu: GpuInfo, unified: bool | None, report: HardwareReport) -> float | None:
    """Memory the GPU can use: llama.cpp's figure, else dedicated (+ shared when unified)."""
    device = _llama_device_for(gpu, report)
    if device is not None and device.total_bytes:
        return _gb(device.total_bytes)
    if unified and gpu.vendor == "apple":
        return _gb(gpu.shared_memory_bytes or report.memory.visible_bytes)
    if unified:
        total = (gpu.dedicated_memory_bytes or 0) + (gpu.shared_memory_bytes or 0)
        return _gb(total) if total else None
    return _gb(gpu.dedicated_memory_bytes)


def _inferred_backends(os_name: str, gpus: Sequence[GpuFacts]) -> set[str]:
    """What a llama.cpp build could use, from the GPU list alone (llama.cpp not probed)."""
    backends = {"cpu"}
    for gpu in gpus:
        if gpu.vendor == "apple" and os_name == "macos":
            backends.add("metal")
        elif gpu.vendor in ("amd", "nvidia", "intel") and os_name in ("windows", "linux"):
            backends.add("vulkan")
            if gpu.vendor == "nvidia":
                backends.add("cuda")
    return backends


def machine_facts(report: HardwareReport) -> MachineFacts:
    """Reduce a hardware report to the facts the match rules check.

    Unified memory comes from the report, completed by
    :func:`polder_sdk.hardware.infer_unified_memory` on a copy: :func:`detect_hardware` has
    already run it, but a report built elsewhere (an older JSON report, a test) may lack it.
    The rule is applied once, in one place; the caller's report is left unchanged.
    """
    from polder_sdk.hardware import infer_unified_memory

    report = copy.deepcopy(report)
    infer_unified_memory(report)
    gpus: list[GpuFacts] = []
    for gpu in report.gpus:
        if gpu.vendor not in GPU_VENDORS:
            continue  # software, virtual, or unknown adapters: nothing a profile targets
        unified = _gpu_unified(gpu, report)
        device = _llama_device_for(gpu, report)
        name = gpu.name or (device.name if device is not None else "") or f"{gpu.vendor} GPU"
        gpus.append(
            GpuFacts(
                name=name.strip(),
                vendor=gpu.vendor,
                memory_gb=_gpu_memory_gb(gpu, unified, report),
                unified=unified,
            )
        )
    probe = report.llama
    probed = probe is not None and probe.returncode == 0
    if probe is not None and probed:
        backends = {"cpu", *(device.backend for device in probe.devices)}
    else:
        backends = _inferred_backends(report.os, gpus)
    return MachineFacts(
        os=report.os,
        arch=report.arch,
        platform=report.platform,
        cpu_name=report.cpu.name or "",
        memory_gb=_gb(report.memory.visible_bytes),
        gpus=tuple(gpus),
        backends=frozenset(backends),
        backends_probed=probed,
    )


# ---------------------------------------------------------------------------
# Contract v2: evaluating match rules
# ---------------------------------------------------------------------------


def _gpu_fits(gpu: GpuFacts, match: Mapping[str, Any]) -> bool:
    """Whether one GPU meets every GPU rule of ``match`` (vendor, memory, unified)."""
    vendors = set(_names(match.get("gpu_vendor"))) - {"none"}
    if "gpu_vendor" in match and gpu.vendor not in vendors:
        return False
    minimum = match.get("gpu_memory_gb_min")
    if minimum is not None and (gpu.memory_gb is None or gpu.memory_gb + MEMORY_SLACK_GB < minimum):
        return False
    unified = match.get("unified_memory")
    return unified is None or gpu.unified is unified


def _no_gpu_fits(facts: MachineFacts, match: Mapping[str, Any]) -> bool:
    """``gpu_vendor: none`` (alone or in a list) holds for a machine without a usable GPU."""
    return (
        not facts.gpus
        and "none" in _names(match.get("gpu_vendor"))
        and "gpu_memory_gb_min" not in match
        and match.get("unified_memory") is not True
    )


def evaluate_match(match: Mapping[str, Any], facts: MachineFacts) -> tuple[list[str], list[str]]:
    """Check every rule of ``match`` against ``facts``.

    Returns:
        ``(matched, failed)``: rule labels (``os``, ``memory_gb.min``, ...). A profile
        matches when ``failed`` is empty; its specificity is ``len(matched)``. The GPU rules
        (``gpu_vendor``, ``gpu_memory_gb_min``, ``unified_memory``) must hold for one and
        the same GPU; when each holds for a different GPU, ``gpu`` is reported as failed.
    """
    matched: list[str] = []
    failed: list[str] = []

    def check(label: str, ok: bool) -> None:
        (matched if ok else failed).append(label)

    if "platform" in match:
        check("platform", facts.platform == match["platform"])
    if "cpu_contains" in match:
        needle = str(match["cpu_contains"]).casefold()
        check("cpu_contains", bool(facts.cpu_name) and needle in facts.cpu_name.casefold())
    if "os" in match:
        check("os", facts.os in _names(match["os"]))
    if "arch" in match:
        check("arch", facts.arch in _names(match["arch"]))
    if "backends" in match:
        check("backends", set(_names(match["backends"])) <= facts.backends)
    memory = match.get("memory_gb")
    if isinstance(memory, Mapping):
        visible = facts.memory_gb
        if "min" in memory:
            check(
                "memory_gb.min", visible is not None and visible + MEMORY_SLACK_GB >= memory["min"]
            )
        if "max" in memory:
            check("memory_gb.max", visible is not None and visible <= memory["max"])

    gpu_rules = [
        key for key in ("gpu_vendor", "gpu_memory_gb_min", "unified_memory") if key in match
    ]
    for key in gpu_rules:
        single = {key: match[key]}
        check(key, any(_gpu_fits(gpu, single) for gpu in facts.gpus) or _no_gpu_fits(facts, single))
    if len(gpu_rules) > 1 and not set(gpu_rules) & set(failed):
        together = any(_gpu_fits(gpu, match) for gpu in facts.gpus) or _no_gpu_fits(facts, match)
        if not together:
            failed.append("gpu")
    return matched, failed


# ---------------------------------------------------------------------------
# Contract v2: the hardware fingerprint and state.json
# ---------------------------------------------------------------------------

STATE_FILE_NAME = "state.json"
#: Checkout mode (no POLDER_DATA_DIR): next to the gateway database in ``<root>/data``.
CHECKOUT_STATE_DIR = "data"
STATE_KEY = "profile"


def hardware_summary(report: HardwareReport) -> dict[str, Any]:
    """The hardware facts a profile choice depends on, rounded so noise does not count.

    Kept in ``state.json`` next to the fingerprint, so a change can be named ("memory
    96 GB -> 64 GB"). Holds no host name, user name, or serial number.
    """
    visible = report.memory.visible_bytes
    gpus = sorted(
        f"{gpu.vendor}: {(gpu.name or '').strip()}"
        + (f", {round(gpu.dedicated_memory_bytes / GIB)} GB" if gpu.dedicated_memory_bytes else "")
        for gpu in report.gpus
        if gpu.vendor in GPU_VENDORS
    )
    return {
        "os": report.os,
        "arch": report.arch,
        "cpu": (report.cpu.name or "").strip(),
        "memory_gb": round(visible / GIB) if visible else None,
        "gpus": gpus,
    }


def hardware_fingerprint(report: HardwareReport) -> str:
    """A short, stable hash of :func:`hardware_summary` (``sha256:<16 hex>``)."""
    canonical = json.dumps(hardware_summary(report), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ProfileState:
    """The ``profile`` entry of ``state.json``: what was chosen, for which hardware."""

    profile_id: str
    fingerprint: str
    hardware: dict[str, Any] = field(default_factory=dict)
    chosen: str = "explicit"  # auto | explicit
    recorded_at: str = ""


def state_file(env: Mapping[str, str] | None = None, root: Path | None = None) -> Path:
    """``<data>/state.json`` with ``POLDER_DATA_DIR`` set, else ``<root>/data/state.json``.

    Raises:
        paths.DataDirError: ``POLDER_DATA_DIR`` is set to a relative path.
    """
    data = paths.data_dir(env)
    if data is not None:
        return data / STATE_FILE_NAME
    return (root or project_root()) / CHECKOUT_STATE_DIR / STATE_FILE_NAME


def _read_state_document(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProfileError(f"{path} is not readable JSON ({exc}); fix or remove it") from exc
    if not isinstance(document, dict):
        raise ProfileError(f"{path}: the top level must be an object; fix or remove it")
    return document


def read_profile_state(path: Path | None = None) -> ProfileState | None:
    """The recorded profile choice, or None when nothing was recorded yet.

    Raises:
        ProfileError: the file exists but is not valid JSON or has the wrong shape.
    """
    path = path or state_file()
    entry = _read_state_document(path).get(STATE_KEY)
    if entry is None:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
        raise ProfileError(f"{path}: `{STATE_KEY}` must be an object with an `id`")
    hardware = entry.get("hardware")
    return ProfileState(
        profile_id=entry["id"],
        fingerprint=str(entry.get("hardware_fingerprint") or ""),
        hardware=hardware if isinstance(hardware, dict) else {},
        chosen=str(entry.get("chosen") or "explicit"),
        recorded_at=str(entry.get("recorded_at") or ""),
    )


def record_profile_state(
    profile_id: str,
    report: HardwareReport,
    *,
    chosen: str = "explicit",
    path: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Write the chosen profile and this hardware's fingerprint into ``state.json``.

    Other top-level entries of the file (ADR 0007 reserves it for ports and the setup
    phase as well) are kept. The write is atomic: a temporary file, then a rename. The
    folder is created owner-only when it does not exist.

    Raises:
        ProfileError: the existing file is not valid JSON (it is left untouched).
        OSError: the file cannot be written.
    """
    path = path or state_file()
    document = _read_state_document(path)
    document[STATE_KEY] = {
        "id": profile_id,
        "chosen": chosen,
        "recorded_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "hardware_fingerprint": hardware_fingerprint(report),
        "hardware": hardware_summary(report),
    }
    paths.ensure_private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


BENCHMARK_KEY = "benchmark"


def record_benchmark(
    entry: Mapping[str, Any],
    report: HardwareReport,
    *,
    path: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Write the last "Test this computer" result into ``state.json`` under ``benchmark`` (#313).

    ``entry`` holds numbers and profile ids only (``tools/setup_bench.py``), never a prompt.
    The hardware fingerprint tells a later reader whether the result is for this hardware. The
    ``profile`` entry and every other entry are kept: a result never changes the profile. The
    write is atomic, as in :func:`record_profile_state`.

    Raises:
        ProfileError: the existing file is not valid JSON (it is left untouched).
        OSError: the file cannot be written.
    """
    path = path or state_file()
    document = _read_state_document(path)
    document[BENCHMARK_KEY] = {
        **dict(entry),
        "measured_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
        "hardware_fingerprint": hardware_fingerprint(report),
    }
    paths.ensure_private_dir(path.parent)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


#: The fields of :func:`hardware_summary` a change is named for, with their English labels.
_CHANGE_LABELS = {
    "os": "operating system",
    "arch": "architecture",
    "cpu": "processor",
    "memory_gb": "memory",
    "gpus": "graphics",
}


def hardware_change_details(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The differences between two :func:`hardware_summary` results as data, for translation.

    One ``{"field", "before", "after"}`` per changed field, in the order of
    :func:`hardware_changes`: ``field`` is ``os``, ``arch``, ``cpu``, ``memory_gb`` (whole GB)
    or ``gpus`` (a list of names; empty for none).
    """
    details: list[dict[str, Any]] = []
    for key in _CHANGE_LABELS:
        old, new = before.get(key), after.get(key)
        if old == new or key not in before:
            continue
        details.append({"field": key, "before": old, "after": new})
    return details


def hardware_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """Plain-English differences between two :func:`hardware_summary` results."""
    labels = _CHANGE_LABELS
    changes: list[str] = []
    for key, label in labels.items():
        old, new = before.get(key), after.get(key)
        if old == new or key not in before:
            continue
        if key == "memory_gb":
            changes.append(f"{label} {old} GB -> {new} GB")
        elif key == "gpus":
            shown_old = "; ".join(old) if isinstance(old, list) and old else "none"
            shown_new = "; ".join(new) if isinstance(new, list) and new else "none"
            changes.append(f"{label} {shown_old} -> {shown_new}")
        else:
            changes.append(f"{label} {old} -> {new}")
    return changes


# ---------------------------------------------------------------------------
# Contract v2: selection
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    """A profile that can run on this computer, with how specific its match rules are.

    :func:`select_profile` returns candidates whose rules all hold; their ``score`` (the
    number of rules that held) ranks them against each other. :func:`smaller_alternatives`
    returns profiles whose rules all hold except ``memory_gb.max``: ``score`` is then only
    the number of rules that did hold, so it is not comparable with a candidate's score
    and says nothing about preference. Such an alternative is never the recommendation.
    """

    profile_id: str
    score: int
    matched: list[str] = field(default_factory=list)


@dataclass
class Selection:
    """The outcome of :func:`select_profile`.

    ``profile_id`` is the recommendation of the match rules; :attr:`profile_to_use` is what
    automatic selection applies now, which keeps a choice recorded for the same hardware.

    ``hardware_changed`` is True when the hardware differs from the recorded fingerprint.
    When the recommendation is still the recorded profile, that needs no confirmation: the
    change is told in ``notices`` (information for the user, not warnings).
    """

    profile_id: str | None
    reason: str
    candidates: list[Candidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    needs_confirmation: bool = False
    current_profile_id: str | None = None
    fingerprint: str = ""
    hardware_changes: list[str] = field(default_factory=list)
    ties: list[str] = field(default_factory=list)
    fallback: bool = False
    hardware_changed: bool = False
    notices: list[str] = field(default_factory=list)
    #: ``reason`` as a code with its values, so a page can say it in its own language:
    #: ``recommended`` or ``no_match`` (see :func:`reason_params`).
    reason_code: str = ""
    reason_params: dict[str, Any] = field(default_factory=dict)
    #: ``warnings`` as ``{"code", "params", "text"}``, in the same order; ``text`` is the
    #: English warning. The codes are in :data:`SELECTION_WARNING_CODES`.
    warning_details: list[dict[str, Any]] = field(default_factory=list)
    #: ``notices`` as ``{"code", "params", "text"}``, in the same order, like ``warning_details``.
    #: The codes are in :data:`SELECTION_NOTICE_CODES`.
    notice_details: list[dict[str, Any]] = field(default_factory=list)

    def warn(self, code: str, text: str, **params: Any) -> None:
        """Add a warning: its English ``text`` and its ``code`` with the values it names."""
        self.warnings.append(text)
        self.warning_details.append({"code": code, "params": params, "text": text})

    def notify(self, code: str, text: str, **params: Any) -> None:
        """Add a notice: its English ``text`` and its ``code`` with the values it names."""
        self.notices.append(text)
        self.notice_details.append({"code": code, "params": params, "text": text})

    @property
    def profile_to_use(self) -> str | None:
        """The profile to apply without asking, or None when the user must choose."""
        if self.needs_confirmation:
            return None
        return self.current_profile_id or self.profile_id

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "profile_to_use": self.profile_to_use}


#: The codes of :attr:`Selection.warning_details` (the setup wizard translates each one).
SELECTION_WARNING_CODES = (
    "tie",
    "fallback",
    "near_miss",
    "below_floor",
    "backends_inferred",
    "llama_lists_no_gpu",
    "probes_failed",
    "hardware_changed",
    "recorded_unavailable",
    "recorded_differs",
)

#: The codes of :attr:`Selection.notice_details` (the setup wizard translates each one).
SELECTION_NOTICE_CODES = ("hardware_changed_kept", "hardware_changed_fallback_kept")


def reason_params(facts: MachineFacts, profile: Profile | None) -> dict[str, Any]:
    """The values of the recommendation sentence, for a page that says it in its own language.

    ``memory_gb`` is the memory in whole GB (None: not known). ``gpu`` says which GPU phrase
    applies: ``none``, ``unified`` (shares the computer's memory), ``dedicated`` (with its own
    ``gpu_memory_gb``) or ``other``; ``gpu_name`` names it. With a profile: ``profile`` and
    ``because``, the profile's own English ending of the sentence.
    """
    gpu = profile_gpu(facts, profile)
    if gpu is None:
        kind = "none"
    elif gpu.unified:
        kind = "unified"
    elif gpu.memory_gb:
        kind = "dedicated"
    else:
        kind = "other"
    params: dict[str, Any] = {
        "memory_gb": None if facts.memory_gb is None else round(facts.memory_gb),
        "gpu": kind,
        "gpu_name": gpu.name if gpu is not None else None,
        "gpu_memory_gb": round(gpu.memory_gb)
        if kind == "dedicated" and gpu and gpu.memory_gb
        else None,
    }
    if profile is not None:
        params["profile"] = profile.id
        params["because"] = _because(profile)
    return params


def _because(profile: Profile) -> str:
    because = profile.reason or "this profile fits it best."
    return because if because.endswith((".", "!", "?")) else because + "."


def _memory_phrase(facts: MachineFacts) -> str:
    if facts.memory_gb is None:
        return "an unknown amount of memory"
    return f"{round(facts.memory_gb)} GB of memory"


def _gpu_phrase(gpu: GpuFacts | None) -> str:
    if gpu is None:
        return "no graphics processor Polder can use"
    if gpu.unified:
        return f"a graphics processor that shares that memory ({gpu.name})"
    if gpu.memory_gb:
        return f"a graphics processor with {round(gpu.memory_gb)} GB of its own memory ({gpu.name})"
    return f"a graphics processor ({gpu.name})"


def profile_gpu(facts: MachineFacts, profile: Profile | None) -> GpuFacts | None:
    """The GPU the sentence names: the one the profile's GPU rules picked, else the largest."""
    if not facts.gpus:
        return None
    if profile is not None and any(
        key in profile.match for key in ("gpu_vendor", "gpu_memory_gb_min", "unified_memory")
    ):
        for gpu in facts.gpus:
            if _gpu_fits(gpu, profile.match):
                return gpu
    return max(facts.gpus, key=lambda gpu: gpu.memory_gb or 0.0)


def recommendation_sentence(profile: Profile, facts: MachineFacts) -> str:
    """``Recommended: <id>. This computer has N GB of memory and <GPU>, so <reason>``."""
    return (
        f"Recommended: {profile.id}. This computer has {_memory_phrase(facts)} and "
        f"{_gpu_phrase(profile_gpu(facts, profile))}, so {_because(profile)}"
    )


def memory_floor(profile: Profile) -> float | None:
    """The least memory a profile asks for: ``match.memory_gb.min`` or ``expect``."""
    values = (
        (profile.match.get("memory_gb") or {}).get("min"),
        profile.expect.get("unified_memory_gb_min"),
    )
    floors = [float(value) for value in values if isinstance(value, int | float)]
    return max(floors) if floors else None


def _range_text(memory: Mapping[str, Any]) -> str:
    low, high = memory.get("min"), memory.get("max")
    if low is not None and high is not None:
        return f"{low}-{high} GB"
    return f"at least {low} GB" if low is not None else f"at most {high} GB"


def smaller_alternatives(
    report: HardwareReport,
    profiles: Iterable[Profile],
    *,
    role: str | None = "serving",
    exclude: Iterable[str] = (),
) -> list[Candidate]:
    """Profiles of ``role`` that can run here although their ``memory_gb.max`` is below it.

    These are the smaller profiles for the same platform and GPU: every match rule holds
    except the memory maximum, so the profile fits this computer with room to spare but is
    not recommended for it (selection prefers the larger one). A profile that misses any
    other rule, the memory minimum included, cannot run here and is left out, as is every id
    in ``exclude`` (the candidates). The largest come first, then by id.
    """
    facts = machine_facts(report)
    skip = set(exclude)
    found: list[tuple[float, Candidate]] = []
    for profile in profiles:
        if (role is not None and profile.role != role) or profile.id in skip:
            continue
        matched, failed = evaluate_match(profile.match, facts)
        if failed == ["memory_gb.max"]:
            ceiling = float((profile.match.get("memory_gb") or {}).get("max", 0))
            found.append((ceiling, Candidate(profile.id, len(matched), matched)))
    found.sort(key=lambda item: (-item[0], item[1].profile_id))
    return [candidate for _, candidate in found]


def select_profile(
    report: HardwareReport,
    profiles: Iterable[Profile],
    *,
    state: ProfileState | None = None,
    role: str | None = "serving",
) -> Selection:
    """Recommend a profile for ``report``: the most specific one whose rules all hold.

    Rules, in order:

    1. Only profiles with ``role`` are considered (``None``: every role).
    2. A profile matches when every rule in its ``match`` holds; its specificity is the
       number of rules (``memory_gb.min`` and ``.max`` count separately). The highest
       specificity wins. A tie is reported in ``ties`` and a warning, and the first id
       wins; the test suite fails on a tie among the shipped profiles.
    3. When nothing matches, :data:`FALLBACK_PROFILE_ID` is recommended with a warning.
    4. A memory floor (``memory_gb.min``, ``expect.unified_memory_gb_min``) above what the
       machine shows adds a warning. So does a profile that fits except for its memory
       floor, but only the nearest more specific one (the lowest floor among those with more
       rules than the choice; the fallback counts as 0).
    5. With ``state`` (the recorded choice): a different hardware fingerprint sets
       ``hardware_changed``. When the recommendation is the recorded profile it stays, with
       a notice naming the change; any other recommendation sets ``needs_confirmation``.
       The same fingerprint keeps the recorded profile in :attr:`Selection.profile_to_use`,
       with a warning when the recommendation differs.

    Code never checks a profile id here apart from the documented fallback.
    """
    facts = machine_facts(report)
    every = list(profiles)
    pool = [p for p in every if role is None or p.role == role]
    by_id = {p.id: p for p in pool}
    # (code, English text, values) per warning, in order; see Selection.warn.
    warnings: list[tuple[str, str, dict[str, Any]]] = []
    candidates: list[Candidate] = []
    near_misses: list[tuple[Profile, int]] = []
    for profile in pool:
        matched, failed = evaluate_match(profile.match, facts)
        if not failed:
            candidates.append(Candidate(profile.id, len(matched), matched))
        # Only a computer with too little memory is "almost" a fit. One with more memory than
        # the profile's max is not, or every 32 GB Mac would hear that the 16 GB profile fits.
        elif all(label == "memory_gb.min" for label in failed):
            near_misses.append((profile, len(matched) + len(failed)))
    candidates.sort(key=lambda c: (-c.score, c.profile_id))

    chosen: Profile | None = None
    ties: list[str] = []
    fallback = False
    if candidates:
        best = candidates[0].score
        ties = [c.profile_id for c in candidates if c.score == best]
        if len(ties) > 1:
            warnings.append(
                (
                    "tie",
                    f"profiles {', '.join(ties)} match this computer equally well; "
                    f"{ties[0]} is used. Make one of them more specific.",
                    {"profiles": ", ".join(ties), "profile": ties[0]},
                )
            )
        else:
            ties = []
        chosen = by_id[candidates[0].profile_id]
    elif FALLBACK_PROFILE_ID in by_id:
        chosen = by_id[FALLBACK_PROFILE_ID]
        fallback = True
        warnings.append(
            (
                "fallback",
                f"no profile matches this computer; falling back to {chosen.id}.",
                {"profile": chosen.id},
            )
        )

    # Warn only about the nearest step up: of the near misses more specific than the choice
    # (the fallback counts as 0), the one(s) with the lowest memory floor. A 16 GB profile
    # with a 32 GB sibling above it need not hear about every larger profile.
    chosen_score = candidates[0].score if candidates else 0
    upgrades = [
        (profile, float((profile.match.get("memory_gb") or {}).get("min", 0)))
        for profile, rules in near_misses
        if rules > chosen_score
    ]
    if upgrades:
        lowest = min(low for _, low in upgrades)
        for profile, low in upgrades:
            if low == lowest:
                memory = profile.match.get("memory_gb") or {}
                warnings.append(
                    (
                        "near_miss",
                        f"{profile.id} fits this computer except for its memory: it is for "
                        f"{_range_text(memory)} and this computer shows "
                        f"{_memory_phrase(facts).removesuffix(' of memory')}.",
                        {
                            "profile": profile.id,
                            "min_gb": memory.get("min"),
                            "max_gb": memory.get("max"),
                            "memory_gb": _whole_gb(facts),
                        },
                    )
                )

    if chosen is None:
        reason = (
            f"No {role + ' ' if role else ''}profile matches this computer, which has "
            f"{_memory_phrase(facts)} and {_gpu_phrase(profile_gpu(facts, None))}. "
            "Choose one with --profile <id>."
        )
        reason_code = "no_match"
        reasons = {**reason_params(facts, None), "role": role}
    else:
        reason = recommendation_sentence(chosen, facts)
        reason_code = "recommended"
        reasons = reason_params(facts, chosen)
        floor = memory_floor(chosen)
        if floor is not None and (
            facts.memory_gb is None or facts.memory_gb + MEMORY_SLACK_GB < floor
        ):
            warnings.append(
                (
                    "below_floor",
                    f"{chosen.id} is meant for at least {floor:g} GB of memory and this "
                    f"computer shows {_memory_phrase(facts).removesuffix(' of memory')}: "
                    "expect slow answers, and large models may not fit.",
                    {"profile": chosen.id, "floor_gb": floor, "memory_gb": _whole_gb(facts)},
                )
            )
        if "backends" in chosen.match and not facts.backends_probed:
            warnings.append(
                (
                    "backends_inferred",
                    "llama.cpp was not asked which devices it can use, so the graphics "
                    "backends were inferred from the graphics hardware; pass --with-llama "
                    "to check.",
                    {},
                )
            )
    if facts.backends_probed and facts.gpus and facts.backends == {"cpu"}:
        warnings.append(
            (
                "llama_lists_no_gpu",
                "the installed llama.cpp build lists no graphics device although this computer "
                "has one; a build for its graphics backend may be faster.",
                {},
            )
        )

    selection = Selection(
        profile_id=chosen.id if chosen else None,
        reason=reason,
        candidates=candidates,
        fingerprint=hardware_fingerprint(report),
        ties=ties,
        fallback=fallback,
        reason_code=reason_code,
        reason_params=reasons,
    )
    for code, text, params in warnings:
        selection.warn(code, text, **params)
    if state is not None:
        _apply_state(selection, state, report, {p.id for p in every})
    if any(error.startswith(("gpu.", "memory.")) for error in report.errors):
        selection.warn(
            "probes_failed",
            "some hardware probes failed (see `python -m polder_sdk.hardware`); the "
            "recommendation may be off.",
        )
    return selection


def _whole_gb(facts: MachineFacts) -> int | None:
    """The memory the computer shows, in whole GB as the sentences name it; None: not known."""
    return None if facts.memory_gb is None else round(facts.memory_gb)


def _apply_state(
    selection: Selection,
    state: ProfileState,
    report: HardwareReport,
    known: set[str],
) -> None:
    """Fold the recorded choice into ``selection``: keep it, or ask on a hardware change.

    A hardware change asks only when the recommendation differs from the recorded profile;
    when it is the same profile, the change is a notice and the profile stays.
    """
    selection.current_profile_id = state.profile_id
    if state.fingerprint != selection.fingerprint:
        selection.hardware_changed = True
        summary = hardware_summary(report)
        selection.hardware_changes = hardware_changes(state.hardware, summary)
        changed = "; ".join(selection.hardware_changes) or "details differ"
        if selection.profile_id == state.profile_id:
            stays = "is still the fallback" if selection.fallback else "still fits"
            selection.notify(
                "hardware_changed_fallback_kept" if selection.fallback else "hardware_changed_kept",
                f"This computer's hardware changed since {state.profile_id} was chosen "
                f"({changed}); {state.profile_id} {stays} and stays.",
                profile=state.profile_id,
                changes=hardware_change_details(state.hardware, summary),
            )
            return
        selection.needs_confirmation = True
        selection.warn(
            "hardware_changed",
            f"this computer's hardware changed since {state.profile_id} was chosen "
            f"({changed}). Polder keeps {state.profile_id} until you confirm a profile.",
            profile=state.profile_id,
            changes=hardware_change_details(state.hardware, summary),
        )
    elif state.profile_id not in known:
        selection.needs_confirmation = True
        selection.warn(
            "recorded_unavailable",
            f"the recorded profile {state.profile_id} is not available here; choose a profile.",
            profile=state.profile_id,
        )
    elif selection.profile_id and state.profile_id != selection.profile_id:
        selection.warn(
            "recorded_differs",
            f"this computer uses {state.profile_id} (chosen {state.chosen}); the "
            f"recommendation is {selection.profile_id}. Choose it explicitly to switch.",
            profile=state.profile_id,
            recommended=selection.profile_id,
        )


def check_recorded_profile(
    profile_id: str,
    report: HardwareReport,
    state: ProfileState | None,
) -> str | None:
    """A warning when ``profile_id`` was recorded for other hardware, else None.

    For tools that apply the recorded profile (run-all ``--profile auto``): they keep it and
    say so, they never switch.
    """
    if state is None or state.profile_id != profile_id:
        return None
    if state.fingerprint == hardware_fingerprint(report):
        return None
    changes = "; ".join(hardware_changes(state.hardware, hardware_summary(report)))
    return (
        f"this computer's hardware changed since profile {profile_id} was chosen"
        f"{f' ({changes})' if changes else ''}; it stays active. Run "
        f"`{setup_command(AUTO_PROFILE)}` to choose again."
    )


# ---------------------------------------------------------------------------
# CLI: python -m polder_sdk.profile select | record | fit
# ---------------------------------------------------------------------------


def _print_selection(selection: Selection, state_path: Path | None) -> None:
    print(selection.reason)
    if selection.current_profile_id and state_path is not None:
        print(f"Current: {selection.current_profile_id} (recorded in {state_path})")
    if selection.needs_confirmation and selection.profile_id:
        print(f"Not switched. To use the recommendation: {setup_command(selection.profile_id)}")
    for notice in selection.notices:
        print(notice)
    for warning in selection.warnings:
        print(f"WARNING: {warning}")
    if selection.candidates:
        shown = ", ".join(f"{c.profile_id} ({c.score} rules)" for c in selection.candidates)
        print(f"Matching profiles: {shown}")


def _read_saved_report(report_file: Path) -> HardwareReport | None:
    """The report in ``report_file``, or None after printing why it cannot be used."""
    from polder_sdk.hardware import HardwareReportError, read_report

    try:
        return read_report(report_file)
    except OSError as exc:
        print(
            f"error: cannot read the hardware report {report_file}: {exc.strerror or exc}",
            file=sys.stderr,
        )
    except HardwareReportError as exc:
        print(
            f"error: {report_file} is not a hardware report Polder can read: {exc}",
            file=sys.stderr,
        )
    return None


def _select_from_report(report_file: Path, role: str, as_json: bool) -> int:
    """``select --report``: pick a profile for a saved report, touching no state."""
    report = _read_saved_report(report_file)
    if report is None:
        return 1
    try:
        profiles = load_all_profiles()
        if not profiles:
            print(f"no profiles found in {profiles_dir()}", file=sys.stderr)
            return 1
        selection = select_profile(report, profiles, state=None, role=role)
    except (ProfileError, paths.DataDirError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({**selection.to_dict(), "report_file": str(report_file)}))
    else:
        print(f"Report: {report_file}")
        _print_selection(selection, None)
    return 0 if selection.profile_to_use else 2


def _fit_command(
    profile_id: str,
    report_file: Path | None,
    llama_server: Path | None,
    as_json: bool,
    detect: Callable[..., HardwareReport] | None,
) -> int:
    """``fit``: do the models of ``profile_id`` fit in this computer's (or a saved) memory."""
    from polder_sdk.model_fit import check_profile_fit

    try:
        check_profile_id(profile_id)  # before anything is probed or read
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if report_file is not None:
        report = _read_saved_report(report_file)
        if report is None:
            return 1
    else:
        if detect is None:
            from polder_sdk.hardware import detect_hardware

            detect = detect_hardware
        report = detect(llama_server=llama_server)
    try:
        result = check_profile_fit(profile_id, report)
    except (ProfileError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(result.to_dict()))
    else:
        print(result.message)
        if result.advice:
            print(result.advice)
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    detect: Callable[..., HardwareReport] | None = None,
) -> int:
    """``select`` prints the recommendation; ``record`` writes the choice to state.json.

    Exit codes: 0 done; 1 error; 2 (``select``) the user must choose, because the hardware
    changed since the recorded choice and the recommendation differs from it, or no profile
    matches. A hardware change that keeps the recorded profile exits 0 with a notice.
    ``select --report FILE`` compares nothing with state.json, so it exits 2 only when no
    profile matches and there is no fallback.

    ``fit`` exits 0 whenever the check ran, whatever it found (the status is in the output),
    and 1 when it could not run.
    """
    parser = argparse.ArgumentParser(
        prog="python -m polder_sdk.profile",
        description="Recommend a system profile for this computer, or record the chosen one.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("select", help="print the recommended profile")
    source = select.add_mutually_exclusive_group()
    source.add_argument(
        "--with-llama",
        metavar="PATH",
        type=Path,
        help="also ask PATH (llama-server) which devices it can use (--list-devices)",
    )
    source.add_argument(
        "--report",
        metavar="FILE",
        type=Path,
        help="select for the hardware in FILE (JSON from python -m polder_sdk.hardware) "
        "instead of this computer; reads and writes no state",
    )
    select.add_argument("--json", action="store_true", help="print the selection as JSON")
    select.add_argument(
        "--role", choices=VALID_ROLES, default="serving", help="machine role (default: serving)"
    )
    record = commands.add_parser(
        "record", help="record a profile and this computer's hardware fingerprint in state.json"
    )
    record.add_argument("profile_id")
    record.add_argument(
        "--chosen",
        choices=("auto", "explicit"),
        default="explicit",
        help="whether the profile was recommended (auto) or named by the user (explicit)",
    )
    fit = commands.add_parser(
        "fit", help="check that a profile's models fit in this computer's memory"
    )
    fit.add_argument("profile_id")
    fit_source = fit.add_mutually_exclusive_group()
    fit_source.add_argument(
        "--with-llama",
        metavar="PATH",
        type=Path,
        help="also ask PATH (llama-server) how much memory its devices have",
    )
    fit_source.add_argument(
        "--report",
        metavar="FILE",
        type=Path,
        help="check against the hardware in FILE (JSON from python -m polder_sdk.hardware) "
        "instead of this computer; no probe runs",
    )
    fit.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)

    if args.command == "fit":
        return _fit_command(args.profile_id, args.report, args.with_llama, args.json, detect)
    if args.command == "select" and args.report is not None:
        return _select_from_report(args.report, args.role, args.json)
    if detect is None:
        from polder_sdk.hardware import detect_hardware

        detect = detect_hardware
    try:
        path = state_file()
        if args.command == "record":
            load_profile(args.profile_id)
            written = record_profile_state(args.profile_id, detect(), chosen=args.chosen)
            print(f"recorded profile {args.profile_id} for this computer in {written}")
            return 0
        profiles = load_all_profiles()
        if not profiles:
            print(f"no profiles found in {profiles_dir()}", file=sys.stderr)
            return 1
        report = detect(llama_server=args.with_llama)
        selection = select_profile(report, profiles, state=read_profile_state(path), role=args.role)
    except (ProfileError, paths.DataDirError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({**selection.to_dict(), "state_file": str(path)}))
    else:
        _print_selection(selection, path)
    return 0 if selection.profile_to_use else 2


if __name__ == "__main__":
    raise SystemExit(main())
