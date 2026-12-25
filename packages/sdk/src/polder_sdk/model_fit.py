"""Do the models of a profile fit in this computer's memory?

Setup and ``polder doctor`` use this to warn before a profile is applied: llama.cpp
keeps what does not fit in graphics memory on the processor, and an operating system
that runs out of memory moves it to disk. Both make answers slow, and neither says why.

What is counted, and what is not:

* The models are the ``kind: gguf`` entries of ``tools/models.yaml`` that setup
  downloads for the profile (the entry's ``profiles`` list names it, or is empty). Ollama
  models and in-process Hugging Face models are not counted.
* Per model: its file size, the context (KV cache) for the profile's ``inference.ctx_size``
  at ``context_bytes_per_token``, and a fixed allowance per llama-server for compute
  buffers. Everything else Polder runs is one fixed allowance, and so is the operating
  system (``memory_fit`` in ``tools/models.yaml``).
* On the processor also ``cpu_extra_gb`` per model: private memory of llama.cpp's CPU build,
  mostly weights it repacks at load, next to the memory-mapped model file. The system can drop
  the pages of the file and read them again, but not private memory. How much of the file stays
  in use is not known, so both are counted in full: an upper bound.
* A profile whose ``llama.backend`` is not ``cpu`` runs its models in graphics memory: the
  models must fit there. When that memory is the computer's own (unified memory), they
  also count against the computer's memory. Otherwise the computer's memory holds only the
  fixed allowances.

The check is an estimate and says so: a figure that is not known (no hardware report, or
no graphics memory in it) makes the result ``skipped``, never a warning. So does a profile
that downloads no ``kind: gguf`` model (:data:`NO_MODELS_REASON`): nothing it runs was
counted, so the check does not say "fits". The arithmetic is
in :func:`check_fit`, which is pure; :func:`check_profile_fit` loads the pieces.

All figures are in GB of 2^30 bytes, the unit of :data:`polder_sdk.profile.GIB`.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from polder_sdk.profile import (
    ENV_PROFILES_DIR,
    GIB,
    MEMORY_SLACK_GB,
    Profile,
    ProfileError,
    check_profile_id,
    load_profile,
    machine_facts,
    memory_floor,
    profile_gpu,
    project_root,
)

if TYPE_CHECKING:
    from polder_sdk.hardware import HardwareReport

FITS, DOES_NOT_FIT, SKIPPED = "fits", "does_not_fit", "skipped"
POOL_MEMORY, POOL_GPU = "memory", "graphics memory"

INVENTORY_BLOCK = "memory_fit"
INVENTORY_ALLOWANCES = ("default_ctx_size", "server_overhead_gb", "stack_gb", "system_reserve_gb")

# Sane upper bounds for the figures read from tools/models.yaml and profiles: far above any
# real value, so a typo or a hostile file cannot overflow the arithmetic.
MAX_GB = 1e6
MAX_BYTES = 2**48
MAX_CTX_SIZE = 2**24

#: Why the check is skipped for a profile that downloads no ``kind: gguf`` model.
NO_MODELS_REASON = (
    "it uses no llama.cpp models, and Ollama and Hugging Face models are not counted yet"
)

ADVICE_GPU = (
    "llama.cpp keeps what does not fit on the processor, so answers will be slow. "
    "Use a profile with a smaller model, or one meant for this computer."
)
ADVICE_MEMORY = (
    "the computer will move memory to disk, so answers will be slow. "
    "Use a profile with a smaller model, or one meant for this computer."
)


class FitConfigError(ProfileError):
    """``tools/models.yaml`` lacks what the memory check needs, or has an invalid value."""


@dataclass(frozen=True)
class FitAllowances:
    """The fixed figures of ``memory_fit`` in ``tools/models.yaml``."""

    default_ctx_size: int
    server_overhead_gb: float
    stack_gb: float
    system_reserve_gb: float


@dataclass(frozen=True)
class GgufModel:
    """One ``kind: gguf`` entry of ``tools/models.yaml``, as far as the check needs it."""

    name: str
    size_bytes: int
    context_bytes_per_token: int
    profiles: tuple[str, ...]
    #: Private memory of llama.cpp's CPU build on top of the context and the server allowance.
    cpu_extra_gb: float = 0.0

    def wanted_by(self, profile_id: str) -> bool:
        """The rule ``tools/download-models.py`` applies: a tagged entry where listed, else all."""
        return not profile_id or not self.profiles or profile_id in self.profiles


@dataclass(frozen=True)
class ModelInventory:
    """The allowances and the GGUF models of ``tools/models.yaml``."""

    allowances: FitAllowances
    models: tuple[GgufModel, ...]


@dataclass(frozen=True)
class MachineMemory:
    """The memory of a computer, in GB. None: not known."""

    memory_gb: float | None
    gpu_memory_gb: float | None
    #: The graphics memory is the computer's own memory (Apple Silicon, AMD Ryzen AI Max).
    gpu_unified: bool


@dataclass(frozen=True)
class PoolFit:
    """What the models need from one pool of memory, and what the computer has."""

    pool: str
    needed_gb: float
    available_gb: float | None

    @property
    def short(self) -> bool:
        return self.available_gb is not None and self.available_gb < self.needed_gb

    @property
    def detail(self) -> str:
        if self.available_gb is None:
            return f"{self.pool}: {self.needed_gb:.1f} GB needed, not known"
        return f"{self.pool}: {self.needed_gb:.1f} GB needed, {self.available_gb:.1f} GB available"


@dataclass(frozen=True)
class FitResult:
    """The outcome of the memory check, with the words setup and doctor print."""

    profile_id: str
    status: str
    models: tuple[str, ...]
    pools: tuple[PoolFit, ...]
    #: For ``skipped``: what is not known, as it ends the message ("this computer's ... is not
    #: known"). Empty otherwise.
    reason: str = ""

    @property
    def message(self) -> str:
        known = "; ".join(pool.detail for pool in self.pools if pool.available_gb is not None)
        if self.status == FITS:
            return (
                f"the models of profile {self.profile_id} fit in this computer's memory ({known})"
            )
        if self.status == DOES_NOT_FIT:
            short = " and ".join(pool.pool for pool in self.pools if pool.short)
            return (
                f"the models of profile {self.profile_id} do not fit in this computer's "
                f"{short} ({known})"
            )
        return f"the memory check of profile {self.profile_id} was skipped: {self.reason}"

    @property
    def advice(self) -> str:
        """What to do about ``does_not_fit``; empty for any other status."""
        if self.status != DOES_NOT_FIT:
            return ""
        graphics_short = any(pool.short for pool in self.pools if pool.pool == POOL_GPU)
        return ADVICE_GPU if graphics_short else ADVICE_MEMORY

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile_id,
            "status": self.status,
            "message": self.message,
            "advice": self.advice,
            "models": list(self.models),
            "pools": [
                {
                    "pool": pool.pool,
                    "needed_gb": round(pool.needed_gb, 2),
                    "available_gb": None
                    if pool.available_gb is None
                    else round(pool.available_gb, 2),
                }
                for pool in self.pools
            ],
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# The inventory
# ---------------------------------------------------------------------------


def _number(
    value: object,
    where: str,
    *,
    whole: bool = False,
    minimum: float = 0.0,
    maximum: float = MAX_GB,
) -> float:
    """A finite number from ``minimum`` to ``maximum`` (a whole number with ``whole``).

    Never a bool, NaN, or infinity: those compare false against every bound and would make
    the arithmetic (and the verdict) meaningless.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or (whole and not isinstance(value, int))
        or (isinstance(value, float) and not math.isfinite(value))
        or value < minimum
        or value > maximum
    ):
        kind = "a whole number" if whole else "a number"
        raise FitConfigError(f"{where} must be {kind} from {minimum:g} to {maximum:g}")
    return float(value)


