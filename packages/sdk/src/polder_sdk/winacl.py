"""Owner and access list of one file, for the API gateway on Windows (#453).

The gateway checks an existing admin token file before it trusts it: the owner must be the
current user (or, for an elevated administrator, the token's default owner) and the access list
must let in nobody else. No in-box Windows tool but PowerShell prints a file's owner, so the
gateway asks the installation's own Python instead (``POLDER_PYTHON``, set by
``tools/run-all.py``), which reads both in-process with ctypes through :mod:`polder_sdk.runfile`::

    python -I -m polder_sdk.winacl <path>

On success it prints one JSON line and exits 0::

    {"owned_by_you": true, "dacl": "D:P(A;;FA;;;S-1-5-21-...)", "sid": "S-1-5-21-..."}

``owned_by_you`` follows :func:`polder_sdk.runfile.owned_by_you`, ``dacl`` is the access list in
SDDL (:func:`polder_sdk.runfile.dacl_sddl`; it may use aliases such as ``SY`` or ``BA``), and
``sid`` is the SID of the account this process runs as, so the gateway can check that it is its
own. On any error, and on every system but Windows, it prints a short message to stderr and exits
2; the gateway then treats the file as one it cannot check.

Symbolic links: both reads go through ``GetNamedSecurityInfoW`` with the path, which, like the
.NET ``FileSecurity(path, ...)`` read the gateway used before, reports the security of the file a
symbolic link points to, not of the link. The gateway refuses a token file that is a link before
it gets here (lstat), and reads the token only from the file it checked (same volume and file
id), so a link swapped in afterwards is not used.

Nothing here writes, and neither the path nor the access list is logged.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path

from polder_sdk import runfile

EXIT_ERROR = 2
USAGE = "usage: python -I -m polder_sdk.winacl <path>"


def read_acl(path: Path) -> dict[str, object]:
    """``owned_by_you``, ``dacl`` and ``sid`` of ``path`` (see the module docstring).

    Raises:
        OSError: not on Windows, or the owner, access list or account cannot be read.
    """
    owned = runfile.owned_by_you(path)
    dacl = runfile.dacl_sddl(path)
    if not dacl.startswith("D:"):
        raise OSError("the access list is not in the expected form")
    return {"owned_by_you": bool(owned), "dacl": dacl, "sid": runfile.current_user_sid()}


def main(argv: Sequence[str] | None = None, *, windows: bool | None = None) -> int:
    """Print the JSON line for the one path in ``argv``; 0 on success, 2 otherwise.

    ``windows`` overrides the platform check (tests only).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0]:
        print(USAGE, file=sys.stderr)
        return EXIT_ERROR
    if not (sys.platform == "win32" if windows is None else windows):
        print("winacl: owners and access lists are read on Windows only", file=sys.stderr)
        return EXIT_ERROR
    try:
        result = read_acl(Path(args[0]))
    except OSError as exc:
        # The message names the failing step and a win32 error code, never the path.
        print(f"winacl: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
