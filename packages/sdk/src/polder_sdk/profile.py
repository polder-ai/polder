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

Usage:
    from polder_sdk.profile import apply_overlay
    raw = apply_overlay(raw, "confluence")
"""

from __future__ import annotations

import copy
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

ENV_ROOT = "POLDER_ROOT"
ROOT_FILE_MARKERS = ("polder.yaml", "polder.example.yaml")
ENV_PROFILE = "POLDER_PROFILE"
ENV_PROFILES_DIR = "POLDER_PROFILES_DIR"
ENV_STRICT = "POLDER_PROFILE_STRICT"

VALID_ROLES = ("serving", "ingest")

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


def available_profiles() -> list[str]:
    """Profile ids present on disk, sorted."""
    directory = profiles_dir()
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.yaml"))


def load_profile(profile_id: str) -> Profile:
    """Load and validate ``profiles/<profile_id>.yaml``.

    Raises:
        ProfileError: the file is missing, unparseable, or lacks a valid
            ``profile.id`` / ``profile.role``.
    """
    path = profiles_dir() / f"{profile_id}.yaml"
    if not path.is_file():
        known = ", ".join(available_profiles()) or "(none)"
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

    runtime = {key: value for key, value in raw.items() if key not in ("profile", "components")}
    # The machine-level blocks (llama:, mlx:) are nested under `profile:`
    # in the schema; lift them so tools/ can read profile.runtime["llama"].
    for key, value in header.items():
        if key not in ("id", "role", "description", "match", "expect"):
            runtime[key] = value

    return Profile(
        id=profile_id,
        role=role,
        description=str(header.get("description", "")),
        match=header.get("match") or {},
        expect=header.get("expect") or {},
        components=components,
        runtime=runtime,
        path=path,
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
    """Best-effort CPU model string, without ever blocking.

    Windows exposes it in the environment; ``platform.processor()`` there
    routes through WMI, which hangs indefinitely when Winmgmt is wedged:
    the same hazard ``polder_sdk.device`` documents. Off-Windows we read the
    usual files/sysctl through the stdlib only.
    """
    if sys.platform == "win32":
        return os.environ.get("PROCESSOR_IDENTIFIER", "")
    if sys.platform == "darwin":
        try:
            import subprocess

            out = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return out.stdout.strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            return ""
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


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