def _parse_allowances(raw: object, origin: str) -> FitAllowances:
    if not isinstance(raw, dict):
        raise FitConfigError(
            f"{origin}: `{INVENTORY_BLOCK}:` is missing; it holds {', '.join(INVENTORY_ALLOWANCES)}"
        )
    missing = [key for key in INVENTORY_ALLOWANCES if key not in raw]
    if missing:
        raise FitConfigError(f"{origin}: {INVENTORY_BLOCK}.{missing[0]} is missing")
    where = f"{origin}: {INVENTORY_BLOCK}"
    return FitAllowances(
        default_ctx_size=int(
            _number(
                raw["default_ctx_size"],
                f"{where}.default_ctx_size",
                whole=True,
                minimum=1,
                maximum=MAX_CTX_SIZE,
            )
        ),
        server_overhead_gb=_number(raw["server_overhead_gb"], f"{where}.server_overhead_gb"),
        stack_gb=_number(raw["stack_gb"], f"{where}.stack_gb"),
        system_reserve_gb=_number(raw["system_reserve_gb"], f"{where}.system_reserve_gb"),
    )


def _parse_model(raw: dict[str, Any], origin: str) -> GgufModel:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise FitConfigError(f"{origin}: a gguf entry has no `name`")
    where = f"{origin}: {name}"
    if raw.get("size") is None:
        raise FitConfigError(f"{where}: a gguf entry needs `size` (bytes) for the memory check")
    size = int(_number(raw["size"], f"{where}: size", whole=True, minimum=1, maximum=MAX_BYTES))
    per_token = raw.get("context_bytes_per_token")
    tokens = (
        0
        if per_token is None
        else int(
            _number(per_token, f"{where}: context_bytes_per_token", whole=True, maximum=MAX_BYTES)
        )
    )
    extra = raw.get("cpu_extra_gb")
    profiles = raw.get("profiles") or []
    if not isinstance(profiles, list):
        raise FitConfigError(f"{where}: profiles must be a list")
    return GgufModel(
        name=name,
        size_bytes=size,
        context_bytes_per_token=tokens,
        profiles=tuple(str(profile) for profile in profiles),
        cpu_extra_gb=0.0 if extra is None else _number(extra, f"{where}: cpu_extra_gb"),
    )


