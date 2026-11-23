"""Shared hardware detection for Polder agents and services.

All agents that embed locally (for example with BAAI/bge-m3) share the same
hardware. Centralizing device and batch-size detection here prevents divergence
when new hardware (a new Apple Silicon generation, a new CUDA GPU) needs to be
supported. The macOS environment guards that must run before torch or FAISS load
(``allow_duplicate_openmp``, ``macos_fork_safety``) live here for the same reason.

Import ONLY AFTER the environment variables are set up and BEFORE importing
torch or sentence_transformers.

Usage:
    from polder_sdk.device import detect_device, detect_dtype, safe_batch_size
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # torch is an optional heavy dependency that is not installed in the SDK's
    # type-checking environment; `unused-ignore` keeps this clean once it is.
    import torch  # type: ignore[import-not-found, unused-ignore]

# platform.system()/machine() route through WMI on Windows (Python 3.12+),
# which hangs INDEFINITELY when the Winmgmt service is wedged, a condition
# that recurs on some Windows machines. sys.platform is a compile-time constant
# that never touches WMI; only consult platform.* off-Windows, where the
# values are needed for Apple Silicon detection.
if sys.platform == "win32":
    _SYSTEM = "Windows"
    _MACHINE = os.environ.get("PROCESSOR_ARCHITECTURE", "")
else:
    import platform

    _SYSTEM = platform.system()
    _MACHINE = platform.machine()

IS_MACOS = _SYSTEM == "Darwin"
IS_APPLE_SILICON = IS_MACOS and _MACHINE == "arm64"
IS_WINDOWS = os.name == "nt"


def detect_device(configured: str = "auto", env_var: str = "POLDER_DEVICE") -> str:
    """Resolve 'auto' or 'cpu' to the best available device.

    Priority:
    1. Explicit env var (for example POLDER_DEVICE=mps to force a device)
    2. MPS on Apple Silicon when torch.backends.mps.is_available()
    3. CUDA when torch.cuda.is_available() (Linux/Windows GPU)
    4. Fallback: cpu

    Args:
        configured: Configured device ('auto', 'cpu', 'cuda', 'mps').
                    Explicit values other than 'auto'/'cpu' are respected.
        env_var: Name of the env var for a runtime override (default POLDER_DEVICE).
    """
    if configured not in ("auto", "cpu"):
        return configured

    if override := os.environ.get(env_var):
        return override

    try:
        import torch  # type: ignore[import-not-found, unused-ignore]  # optional dependency

        if IS_APPLE_SILICON and torch.backends.mps.is_available():
            return "mps"
        if not IS_MACOS and torch.cuda.is_available():
            return "cuda"
    except ImportError:
        pass

    return "cpu"


def detect_dtype(device: str) -> torch.dtype:
    """Return the optimal torch dtype for the given device.

    - cuda  → float16 (VRAM-efficient, native FP16 support)
    - mps   → float16 (Apple GPU via Metal)
    - cpu + Apple Silicon → bfloat16 (native NEON support, halves memory)
    - cpu + other → float32 (safest fallback)

    Imports torch lazily so this module stays importable before torch.
    """
    import torch  # type: ignore[import-not-found, unused-ignore]  # optional dependency

    if device == "cuda":
        return torch.float16
    if device == "mps":
        return torch.float16
    if IS_APPLE_SILICON:
        return torch.bfloat16
    return torch.float32


def safe_cpu_threads(configured: int = 0) -> int:
    """Torch/OpenMP thread count for embedding on the CPU.

    - macOS: always 1, for fork safety with Apple Accelerate; this is where
      the single-thread rule comes from.
    - configured > 0: that value.
    - otherwise half the logical cores, at most 8, so serving work on the
      same machine (llama.cpp servers, the agents) keeps CPU to spare.

    Args:
        configured: embeddings.cpu_threads from config.yaml (0 = auto).
    """
    if IS_MACOS:
        return 1
    if configured > 0:
        return configured
    return max(1, min((os.cpu_count() or 2) // 2, 8))


def safe_batch_size(configured_batch_size: int, device: str) -> int:
    """Return a safe batch size based on device and platform.

    Priority:
    1. Env var POLDER_EMBED_BATCH_SIZE (runtime override)
    2. MPS: conservative (unified memory, no separate VRAM)
    3. CUDA / CPU: use configured_batch_size

    Args:
        configured_batch_size: Batch size from config (for example 32 or 64).
        device: Resolved device ('cpu', 'mps', 'cuda').
    """
    if override := os.environ.get("POLDER_EMBED_BATCH_SIZE"):
        return int(override)
    if device == "mps":
        return min(configured_batch_size, 16)
    return configured_batch_size


def allow_duplicate_openmp(platform: str = sys.platform) -> None:
    """Let FAISS and torch share a process on macOS.

    Both wheels ship their own ``libomp``. When the second runtime initializes, LLVM OpenMP aborts
    the process ("OMP: Error #15") unless ``KMP_DUPLICATE_LIB_OK`` is set. This happens whenever
    an agent embeds in-process (torch) next to its FAISS index. The variable must be set before
    torch is imported; an explicit value from the environment is kept.
    """
    if platform == "darwin":
        os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def macos_fork_safety(platform: str = sys.platform) -> None:
    """Keep the Objective-C runtime and the macOS proxy lookup out of a forked child.

    Call it at the start of a command's ``main()``, before any heavy import. Off macOS it does
    nothing.

    - ``OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES``: FAISS, Apple Accelerate, and PyTorch can
      otherwise make the Objective-C runtime abort a child after ``fork()``.
    - ``no_proxy=*``, only when the environment sets no proxy variable. On macOS CPython's
      ``urllib.request.getproxies()`` returns ``getproxies_environment() or
      getproxies_macosx_sysconf()``, and ``proxy_bypass()`` falls back to the System Settings
      lookup (``_scproxy``) only when ``getproxies_environment()`` is empty. That lookup can
      crash after ``fork()``. httpx and requests resolve proxies through these functions, so any
      non-empty ``*_proxy`` variable (``HTTPS_PROXY``, ``NO_PROXY``, either case) already keeps
      ``_scproxy`` out. Only when there is none does ``no_proxy=*`` fill that role. Setting it
      unconditionally would also override a configured ``NO_PROXY`` (lowercase wins) and bypass
      an ``HTTPS_PROXY`` a remote server needs.

    The proxy in the macOS network settings is therefore never used: set ``HTTPS_PROXY`` in the
    environment (or ``.env``) instead, as on Linux and Windows.
    """
    if platform != "darwin":
        return
    os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"

    import urllib.request

    if not urllib.request.getproxies_environment():
        os.environ["no_proxy"] = "*"
