"""The API key file of the installed inference tiers (ADR 0026).

The tiers that ``deploy/`` installs as systemd units or scheduled tasks run without run-all, so
their API key has to outlive a run and both sides have to find it. It is one line in one file:

- Linux and macOS: ``/etc/polder/llama-api-key``, owned by root, readable by one group;
- Windows: ``runtime\\llama-api-key`` in the checkout, readable by Administrators, SYSTEM, the
  account of the tasks and the account that runs Polder.

:data:`ENV_KEY_FILE` names another file, for everyone who reads or writes it.
``tools/llama-key.py create`` makes the file, ``tools/llama-key.py run`` starts a llama-server
with its key, run-all takes it as the key of its run, and :mod:`polder_sdk.net` sends it to a
loopback server.

:func:`read_key` refuses a file that more accounts can read than were granted, or that does not
hold exactly one valid key: such a file gives no key. No message quotes the file's content.

Standard library only, plus :mod:`polder_sdk.runfile` (Windows access lists) and
:mod:`polder_sdk.profile` (the checkout).
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath

from polder_sdk import runfile
from polder_sdk.net import valid_llama_key
from polder_sdk.profile import project_root
from polder_sdk.runfile import system_icacls

#: Names another key file (an absolute path); see the module docstring for the default.
ENV_KEY_FILE = "POLDER_LLAMA_API_KEY_FILE"
KEY_FILE_NAME = "llama-api-key"
POSIX_KEY_FILE = PurePosixPath("/etc/polder") / KEY_FILE_NAME
#: One key and a line end; anything much larger is not a key file.
MAX_KEY_FILE_BYTES = 1024
#: Names from :data:`polder_sdk.runfile.ACCOUNT_NAMES` that must not be able to read the key.
OPEN_ACCOUNTS = frozenset(
    {
        "Everyone",
        "Users",
        "Guests",
        "Authenticated Users",
        "INTERACTIVE",
        "NETWORK",
        "ANONYMOUS LOGON",
        "ALL APPLICATION PACKAGES",
    }
)
_ADMINISTRATORS = "S-1-5-32-544"
_SYSTEM = "S-1-5-18"
_SID = re.compile(r"S-1-[0-9-]+")
#: Local account (with and without administrator rights), Domain Users, Domain Guests.
_GROUP_SID = re.compile(r"S-1-5-11[34]|S-1-5-21-[0-9-]+-51[34]")


class KeyFileError(ValueError):
    """The key file exists but is refused, or could not be written. Never quotes its content."""


def key_file(
    env: Mapping[str, str] | None = None,
    root: Path | None = None,
    *,
    windows: bool | None = None,
) -> Path:
    """Where the key of the installed inference tiers is.

    :data:`ENV_KEY_FILE` when set, else the platform's default. ``root`` is the checkout
    (default: :func:`polder_sdk.profile.project_root`); only Windows uses it.

    Raises:
        KeyFileError: the variable holds a relative path.
    """
    override = ((os.environ if env is None else env).get(ENV_KEY_FILE) or "").strip()
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise KeyFileError(f"{ENV_KEY_FILE} must be an absolute path, got {override!r}")
        return path
    if sys.platform == "win32" if windows is None else windows:
        return (root or project_root()) / "runtime" / KEY_FILE_NAME
    return Path(POSIX_KEY_FILE)


def _windows_access_problem(path: Path) -> str:
    """Who can read ``path`` that must not (Windows), or ``""``. Fails closed."""
    try:
        sddl = runfile._dacl_sddl(path)
    except OSError as exc:
        return f"the access list of {path} cannot be read ({exc})"
    names = runfile.sddl_other_trustees(sddl, "", resolve=runfile._resolve_alias)
    if names is None:
        return f"the access list of {path} cannot be understood"
    readers = [name for name in names if name in OPEN_ACCOUNTS]
    return f"{path} is open to {', '.join(readers)}" if readers else ""


def _access_problem(path: Path, info: os.stat_result) -> str:
    if not stat.S_ISREG(info.st_mode):
        return f"{path} is not a regular file"
    if sys.platform == "win32":
        return _windows_access_problem(path)
    if info.st_uid not in (0, os.geteuid()):
        return f"{path} belongs to another account (uid {info.st_uid})"
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o027:
        return f"{path} is open to other accounts (mode {mode:o}; 640 or 600 is needed)"
    return ""


def read_key(path: Path) -> str:
    """The key in ``path``, or ``""`` when there is no such file.

    Raises:
        KeyFileError: the file exists but this account cannot read it, others can read or change
            it, or it does not hold exactly one valid key.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)  # opening a named pipe must not wait for a writer
    try:
        fd = os.open(path, flags)
        try:
            problem = _access_problem(path, os.fstat(fd))
            data = b"" if problem else os.read(fd, MAX_KEY_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return ""
    except OSError as exc:  # also a symbolic link (O_NOFOLLOW)
        reason = exc.strerror or type(exc).__name__
        raise KeyFileError(f"{path} cannot be read by this account ({reason})") from exc
    if problem:
        raise KeyFileError(problem)
    if len(data) > MAX_KEY_FILE_BYTES:
        raise KeyFileError(f"{path} is too large to be a key file")
    # An undecodable byte becomes U+FFFD, which no key may hold.
    key = data.decode("ascii", errors="replace").strip()
    if not valid_llama_key(key):
        raise KeyFileError(f"{path} does not hold exactly one valid key")
    return key


def icacls_readers(path: Path, sids: Iterable[str], *, program: str | None = None) -> list[str]:
    """The ``icacls`` argv that leaves ``path`` to Administrators and SYSTEM (full control) and
    to ``sids`` (read), with no inherited entries.

    Raises:
        KeyFileError: an entry of ``sids`` is not a SID, or stands for one of
            :data:`OPEN_ACCOUNTS`.
    """
    grants = [f"*{_ADMINISTRATORS}:F", f"*{_SYSTEM}:F"]
    for sid in sids:
        if _SID.fullmatch(sid) is None:
            raise KeyFileError(f"{sid!r} is not a SID (S-1-...)")
        name = runfile.ACCOUNT_NAMES.get(sid, "")
        if name in OPEN_ACCOUNTS or _GROUP_SID.fullmatch(sid):
            raise KeyFileError(
                f"{sid} ({name or 'a group'}) stands for too many accounts to read the key"
            )
        if sid not in (_ADMINISTRATORS, _SYSTEM) and f"*{sid}:R" not in grants:
            grants.append(f"*{sid}:R")
    return [program or system_icacls(), str(path), "/inheritance:r", "/grant:r", *grants]


def _restrict(
    fd: int,
    path: Path,
    group: str,
    readers: Iterable[str],
    run: Callable[..., subprocess.CompletedProcess[str]],
    windows: bool,
) -> None:
    """Set who may read the open file ``fd`` at ``path``; raises when that fails."""
    if windows:
        done = run(
            icacls_readers(path, readers),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
        )
        if done.returncode != 0:
            raise KeyFileError(f"icacls could not protect the key file (exit {done.returncode})")
    elif sys.platform != "win32":
        if group:
            import grp

            try:
                gid = grp.getgrnam(group).gr_gid
            except KeyError:
                raise KeyFileError(f"there is no group {group!r} on this computer") from None
            os.fchown(fd, -1, gid)
        os.fchmod(fd, 0o640 if group else 0o600)


def write_key(
    path: Path,
    key: str,
    *,
    group: str = "",
    readers: Iterable[str] = (),
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    windows: bool | None = None,
) -> None:
    """Write ``key`` to ``path`` and set who may read it: ``group`` (POSIX) or the SIDs in
    ``readers`` (Windows).

    Atomic: a file that is already there stays as it is until the new one is complete. The new
    file is made in a folder only this account can open and gets its permissions before the
    first byte of the key, so no other account can open it in between.

    Raises:
        KeyFileError: the key is not valid, or the file could not be written or protected.
    """
    if not valid_llama_key(key):
        raise KeyFileError("not a valid key")
    on_windows = sys.platform == "win32" if windows is None else windows
    try:
        if not path.parent.is_dir():
            path.parent.mkdir(parents=True)
            if not on_windows:
                path.parent.chmod(0o755)  # whatever the umask: the readers must get to the file
        with tempfile.TemporaryDirectory(
            prefix=f".{path.name}.", dir=path.parent, ignore_cleanup_errors=True
        ) as private:
            temporary = Path(private) / path.name
            with temporary.open("xb") as out:
                _restrict(out.fileno(), temporary, group, readers, run, on_windows)
                out.write(f"{key}\n".encode("ascii"))
            os.replace(temporary, path)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise KeyFileError(f"{path} could not be written ({reason})") from exc