def load_inventory(path: Path) -> ModelInventory:
    """The ``memory_fit`` allowances and the ``kind: gguf`` entries of ``tools/models.yaml``.

    A missing ``kind`` means ``gguf``, as in ``tools/download-models.py``.

    Raises:
        FitConfigError: the file cannot be read, has no ``memory_fit`` block or lacks one of
            its keys, a gguf entry has no ``size``, or a value has the wrong type or is negative.
    """
    origin = str(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError, ValueError, RecursionError) as exc:
        # ValueError: not UTF-8, or an integer of more than 4300 digits; RecursionError: nesting.
        raise FitConfigError(f"cannot read {origin}: {exc}") from exc
    if not isinstance(raw, dict):
        raise FitConfigError(f"{origin}: the top level must be a mapping")
    allowances = _parse_allowances(raw.get(INVENTORY_BLOCK), origin)
    entries = raw.get("models")
    if not isinstance(entries, list):
        raise FitConfigError(f"{origin}: expected a top-level `models:` list")
    models = tuple(
        _parse_model(entry, origin)
        for entry in entries
        if isinstance(entry, dict) and str(entry.get("kind", "gguf")).strip() == "gguf"
    )
    return ModelInventory(allowances=allowances, models=models)


# ---------------------------------------------------------------------------
# The machine
# ---------------------------------------------------------------------------


def uses_gpu(profile: Profile) -> bool:
    """Whether the profile's llama-server offloads to a GPU: ``llama.backend`` is not ``cpu``.

    llama-server offloads on its own when a graphics device is present, so ``gpu_layers`` does
    not decide it. A profile without a ``llama`` block runs on the processor.
    """
    llama = profile.runtime.get("llama")
    backend = llama.get("backend") if isinstance(llama, dict) else None
    return isinstance(backend, str) and backend.strip().lower() not in ("", "cpu")


def machine_memory(report: HardwareReport, profile: Profile) -> MachineMemory:
    """The memory of the computer in ``report``, with the GPU the profile's rules pick.

    The graphics figure is llama.cpp's own (``--list-devices``) when the report has it, else
    the report's dedicated memory (plus shared memory when unified), as profile selection
    sees it; with no rule that picks a GPU, the one with the most memory.
    """
    facts = machine_facts(report)
    gpu = profile_gpu(facts, profile)
    return MachineMemory(
        memory_gb=facts.memory_gb,
        gpu_memory_gb=None if gpu is None else gpu.memory_gb,
        gpu_unified=gpu is not None and gpu.unified is True,
    )


