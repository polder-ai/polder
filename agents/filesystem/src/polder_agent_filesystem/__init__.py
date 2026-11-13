"""Polder agent that indexes file shares for retrieval.

Windows WMI guard: on Python 3.12+ ``platform.system()``, ``machine()``, and ``uname()`` are
answered through WMI, which hangs indefinitely when the Winmgmt service is wedged (see the
deferred ``import ollama`` in ``classifier/ollama_backend.py`` for the same issue). Every import
of this package passes through this module, so pre-seeding ``platform``'s uname cache from
WMI-free sources here makes any later ``platform.*()`` call, ours or a third-party library's
(the FAISS loader, the Ollama client), return instantly from the cache.
"""

import sys

# FAISS and torch each bring an OpenMP runtime; on macOS the second one would abort the
# process. Set the opt-out before anything imports torch.
from polder_sdk.device import allow_duplicate_openmp

allow_duplicate_openmp()

if sys.platform == "win32":
    import os
    import platform

    # _uname_cache is a private CPython attribute that typeshed does not declare.
    if platform._uname_cache is None:  # type: ignore[attr-defined]
        _win = sys.getwindowsversion()
        platform._uname_cache = platform.uname_result(  # type: ignore[attr-defined]
            system="Windows",
            node=os.environ.get("COMPUTERNAME", ""),
            release=str(_win.major),
            version=f"{_win.major}.{_win.minor}.{_win.build}",
            machine=os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64"),
        )