def smallest_machine(profile: Profile) -> MachineMemory:
    """The least memory a computer has that the profile's own rules still select.

    Memory is :func:`~polder_sdk.profile.memory_floor` less the slack a machine reports below
    what is installed. Graphics memory is ``match.gpu_memory_gb_min`` less the same slack; a
    profile for unified memory (``match.unified_memory: true``, or an
    ``expect.unified_memory_gb_min``) has the same figure for both; otherwise it is not known.
    """
    floor = memory_floor(profile)
    memory = None if floor is None else max(0.0, floor - MEMORY_SLACK_GB)
    minimum = profile.match.get("gpu_memory_gb_min")
    unified = (
        profile.match.get("unified_memory") is True
        or profile.expect.get("unified_memory_gb_min") is not None
    )
    gpu: float | None
    if isinstance(minimum, int | float) and not isinstance(minimum, bool):
        gpu = max(0.0, float(minimum) - MEMORY_SLACK_GB)
    elif unified:
        gpu = memory
    else:
        gpu = None
    return MachineMemory(memory_gb=memory, gpu_memory_gb=gpu, gpu_unified=unified)


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def _context_size(profile: Profile, allowances: FitAllowances) -> int:
    block = profile.runtime.get("inference")
    size = block.get("ctx_size") if isinstance(block, dict) else None
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        if size > MAX_CTX_SIZE:
            raise FitConfigError(
                f"profile {profile.id}: inference.ctx_size must be at most {MAX_CTX_SIZE}"
            )
        return size
    return allowances.default_ctx_size


def check_fit(profile: Profile, inventory: ModelInventory, machine: MachineMemory) -> FitResult:
    """Compare what the profile's models need with what ``machine`` has. Pure.

    ``llama`` is the sum of the model files, their context at the profile's context size, and
    one server allowance per model. A profile that offloads (:func:`uses_gpu`) and has a model
    needs ``llama`` from graphics memory, and from the computer's memory only the fixed
    allowances (plus ``llama`` when the graphics memory is the computer's own). Any other
    profile needs everything from the computer's memory, and each model's ``cpu_extra_gb`` on
    top. A profile with no counted model is ``skipped`` (:data:`NO_MODELS_REASON`): nothing it
    runs was measured.

    Raises:
        FitConfigError: the profile's ``inference.ctx_size`` is beyond :data:`MAX_CTX_SIZE`.
    """
    allowances = inventory.allowances
    counted = [model for model in inventory.models if model.wanted_by(profile.id)]
    context = _context_size(profile, allowances)
    llama = (
        sum(model.size_bytes for model in counted) / GIB
        + sum(context * model.context_bytes_per_token for model in counted) / GIB
        + len(counted) * allowances.server_overhead_gb
    )
    base = allowances.stack_gb + allowances.system_reserve_gb
    pools: tuple[PoolFit, ...]
    if uses_gpu(profile) and counted:
        pools = (
            PoolFit(POOL_GPU, llama, machine.gpu_memory_gb),
            PoolFit(POOL_MEMORY, base + (llama if machine.gpu_unified else 0.0), machine.memory_gb),
        )
    else:
        extra = sum(model.cpu_extra_gb for model in counted)
        pools = (PoolFit(POOL_MEMORY, base + llama + extra, machine.memory_gb),)

    unknown = [pool.pool for pool in pools if pool.available_gb is None]
    if not counted:
        status, reason = SKIPPED, NO_MODELS_REASON
    elif any(pool.short for pool in pools):
        status, reason = DOES_NOT_FIT, ""
    elif unknown:
        status = SKIPPED
        verb = "is" if len(unknown) == 1 else "are"
        reason = f"this computer's {' and '.join(unknown)} {verb} not known"
    else:
        status, reason = FITS, ""
    return FitResult(
        profile_id=profile.id,
        status=status,
        models=tuple(model.name for model in counted),
        pools=pools,
        reason=reason,
    )


def check_profile_fit(
    profile_id: str, report: HardwareReport, *, root: Path | None = None
) -> FitResult:
    """Load ``profile_id`` and the model inventory, and check them against ``report``.

    The profile comes from ``POLDER_PROFILES_DIR``, else ``<root>/profiles``; the inventory
    from ``<root>/tools/models.yaml``. ``root`` defaults to
    :func:`~polder_sdk.profile.project_root`.

    Raises:
        ProfileError: the id is not a plain name, or the profile is missing or invalid.
        FitConfigError: ``tools/models.yaml`` cannot be used for the check.
    """
    check_profile_id(profile_id)
    base = root if root is not None else project_root()
    override = os.environ.get(ENV_PROFILES_DIR, "").strip()
    directory = Path(override).expanduser() if override else base / "profiles"
    try:
        profile = load_profile(profile_id, directory=directory)
    except (OSError, ValueError, RecursionError) as exc:  # not UTF-8, huge integer, deep nesting
        raise ProfileError(f"cannot read profile {profile_id}: {exc}") from exc
    inventory = load_inventory(base / "tools" / "models.yaml")
    return check_fit(profile, inventory, machine_memory(report, profile))
