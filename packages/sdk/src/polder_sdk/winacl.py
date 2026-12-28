"""Owner-only admin token files and data folders on Windows, for the API gateway (#453).

The gateway keeps its admin token in a file only the current user may read, in a data folder
only the current user may read. Node.js cannot set a security descriptor when it creates a file,
and no in-box Windows tool but PowerShell prints a file's owner, so the gateway asks the
installation's own Python (``POLDER_PYTHON``, set by ``tools/run-all.py``) instead: one process
per check, and no other program (no ``whoami``, no ``icacls``; antivirus heuristics flag a
gateway that starts several hidden programs). Every command works in-process through the Windows
API (ctypes)::

    python -I -m polder_sdk.winacl read <path>
    python -I -m polder_sdk.winacl write <path>      (the token on stdin)
    python -I -m polder_sdk.winacl replace <path>    (the token on stdin)
    python -I -m polder_sdk.winacl folder <path>
    python -I -m polder_sdk.winacl mkdir <path>
    python -I -m polder_sdk.winacl limit <path>

``<path>`` is absolute with a drive letter (``C:\\…``); ``folder``, ``mkdir`` and ``limit`` also
take a UNC path (``\\\\server\\share\\…``). Never a drive or share root, a device path
(``\\\\?\\…``, ``\\\\.\\…``), a ``..`` segment or a ``:`` after the drive (a stream).

``read`` prints one JSON line about an existing file and exits 0::

    {"owner": "S-1-5-21-...", "dacl": "D:P(A;;FA;;;S-1-5-21-...)", "grants_others": false,
     "sid": "S-1-5-21-...", "admin": false, "volume": "2882400001",
     "file_id": "1125899906842710"}

``owner`` is the file's owner as a SID string (never an SDDL alias; the gateway applies its owner
rule to it), ``dacl`` the access list in SDDL (for messages; it may use aliases such as ``LA``),
``grants_others`` whether an allow entry names anyone but this account, compared by SID through
the Windows API (so the built-in Administrator, which SDDL writes as ``LA``, needs no guessing),
and ``sid`` the account this process runs as (``TokenUser``), which the gateway's own owner rule
uses. ``admin`` says whether that account is a member of the local Administrators group
(``S-1-5-32-544`` among the token's groups, ``TokenGroups``, enabled or deny-only: a gateway that
is not elevated is still a member), for the same rule. ``volume`` and ``file_id`` say which file
all of that was read from: the volume serial number (``dwVolumeSerialNumber``, 32 bits) and the
file index (``nFileIndexHigh << 32 | nFileIndexLow``, 64 bits) of
``GetFileInformationByHandle``, as decimal strings (a JSON number above 2**53 would lose digits
in JavaScript). ``write`` and ``replace`` print the first four keys only; ``mkdir`` and ``limit``
the first four and ``admin``; ``folder`` those five and ``link_owner`` (below).

``folder`` checks an existing data folder: it opens ``<path>`` (``FILE_FLAG_BACKUP_SEMANTICS``,
``READ_CONTROL | FILE_READ_ATTRIBUTES``, every sharing mode), refuses anything but a folder, and
reads owner and access list through that handle. A junction or symbolic link at ``<path>`` is
followed: a data folder the user moved elsewhere on purpose is checked where it really is (as
``icacls <folder> /save`` did before). Whoever owns such a link can point it elsewhere, so
``folder`` first opens ``<path>`` itself (``FILE_FLAG_OPEN_REPARSE_POINT``) and, when that is a
reparse point, prints its owner as ``link_owner`` (a SID; ``null`` when ``<path>`` is no reparse
point). ``grants_others`` there ignores, besides this account,
the accounts that may read every file anyway or only stand for whoever creates a file
(:data:`FOLDER_ALSO_ALLOWED`: SYSTEM, Administrators, CREATOR OWNER), so the default per-user
folder passes. The folder is never changed.

:func:`folder_write_access` is a Python API of its own (``polder doctor`` uses it; there is no
command): it reads the same folder (or a file) the same way and answers who besides this account,
SYSTEM, Administrators and TrustedInstaller may add, change or delete in it
(:data:`FOLDER_WRITE_RIGHTS`, from the access masks and flags of the entries), or for a folder
above an install folder who may rename what is in it (:data:`PARENT_WRITE_RIGHTS`), which
``grants_others`` cannot say, since it counts read-only entries too.

``mkdir`` creates a new data folder private to this account from the moment it exists:
``CreateDirectoryW`` with a security descriptor that makes this account the owner and grants only
it full control, inherited by the files and folders made in it (``O:<sid>D:P(A;OICI;FA;;;<sid>)``).
It fails with exit 3 when ``<path>`` exists (a folder, a file or a link: never changed, never
followed). A missing folder above it is created the same way, one at a time from the top (one that
appears meanwhile is used as it is). It then opens ``<path>`` without following a reparse point,
refuses anything but a plain folder, reads owner and access list back through that handle, and
fails (exit 2) unless the owner is this account and every allow entry names it.

``limit`` makes a folder the gateway has just created private to this account, the way
``icacls <folder> /inheritance:r /remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4 /grant:r
*<sid>:(OI)(CI)F`` did (:func:`polder_sdk.runfile.icacls_owner_only`, which Python's own run file
code still uses): it opens ``<path>`` like ``folder`` but with ``WRITE_DAC`` and
``FILE_FLAG_OPEN_REPARSE_POINT``, refuses a reparse point (a link or junction put there since the
gateway created the folder is never followed, so no other folder is changed), and through that
handle replaces the access list with a protected one (``SetSecurityInfo``): inherited entries go,
allow entries for SYSTEM, Administrators and OWNER RIGHTS go (never the account's own), the
account's own allow entries are replaced by one that grants it full control, inherited by files
and folders (``(A;OICI;FA;;;<sid>)``), and every other entry stays (see :func:`limit_keeps`). It
then reads owner and access list back through the handle and prints them as ``mkdir`` does. The
owner stays whoever it was; the gateway no longer calls ``limit`` (it creates its folders with
``mkdir``). When ``mkdir`` or ``limit`` changed the folder and only the read-back fails, the
diagnosis says so in a note of its own.

``write`` and ``replace`` put the token read from stdin (one line of at least 32 characters of
A-Z a-z 0-9 _ -) into ``<path>`` without a moment in which another account could open it:

1. a temporary file next to ``<path>`` (``.<name>.<random>.tmp``) is created with ``CREATE_NEW``,
   no sharing, and a security descriptor that makes this account its owner and grants only this
   account (``O:<sid>D:P(A;;FA;;;<sid>)``): the file never has any other access list;
2. it is marked for deletion at once, so a crash or a kill before the rename leaves nothing
   (only one in the instant between clearing the mark and the rename can leave the owner-only
   file behind; the gateway removes such leftovers at a later start);
3. its owner and access list are read back through the handle and checked (owner this account,
   no allow entry for anyone else) before the token is written;
4. the token is written and flushed, the deletion mark is cleared, and the file is renamed to
   ``<path>`` (its full path) through the same handle (``SetFileInformationByHandle``):
   ``write`` fails when ``<path>`` exists (exit 3: never overwritten), ``replace`` replaces it
   (exit 4 on ERROR_SHARING_VIOLATION only; ERROR_ACCESS_DENIED, which a target held open by another
   process typically yields too, is exit 2 like any other failure, since it may as well be
   permissions that refuse the rename).

Every step after the create works on the one handle from step 1, so the file that is checked is
the file that is written and renamed, whatever happens to names in the folder meanwhile; and
there is no staging folder that another account could rename away through a handle it opened
earlier. On success ``write``/``replace`` print the JSON line of ``read`` without ``volume`` and
``file_id``, for the file written.

``read`` opens ``<path>`` once (``CreateFileW`` with ``READ_CONTROL | FILE_READ_ATTRIBUTES``,
sharing read, write and delete, ``OPEN_EXISTING`` and ``FILE_FLAG_OPEN_REPARSE_POINT``) and reads
everything through that handle: attributes, volume and file index first, then owner and access
list (``GetSecurityInfo``). The last component of ``<path>`` is never followed: a symbolic link,
junction or any other reparse point there is opened as itself and refused, and so is a folder
(opening one needs ``FILE_FLAG_BACKUP_SEMANTICS``, which is not passed). Folders above it resolve
as usual. The handle reads no content and blocks no other process. The gateway reads the token
only when ``volume`` and ``file_id`` equal what Node.js reports for the path before it asks
(lstat) and for the descriptor it then reads the token from (fstat): libuv fills ``st_dev`` with
the same 32-bit volume serial number and ``st_ino`` with the same file index.

On any error, and on every system but Windows, the command prints a diagnosis to stderr (one line
per step with its win32 error code, and the temporary file's owner and access list as read back)
and exits 2 (3 and 4 as above); the gateway then keeps the token in memory, or warns about the
data folder (a new one it could not create private: it does not open its database there),
and logs the diagnosis. Neither the token nor the file's content is ever printed; nothing is
logged.
"""

from __future__ import annotations

import contextlib
import functools
import json
import re
import secrets
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import BinaryIO, Protocol, TextIO

from polder_sdk import runfile

EXIT_OK = 0
EXIT_ERROR = 2
#: ``write``: the target exists (the gateway reads that file instead).
EXIT_EXISTS = 3
#: ``replace``: the target cannot be replaced because another process holds it open in a way that
#: conflicts (ERROR_SHARING_VIOLATION only; ERROR_ACCESS_DENIED is a plain failure, exit 2).
EXIT_IN_USE = 4
USAGE = (
    "usage: python -I -m polder_sdk.winacl read|write|replace|folder|mkdir|limit <absolute path>"
    " (a drive letter; folder, mkdir and limit also a UNC path; never a drive or share root)"
)
COMMANDS = ("read", "write", "replace", "folder", "mkdir", "limit")
#: The commands that also take a UNC path (``\\server\share\…``).
FOLDER_COMMANDS = ("folder", "mkdir", "limit")
#: A UNC drive as PureWindowsPath reads it: ``\\server\share``, the server not ``?`` or ``.``
#: (device paths) and neither part with a ``:``.
_UNC_DRIVE = re.compile(r"\\\\[^\\:?.][^\\:]*\\[^\\:?*]+")

#: What the gateway accepts as a token (admin-token.ts: ADMIN_TOKEN_MIN_LENGTH, TOKEN_PATTERN).
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,512}")
#: The most stdin is read for a token (a longer input is refused).
_MAX_INPUT = 1024

#: ACE types (winnt.h). The DACL of a token file may hold only these two; any other allow form
#: (object, callback, conditional) fails closed, and other deny forms grant nothing.
ACCESS_ALLOWED_ACE_TYPE = 0
ACCESS_DENIED_ACE_TYPE = 1
_DENY_ACE_TYPES = frozenset({ACCESS_DENIED_ACE_TYPE, 6, 10, 12})

#: File attributes (winnt.h) that ``read`` refuses: a folder, or a reparse point of any kind.
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

#: ACE flag (winnt.h) of an entry inherited from the folder above.
INHERITED_ACE = 0x10
#: ACE flag (winnt.h) of an entry that only passes on to what is made in the folder: it does not
#: apply to the folder itself.
INHERIT_ONLY_ACE = 0x08

#: The local Administrators group.
ADMINISTRATORS_SID = "S-1-5-32-544"
#: Accounts a data folder may grant besides this account (``folder``, ``limit``): SYSTEM and
#: Administrators can read every file anyway, CREATOR OWNER only stands for whoever creates a
#: file. The default per-user folder grants exactly these and the user.
FOLDER_ALSO_ALLOWED = ("S-1-5-18", ADMINISTRATORS_SID, "S-1-3-0")

#: Win32 error codes the write steps map to their own exit codes (ERROR_ACCESS_DENIED: exit 2).
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_FILE_EXISTS = 80
ERROR_ALREADY_EXISTS = 183


class Win32Error(OSError):
    """A failed Win32 call; ``code`` is its error code (GetLastError or the returned value)."""

    def __init__(self, what: str, code: int) -> None:
        super().__init__(f"{what} failed (win32 error {code})")
        self.code = code


@dataclass(frozen=True)
class Security:
    """Owner and DACL of a file, read through a handle (``write`` and ``read``).

    ``aces`` lists ``(ACE type, trustee SID string)`` per entry, the SID ``None`` for an ACE
    type whose trustee is not read (not 0 or 1); ``aces`` is None for a null DACL (everyone).
    ``sddl`` is the descriptor in SDDL, for diagnosis only. ``masks`` holds the access mask of
    each entry in the same order (0 for a type whose mask is not read), ``flags`` the ACE flags
    of each entry's header (``AceFlags``), each None when not read; :func:`folder_writers` needs
    them, the owner-only checks do not.
    """

    owner: str
    aces: tuple[tuple[int, str | None], ...] | None
    sddl: str
    masks: tuple[int, ...] | None = None
    flags: tuple[int, ...] | None = None


@dataclass(frozen=True)
class FileIdentity:
    """What ``GetFileInformationByHandle`` says about an open file.

    ``volume`` is ``dwVolumeSerialNumber``, ``file_id`` is ``nFileIndexHigh << 32 |
    nFileIndexLow``, ``attributes`` is ``dwFileAttributes``.
    """

    volume: int
    file_id: int
    attributes: int


@dataclass(frozen=True)
class Ace:
    """One entry of a DACL as ``limit`` sees it: ``type`` and ``flags`` of its header, and its
    trustee as a SID string for ACCESS_ALLOWED and ACCESS_DENIED entries (None for any other
    type, whose trustee is not read)."""

    type: int
    flags: int
    trustee: str | None


def limit_keeps(ace: Ace, sid: str) -> bool:
    """Whether ``limit`` keeps ``ace`` in the access list it gives a folder for ``sid``.

    The rule of :func:`polder_sdk.runfile.icacls_owner_only` (``icacls /inheritance:r /remove:g
    <MKDIR_TRUSTEES but sid> /grant:r *<sid>:(OI)(CI)F``): an inherited entry goes
    (``/inheritance:r``); an allow entry for one of :data:`polder_sdk.runfile.MKDIR_TRUSTEES`
    other than ``sid`` goes (``/remove:g``; deny entries stay); an allow entry for ``sid`` goes,
    since one that grants full control takes its place (``/grant:r``). Every other entry stays:
    deny entries, allow entries for other accounts, and entries of other types.
    """
    if ace.flags & INHERITED_ACE:
        return False
    if ace.type != ACCESS_ALLOWED_ACE_TYPE or ace.trustee is None:
        return True
    trustee = ace.trustee.upper()
    removed = {other.upper() for other in runfile.MKDIR_TRUSTEES} | {sid.upper()}
    return trustee not in removed


def identity_problem(identity: FileIdentity) -> str:
    """Why the file ``read`` opened is not a plain file, or "" when it is."""
    if identity.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return "a reparse point (a symbolic link, a junction or another kind), not a plain file"
    if identity.attributes & FILE_ATTRIBUTE_DIRECTORY:
        return "a folder, not a file"
    return ""


def dacl_problem(security: Security, sid: str) -> str:
    """Why ``security`` is not owner-only for ``sid``, or "" when it is.

    Owner-only: owned by ``sid``, a DACL (not null) whose allow entries all name ``sid``, and no
    entry of a type other than ACCESS_ALLOWED or a deny type (fail closed on object, callback or
    conditional entries).
    """
    if security.owner.upper() != sid.upper():
        return f"owned by {security.owner}, not by {sid}"
    if security.aces is None:
        return "a null DACL lets everyone in"
    for ace_type, trustee in security.aces:
        if ace_type in _DENY_ACE_TYPES:
            continue
        if ace_type != ACCESS_ALLOWED_ACE_TYPE:
            return f"an entry of type {ace_type} cannot be checked"
        if (trustee or "").upper() != sid.upper():
            return f"an allow entry for {trustee}"
    return ""


def folder_problem(identity: FileIdentity, *, followed: bool) -> str:
    """Why the folder ``folder``, ``mkdir`` or ``limit`` opened is not one, or "" when it is.

    A folder opened without following a reparse point (``followed`` False: ``mkdir`` and
    ``limit``) must not be one either.
    """
    if not identity.attributes & FILE_ATTRIBUTE_DIRECTORY:
        return "a file, not a folder"
    if not followed and identity.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return "a reparse point (a junction, a symbolic link or another kind), not a plain folder"
    return ""


def grants_others(
    aces: tuple[tuple[int, str | None], ...] | None, sid: str, also: Sequence[str] = ()
) -> bool:
    """True when ``aces`` (Security.aces) let in anyone but ``sid`` and ``also``.

    A null DACL lets everyone in; an entry of a type other than ACCESS_ALLOWED or a deny type
    counts as letting someone in (fail closed), as in :func:`dacl_problem`.
    """
    if aces is None:
        return True
    allowed = {sid.upper(), *(other.upper() for other in also)}
    for ace_type, trustee in aces:
        if ace_type in _DENY_ACE_TYPES:
            continue
        if ace_type != ACCESS_ALLOWED_ACE_TYPE or (trustee or "").upper() not in allowed:
            return True
    return False


#: Access rights (winnt.h) that let an account change a folder or what is in it: add a file
#: (FILE_WRITE_DATA) or a subfolder (FILE_APPEND_DATA), delete a child (FILE_DELETE_CHILD), delete
#: or re-protect the folder itself (DELETE, WRITE_DAC, WRITE_OWNER), and the generic write and
#: all-access bits (GENERIC_WRITE, GENERIC_ALL), which an entry may still carry unmapped.
#: FILE_WRITE_ATTRIBUTES is in it too: NTFS lets a handle with that right alone set a reparse
#: point (FSCTL_SET_REPARSE_POINT), which turns an empty folder into a junction that leads
#: elsewhere. Reading, listing, traversing and writing extended attributes are not in it.
FILE_WRITE_DATA = 0x0002
FILE_APPEND_DATA = 0x0004
FILE_DELETE_CHILD = 0x0040
FILE_WRITE_ATTRIBUTES = 0x0100
DELETE_RIGHT = 0x00010000
WRITE_DAC_RIGHT = 0x00040000
WRITE_OWNER_RIGHT = 0x00080000
GENERIC_WRITE_RIGHT = 0x40000000
GENERIC_ALL_RIGHT = 0x10000000
FOLDER_WRITE_RIGHTS = (
    FILE_WRITE_DATA
    | FILE_APPEND_DATA
    | FILE_DELETE_CHILD
    | FILE_WRITE_ATTRIBUTES
    | DELETE_RIGHT
    | WRITE_DAC_RIGHT
    | WRITE_OWNER_RIGHT
    | GENERIC_WRITE_RIGHT
    | GENERIC_ALL_RIGHT
)
#: Access rights on a folder above an install folder that let an account rename or replace the
#: folder below it (FILE_DELETE_CHILD), rename the folder itself (DELETE), or give itself any
#: right (WRITE_DAC, WRITE_OWNER, GENERIC_ALL). Adding a file or a subfolder is not in it: every
#: account may add a folder directly under a drive root, and that changes nothing below.
PARENT_WRITE_RIGHTS = (
    FILE_DELETE_CHILD | DELETE_RIGHT | WRITE_DAC_RIGHT | WRITE_OWNER_RIGHT | GENERIC_ALL_RIGHT
)
#: The TrustedInstaller service (NT SERVICE\TrustedInstaller), which owns Windows' own folders,
#: the system drive's root among them.
TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
#: OWNER RIGHTS: an entry for it stands for whoever owns the object.
OWNER_RIGHTS_SID = "S-1-3-4"
#: Accounts a folder may let write besides this account (:func:`folder_writers`): SYSTEM,
#: Administrators and TrustedInstaller can change every file anyway, CREATOR OWNER only stands
#: for whoever creates a file in it.
WRITERS_ALLOWED = ("S-1-5-18", ADMINISTRATORS_SID, "S-1-3-0", TRUSTED_INSTALLER_SID)
#: The SID a null DACL stands for.
EVERYONE_SID = "S-1-1-0"
#: What a DACL entry that is neither ACCESS_ALLOWED nor a deny type is reported as (fail closed).
UNREADABLE_ENTRY = "(an entry that cannot be read)"
#: Plain names of the accounts an install folder most often grants, for a message.
ACCOUNT_NAMES = {
    EVERYONE_SID: "Everyone",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-32-545": "Users",
    "S-1-5-32-546": "Guests",
    "S-1-5-4": "Interactive",
    "S-1-5-13": "Terminal Server Users",
}


def account_name(sid: str) -> str:
    """``sid`` as the name Windows shows for a well-known group, else the SID string itself."""
    name = ACCOUNT_NAMES.get(sid.upper())
    return f"{name} ({sid})" if name else sid


#: SIDs of app sandboxes (AppContainer), not of accounts: a package (S-1-15-2-...) or a capability
#: (S-1-15-3-...). Windows lets a sandboxed process in only when its user account is granted as
#: well, so such an entry lets in no other account. It does let a sandboxed app of an account that
#: has access write there.
APP_SID_PREFIXES = ("S-1-15-2-", "S-1-15-3-")


def is_app_sid(sid: str) -> bool:
    """Whether ``sid`` names an app sandbox (a package or a capability), not an account."""
    return sid.upper().startswith(APP_SID_PREFIXES)


def folder_writers(
    security: Security,
    sid: str,
    also: Sequence[str] = WRITERS_ALLOWED,
    *,
    rights: int = FOLDER_WRITE_RIGHTS,
    inherit_only: bool = True,
) -> list[str]:
    """The accounts in ``security`` that hold one of ``rights`` on the object, but ``sid`` and
    ``also`` (SID strings, in the order of the access list; each once).

    An allow entry counts when its mask holds one of ``rights`` that no earlier deny entry for
    the same account takes away (the access list is in canonical order: a deny entry only
    matters before the allow entry it limits). A deny entry marked INHERIT_ONLY_ACE takes nothing
    away, since it does not apply to the object itself; without ``flags`` no deny entry counts
    (fail closed). An inherit-only allow entry counts when ``inherit_only`` is True (the default:
    it reaches what is made in the folder), not when it is False (a folder above, where only the
    folder itself matters; without ``flags`` it counts then too). An entry for OWNER RIGHTS
    stands for the owner. A null DACL lets everyone in; an entry of another allow form (object,
    callback, conditional) cannot be read and counts as a writer named
    :data:`UNREADABLE_ENTRY` (fail closed, as :func:`grants_others`); a DACL without masks
    cannot be judged and does the same. The owner may always change the access list: an owner
    who is not ``sid`` or in ``also`` is a writer too.
    """
    ignored = {sid.upper(), *(other.upper() for other in also)}
    writers: list[str] = []

    def add(who: str) -> None:
        if who.upper() not in ignored and who not in writers:
            writers.append(who)

    add(security.owner)
    if security.aces is None:
        add(EVERYONE_SID)
        return writers
    if security.masks is None or len(security.masks) != len(security.aces):
        add(UNREADABLE_ENTRY)
        return writers
    flags = security.flags
    if flags is not None and len(flags) != len(security.aces):
        flags = None
    denied: dict[str, int] = {}
    for index, ((ace_type, trustee), mask) in enumerate(
        zip(security.aces, security.masks, strict=True)
    ):
        if trustee is not None and trustee.upper() == OWNER_RIGHTS_SID:
            trustee = security.owner
        who = (trustee or "").upper()
        # Known to pass on only (None: the flags were not read).
        passes_on = None if flags is None else bool(flags[index] & INHERIT_ONLY_ACE)
        if ace_type in _DENY_ACE_TYPES:
            if ace_type == ACCESS_DENIED_ACE_TYPE and who and passes_on is False:
                denied[who] = denied.get(who, 0) | mask
        elif ace_type != ACCESS_ALLOWED_ACE_TYPE or not who:
            add(UNREADABLE_ENTRY)
        elif passes_on and not inherit_only:
            continue
        elif mask & rights & ~denied.get(who, 0):
            add(trustee or "")
    return writers


class Api(Protocol):
    """The Windows calls ``write``/``replace``/``read`` need; WindowsApi is the real one."""

    def current_sid(self) -> str: ...

    def create_private(self, path: PureWindowsPath, sid: str) -> int: ...

    def set_delete(self, handle: int, delete: bool) -> None: ...

    def security_of_handle(self, handle: int) -> Security: ...

    def write_all(self, handle: int, data: bytes) -> None: ...

    def flush(self, handle: int) -> None: ...

    def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None: ...

    def close(self, handle: int) -> None: ...

    def open_existing(self, path: PureWindowsPath) -> int: ...

    def identity_of_handle(self, handle: int) -> FileIdentity: ...

    def administrators_member(self) -> bool: ...

    def open_folder(
        self, path: PureWindowsPath, *, follow: bool, write_dac: bool = False
    ) -> int: ...

    def create_folder(self, path: PureWindowsPath, sid: str) -> None: ...

    def limit_dacl(self, handle: int, sid: str, keep: Callable[[Ace], bool]) -> None: ...


@dataclass
class Steps:
    """The diagnosis of one command: one line per step, written to stderr on failure."""

    lines: list[str] = field(default_factory=list)

    def run[T](self, name: str, call: Callable[[], T]) -> T:
        """Run ``call`` as step ``name`` and record its outcome (never its value)."""
        try:
            result = call()
        except OSError as exc:
            self.lines.append(f"step {name}: {exc}")
            raise
        self.lines.append(f"step {name}: ok")
        return result

    def note(self, line: str) -> None:
        self.lines.append(line)


class StepFailed(Exception):
    """A write step failed; ``exit_code`` is what the command returns."""

    def __init__(self, exit_code: int) -> None:
        super().__init__(exit_code)
        self.exit_code = exit_code


def _answer(
    security: Security,
    sid: str,
    *,
    admin: bool | None = None,
    identity: FileIdentity | None = None,
    also: Sequence[str] = (),
) -> dict[str, object]:
    dacl_at = security.sddl.find("D:")
    answer: dict[str, object] = {
        "owner": security.owner,
        "dacl": security.sddl[dacl_at:] if dacl_at >= 0 else "",
        "grants_others": grants_others(security.aces, sid, also),
        "sid": sid,
    }
    if admin is not None:
        answer["admin"] = admin
    if identity is not None:
        answer["volume"] = str(identity.volume)
        answer["file_id"] = str(identity.file_id)
    return answer


def _check_form(security: Security) -> None:
    if not security.sddl.startswith("O:") or "D:" not in security.sddl:
        raise OSError("the security descriptor is not in the expected form")


def read(path: PureWindowsPath, api: Api, steps: Steps) -> dict[str, object]:
    """The JSON answer of ``read`` for ``path`` (see the module docstring).

    Everything is read through one handle that does not follow a reparse point at ``path``.

    Raises:
        StepFailed: ``path`` is a reparse point or a folder (exit 2).
        OSError: the file cannot be opened, or its identity, owner or access list cannot be read.
    """
    sid = steps.run("account", api.current_sid)
    admin = steps.run("account groups (Administrators)", api.administrators_member)
    handle = steps.run(
        "open (READ_CONTROL, no reparse point followed)", lambda: api.open_existing(path)
    )
    try:
        identity = steps.run(
            "read attributes, volume and file id", lambda: api.identity_of_handle(handle)
        )
        problem = identity_problem(identity)
        if problem:
            steps.note(f"step check plain file: {problem}; refused")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check plain file: ok")
        security = steps.run("read owner and access list", lambda: api.security_of_handle(handle))
        _check_form(security)
        return _answer(security, sid, admin=admin, identity=identity)
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def private_administrators_file(path: PureWindowsPath, api: Api | None = None) -> bool:
    """True when ``path`` is a private file for this account that Administrators own.

    Windows gives a file an elevated administrator creates to the Administrators group, so this
    is normally a file an earlier elevated run of this account wrote. A later
    run of the same account without elevation is still a member of that group (deny-only), but it
    does not own the file. This is a Python API for :func:`polder_sdk.runfile.read_run_file`,
    not a command. It is the gateway's owner rule for its token file (admin-token.ts), and stricter
    in that a file others can read is refused. All of this must hold, read as ``read`` does
    (through one handle, no reparse point followed):

    - the owner is Administrators, which only an elevated administrator, SYSTEM, or a program
      with the restore privilege can set. Each of them can read or replace this account's own
      files anyway (see "What the Windows owner rule does not cover" in settings.md);
    - this account is a member of Administrators;
    - the access list lets in nobody but this account.

    Anything that cannot be read is False. ``api`` is for tests.
    """
    try:
        answer = read(path, api if api is not None else WindowsApi(), Steps())
    except (OSError, StepFailed):
        return False
    return _private_administrators(answer)


def private_administrators_folder(path: PureWindowsPath, api: Api | None = None) -> bool:
    """True when ``path`` is a private folder for this account that Administrators own.

    The rule of :func:`private_administrators_file`, and its reasons, for a data folder that an
    elevated first start of this account made. This is a Python API for
    :func:`polder_sdk.runfile.folder_access_problems`, not a command. Unlike ``folder`` it does not
    follow a link or junction at ``path`` (it is refused), and an entry for SYSTEM, Administrators
    or CREATOR OWNER counts as letting others in. The folder is never changed.

    Anything that cannot be read is False. ``api`` is for tests.
    """
    calls = api if api is not None else WindowsApi()
    try:
        sid = calls.current_sid()
        admin = calls.administrators_member()
        handle = calls.open_folder(path, follow=False)
        try:
            if folder_problem(calls.identity_of_handle(handle), followed=False):
                return False
            security = calls.security_of_handle(handle)
            _check_form(security)
        finally:
            with contextlib.suppress(OSError):
                calls.close(handle)
    except OSError:
        return False
    return _private_administrators(_answer(security, sid, admin=admin))


def _private_administrators(answer: dict[str, object]) -> bool:
    return (
        answer["owner"] == ADMINISTRATORS_SID
        and answer["admin"] is True
        and answer["grants_others"] is False
    )


def folder(path: PureWindowsPath, api: Api, steps: Steps, *, limit: bool) -> dict[str, object]:
    """The JSON answer of ``folder`` (``limit`` False) or ``limit`` for ``path``.

    Everything is read, and for ``limit`` changed, through one handle; ``folder`` first reads
    whether ``path`` itself is a link or junction, and who owns it, through a handle of its own
    (:func:`_link_owner`). See the module docstring.

    Raises:
        StepFailed: ``path`` is not a folder, or (``limit``) a reparse point (exit 2).
        OSError: the folder cannot be opened, or its access list cannot be read or set.
    """
    sid = steps.run("account", api.current_sid)
    admin = steps.run("account groups (Administrators)", api.administrators_member)
    link_owner = None if limit else _link_owner(path, api, steps)
    opened = (
        "open (READ_CONTROL, WRITE_DAC, no reparse point followed)"
        if limit
        else "open (READ_CONTROL, a link or junction followed)"
    )
    handle = steps.run(opened, lambda: api.open_folder(path, follow=not limit, write_dac=limit))
    try:
        identity = steps.run("read attributes", lambda: api.identity_of_handle(handle))
        problem = folder_problem(identity, followed=not limit)
        if problem:
            steps.note(f"step check folder: {problem}; refused")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check folder: ok")
        if limit:
            steps.run(
                "limit the access list to this account (protected)",
                lambda: api.limit_dacl(handle, sid, lambda ace: limit_keeps(ace, sid)),
            )
        security = _read_back(
            handle, api, steps, changed="the access list was limited" if limit else None
        )
        answer = _answer(security, sid, admin=admin, also=FOLDER_ALSO_ALLOWED)
        if not limit:
            answer["link_owner"] = link_owner
        return answer
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def folder_write_access(
    path: PureWindowsPath,
    api: Api,
    steps: Steps,
    *,
    file: bool = False,
    rights: int = FOLDER_WRITE_RIGHTS,
    inherit_only: bool = True,
) -> dict[str, object]:
    """Who besides this account (and :data:`WRITERS_ALLOWED`) may write in the folder ``path``.

    A Python API for ``polder doctor``, not a command: it opens ``path`` like ``folder`` does (a
    link or junction is followed, the object is never changed), reads owner and access list
    through that handle, and answers ``{"sid": …, "owner": …, "writers": [SID, …]}`` with the
    accounts of :func:`folder_writers` (``rights`` and ``inherit_only`` are passed on: a folder
    above an install folder asks for :data:`PARENT_WRITE_RIGHTS` without inherit-only entries).
    With ``file`` it reads a file instead (an agent manifest) and refuses a folder.

    Raises:
        StepFailed: ``path`` is not a folder (with ``file``: is a folder).
        OSError: the object cannot be opened, or its access list cannot be read.
    """
    sid = steps.run("account", api.current_sid)
    handle = steps.run(
        "open (READ_CONTROL, a link or junction followed)",
        lambda: api.open_folder(path, follow=True),
    )
    try:
        identity = steps.run("read attributes", lambda: api.identity_of_handle(handle))
        if file:
            is_folder = identity.attributes & FILE_ATTRIBUTE_DIRECTORY
            problem = "a folder, not a file" if is_folder else ""
        else:
            problem = folder_problem(identity, followed=True)
        what = "file" if file else "folder"
        if problem:
            steps.note(f"step check {what}: {problem}; refused")
            raise StepFailed(EXIT_ERROR)
        steps.note(f"step check {what}: ok")
        security = _read_back(handle, api, steps, changed=None)
        writers = folder_writers(security, sid, rights=rights, inherit_only=inherit_only)
        return {"sid": sid, "owner": security.owner, "writers": writers}
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def _link_owner(path: PureWindowsPath, api: Api, steps: Steps) -> str | None:
    """The owner (a SID) of ``path`` itself when it is a reparse point, else None.

    Opened without following a reparse point: a junction or symbolic link at the data folder's
    place can be pointed elsewhere by whoever owns it, whatever the folder it leads to says.
    """
    handle = steps.run(
        "open the path itself (READ_CONTROL, no reparse point followed)",
        lambda: api.open_folder(path, follow=False),
    )
    try:
        identity = steps.run(
            "read attributes of the path itself", lambda: api.identity_of_handle(handle)
        )
        if not identity.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
            steps.note("step link or junction: none")
            return None
        security = steps.run("read the owner of the link", lambda: api.security_of_handle(handle))
        _check_form(security)
        return security.owner
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def _read_back(handle: int, api: Api, steps: Steps, *, changed: str | None) -> Security:
    """Owner and access list through ``handle``, in the expected form.

    ``changed`` says what this command already did to the object; when only the read-back then
    fails, the diagnosis says so in a note of its own (the change stays).
    """
    try:
        security = steps.run("read owner and access list", lambda: api.security_of_handle(handle))
        _check_form(security)
    except OSError:
        if changed is not None:
            steps.note(f"note: {changed}; only reading it back failed")
        raise
    return security


def _create_folders(path: PureWindowsPath, sid: str, api: Api, steps: Steps) -> None:
    """Create ``path`` private to ``sid``, and each missing folder above it the same way.

    Raises:
        StepFailed: ``path`` exists (exit 3).
        OSError: a folder cannot be created.
    """
    pending = [path]  # the folder to create last first; a missing parent goes on top
    while pending:
        target = pending[-1]
        leaf = len(pending) == 1
        what = (
            "create the folder private (CreateDirectoryW, never over an existing one)"
            if leaf
            else f"create a missing folder {len(pending) - 1} level(s) up, private"
        )
        try:
            steps.run(what, functools.partial(api.create_folder, target, sid))
        except Win32Error as exc:
            if exc.code in (ERROR_ALREADY_EXISTS, ERROR_FILE_EXISTS):
                if leaf:
                    raise StepFailed(EXIT_EXISTS) from exc
                # A folder above that appeared meanwhile: used as it is.
            elif exc.code == ERROR_PATH_NOT_FOUND and target.parent.name:
                pending.append(target.parent)
                continue
            else:
                raise
        pending.pop()


def mkdir(path: PureWindowsPath, api: Api, steps: Steps) -> dict[str, object]:
    """Create the folder ``path`` private to this account; the JSON answer (module docstring).

    Raises:
        StepFailed: ``path`` exists (exit 3), or the new folder is not a plain folder owned by
            this account that grants only it (exit 2).
        OSError: it cannot be created, opened or read back.
    """
    sid = steps.run("account", api.current_sid)
    admin = steps.run("account groups (Administrators)", api.administrators_member)
    _create_folders(path, sid, api, steps)
    handle = steps.run(
        "open (READ_CONTROL, no reparse point followed)",
        lambda: api.open_folder(path, follow=False),
    )
    try:
        identity = steps.run("read attributes", lambda: api.identity_of_handle(handle))
        problem = folder_problem(identity, followed=False)
        if problem:
            steps.note(f"step check folder: {problem}; refused")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check folder: ok")
        security = _read_back(handle, api, steps, changed="the folder was created private")
        steps.note(f"new folder: {security.sddl}")
        problem = dacl_problem(security, sid)
        if problem:
            steps.note(f"step check private: {problem}")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check private: ok")
        return _answer(security, sid, admin=admin)
    finally:
        with contextlib.suppress(OSError):
            steps.run("close", lambda: api.close(handle))


def write(
    path: PureWindowsPath, token: str, api: Api, steps: Steps, *, replace: bool
) -> dict[str, object]:
    """Write ``token`` to ``path`` owner-only (see the module docstring); the JSON answer.

    Raises:
        StepFailed: a step failed (its diagnosis is in ``steps``); ``exit_code`` says how.
    """
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        sid = steps.run("account", api.current_sid)
        handle = steps.run(
            f"create {temporary.name} owner-only (CREATE_NEW, no sharing)",
            lambda: api.create_private(temporary, sid),
        )
    except OSError as exc:
        raise StepFailed(EXIT_ERROR) from exc
    renamed = False
    try:
        steps.run("mark for deletion", lambda: api.set_delete(handle, True))
        security = steps.run(
            "read back owner and access list", lambda: api.security_of_handle(handle)
        )
        steps.note(f"temporary file: {security.sddl}")
        problem = dacl_problem(security, sid)
        if problem:
            steps.note(f"step check owner-only: {problem}")
            raise StepFailed(EXIT_ERROR)
        steps.note("step check owner-only: ok")
        steps.run("write", lambda: api.write_all(handle, f"{token}\n".encode("ascii")))
        steps.run("flush", lambda: api.flush(handle))
        steps.run("clear the deletion mark", lambda: api.set_delete(handle, False))
        verb = "replace" if replace else "rename to (never over an existing file)"
        try:
            steps.run(f"{verb} {path.name}", lambda: api.rename(handle, path, replace))
        except Win32Error as exc:
            if not replace and exc.code in (ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS):
                raise StepFailed(EXIT_EXISTS) from exc
            # Only a sharing violation says "held open"; ERROR_ACCESS_DENIED may as well be
            # permissions that refuse the rename, so it stays a plain failure (exit 2).
            if replace and exc.code == ERROR_SHARING_VIOLATION:
                raise StepFailed(EXIT_IN_USE) from exc
            raise
        renamed = True
        return _answer(security, sid)
    except OSError as exc:
        raise StepFailed(EXIT_ERROR) from exc
    finally:
        # Not renamed into place: delete it (the mark takes effect when the handle closes).
        _close(handle, api, steps, delete=not renamed)


def _close(handle: int, api: Api, steps: Steps, *, delete: bool) -> None:
    """Close the handle; when ``delete``, mark the file for deletion first (best effort)."""
    if delete:
        with contextlib.suppress(OSError):
            steps.run("mark for deletion (cleanup)", lambda: api.set_delete(handle, True))
    with contextlib.suppress(OSError):
        steps.run("close", lambda: api.close(handle))


def _read_token(stdin: BinaryIO) -> str | None:
    raw = stdin.read(_MAX_INPUT + 1)
    if len(raw) > _MAX_INPUT:
        return None
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    return text if _TOKEN.fullmatch(text) else None


def _absolute(raw: str, *, unc: bool = False) -> PureWindowsPath | None:
    """``raw`` as a path when it is absolute with a drive letter (``C:\\…``), or with ``unc`` a
    UNC path (``\\\\server\\share\\…``, :data:`_UNC_DRIVE`), and names something below the
    drive or share root without a ``..`` segment or a ``:`` (a stream); else None."""
    pure = PureWindowsPath(raw)
    if not raw or not pure.is_absolute():
        return None
    letter = len(pure.drive) == 2 and pure.drive[1] == ":"
    if not letter and not (unc and _UNC_DRIVE.fullmatch(pure.drive)):
        return None
    if ".." in pure.parts or pure.name in ("", ".", ".."):
        return None
    if any(":" in part for part in pure.parts[1:]):
        return None
    return pure


def main(
    argv: Sequence[str] | None = None,
    *,
    windows: bool | None = None,
    api: Api | None = None,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run one command (see the module docstring); returns the exit code.

    ``windows``, ``api``, ``stdin``, ``stdout`` and ``stderr`` replace the platform check, the
    Windows calls and the streams (tests only).
    """
    args = list(sys.argv[1:] if argv is None else argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    command = args[0] if args else ""
    path = _absolute(args[1], unc=command in FOLDER_COMMANDS) if len(args) == 2 else None
    if command not in COMMANDS or path is None:
        print(USAGE, file=err)
        return EXIT_ERROR
    if not (sys.platform == "win32" if windows is None else windows):
        print("winacl: owners and access lists are read on Windows only", file=err)
        return EXIT_ERROR
    calls = api if api is not None else WindowsApi()
    steps = Steps()
    try:
        if command == "read":
            answer = read(path, calls, steps)
        elif command in ("folder", "limit"):
            answer = folder(path, calls, steps, limit=command == "limit")
        elif command == "mkdir":
            answer = mkdir(path, calls, steps)
        else:
            token = _read_token(stdin if stdin is not None else sys.stdin.buffer)
            if token is None:
                print("winacl: stdin holds no valid token", file=err)
                return EXIT_ERROR
            answer = write(path, token, calls, steps, replace=command == "replace")
    except StepFailed as exc:
        _diagnose(command, steps, err)
        return exc.exit_code
    except OSError as exc:
        steps.note(f"error: {exc}")
        _diagnose(command, steps, err)
        return EXIT_ERROR
    print(json.dumps(answer, separators=(",", ":")), file=out)
    return EXIT_OK


def _diagnose(command: str, steps: Steps, err: TextIO) -> None:
    """The steps of a failed command, one line each (SIDs, SDDL and win32 codes; no content)."""
    for line in steps.lines:
        print(f"winacl {command}: {line}", file=err)


# ---------------------------------------------------------------------------
# The Windows calls (ctypes)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _DELETE = 0x00010000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x0080
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read, write and delete
    _CREATE_NEW = 1
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _FILE_RENAME_INFO = 3
    _FILE_DISPOSITION_INFO = 4
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _DACL_SECURITY_INFORMATION = 0x4
    _SDDL_REVISION_1 = 1
    _ACL_SIZE_INFORMATION = 2
    _WRITE_DAC = 0x00040000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    _TOKEN_QUERY = 0x0008
    _TOKEN_GROUPS = 2
    _SE_GROUP_ENABLED = 0x4
    _SE_GROUP_USE_FOR_DENY_ONLY = 0x10
    _ACL_REVISION = 2
    _ACL_HEADER_SIZE = 8  # ACL: revision, padding, size, entry count, padding
    _APPEND_ACE = 0xFFFFFFFF  # AddAce: at the end of the list
    _OBJECT_INHERIT_ACE = 0x1
    _CONTAINER_INHERIT_ACE = 0x2
    _FILE_ALL_ACCESS = 0x001F01FF

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = (
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        )

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = (("DeleteFile", wintypes.BOOLEAN),)

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = (
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        )

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = (
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        )

    class _AceHeader(ctypes.Structure):
        _fields_ = (
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        )

    #: The SID of ACCESS_ALLOWED_ACE and ACCESS_DENIED_ACE follows the header and the mask.
    _ACE_SID_OFFSET = ctypes.sizeof(_AceHeader) + ctypes.sizeof(wintypes.DWORD)

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = (("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD))

    #: TOKEN_GROUPS: a DWORD count, then the SID_AND_ATTRIBUTES array at its own alignment.
    _TOKEN_GROUPS_OFFSET = max(ctypes.sizeof(wintypes.DWORD), ctypes.alignment(_SidAndAttributes))

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.SetFileInformationByHandle.restype = wintypes.BOOL
    _k32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _k32.GetFileInformationByHandle.restype = wintypes.BOOL
    _k32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    _k32.CreateDirectoryW.restype = wintypes.BOOL
    _k32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    _k32.FlushFileBuffers.restype = wintypes.BOOL
    _k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.LocalFree.restype = ctypes.c_void_p
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _adv.GetSecurityInfo.restype = wintypes.DWORD
    _adv.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _adv.GetAclInformation.restype = wintypes.BOOL
    _adv.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _adv.GetAce.restype = wintypes.BOOL
    _adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    _adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _adv.GetLengthSid.restype = wintypes.DWORD
    _adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    _adv.InitializeAcl.restype = wintypes.BOOL
    _adv.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _adv.AddAce.restype = wintypes.BOOL
    _adv.AddAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _adv.AddAccessAllowedAceEx.restype = wintypes.BOOL
    _adv.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _adv.SetSecurityInfo.restype = wintypes.DWORD
    _adv.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _adv.OpenProcessToken.restype = wintypes.BOOL
    _adv.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _adv.GetTokenInformation.restype = wintypes.BOOL
    _adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.GetCurrentProcess.argtypes = []

    def _last_error(what: str) -> Win32Error:
        return Win32Error(what, ctypes.get_last_error())

    def _sid_string(sid: int | None) -> str:
        text = wintypes.LPWSTR()
        if not _adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _last_error("ConvertSidToStringSid")
        try:
            return str(text.value or "")
        finally:
            _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))

    def _security(
        read: Callable[[ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], int], what: str
    ) -> Security:
        """Owner, DACL entries and SDDL from GetSecurityInfo."""
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        code = read(owner, dacl, descriptor)
        if code != 0:
            raise Win32Error(what, code)
        try:
            text = wintypes.LPWSTR()
            if not _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor,
                _SDDL_REVISION_1,
                _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                ctypes.byref(text),
                None,
            ):
                raise _last_error("ConvertSecurityDescriptorToStringSecurityDescriptor")
            try:
                sddl = str(text.value or "")
            finally:
                _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
            aces: tuple[tuple[int, str | None], ...] | None = None
            access: tuple[int, ...] | None = None
            flags: tuple[int, ...] | None = None
            if dacl.value:
                size = _AclSizeInformation()
                if not _adv.GetAclInformation(
                    dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION
                ):
                    raise _last_error("GetAclInformation")
                entries: list[tuple[int, str | None]] = []
                masks: list[int] = []
                ace_flags: list[int] = []
                for index in range(size.AceCount):
                    ace = ctypes.c_void_p()
                    if not _adv.GetAce(dacl, index, ctypes.byref(ace)):
                        raise _last_error("GetAce")
                    header = _AceHeader.from_address(ace.value or 0)
                    trustee: str | None = None
                    if header.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                        trustee = _sid_string((ace.value or 0) + _ACE_SID_OFFSET)
                    entries.append((int(header.AceType), trustee))
                    ace_flags.append(int(header.AceFlags))
                    # ACCESS_ALLOWED_ACE and ACCESS_DENIED_ACE: the mask follows the header.
                    mask = 0
                    if trustee is not None:
                        mask = int(
                            wintypes.DWORD.from_address(
                                (ace.value or 0) + ctypes.sizeof(_AceHeader)
                            ).value
                        )
                    masks.append(mask)
                aces = tuple(entries)
                access = tuple(masks)
                flags = tuple(ace_flags)
            return Security(
                owner=_sid_string(owner.value), aces=aces, sddl=sddl, masks=access, flags=flags
            )
        finally:
            _k32.LocalFree(descriptor)

    class WindowsApi:
        """The real Windows calls behind :class:`Api`."""

        def current_sid(self) -> str:
            return runfile.current_user_sid()

        def create_private(self, path: PureWindowsPath, sid: str) -> int:
            descriptor = ctypes.c_void_p()
            if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"O:{sid}D:P(A;;FA;;;{sid})", _SDDL_REVISION_1, ctypes.byref(descriptor), None
            ):
                raise _last_error("ConvertStringSecurityDescriptorToSecurityDescriptor")
            try:
                attributes = _SecurityAttributes(
                    ctypes.sizeof(_SecurityAttributes), descriptor.value, False
                )
                handle = _k32.CreateFileW(
                    str(path),
                    _GENERIC_WRITE | _DELETE | _READ_CONTROL,
                    0,  # no sharing: nobody else can open it while the handle is open
                    ctypes.byref(attributes),
                    _CREATE_NEW,
                    _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
                    None,
                )
                if handle is None or handle == _INVALID_HANDLE_VALUE:
                    raise _last_error("CreateFileW")
                return int(handle)
            finally:
                _k32.LocalFree(descriptor)

        def set_delete(self, handle: int, delete: bool) -> None:
            info = _FileDispositionInfo(delete)
            if not _k32.SetFileInformationByHandle(
                handle, _FILE_DISPOSITION_INFO, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _last_error("SetFileInformationByHandle(FileDispositionInfo)")

        def security_of_handle(self, handle: int) -> Security:
            def call(owner: ctypes.c_void_p, dacl: ctypes.c_void_p, sd: ctypes.c_void_p) -> int:
                return int(
                    _adv.GetSecurityInfo(
                        handle,
                        _SE_FILE_OBJECT,
                        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
                        ctypes.byref(owner),
                        None,
                        ctypes.byref(dacl),
                        None,
                        ctypes.byref(sd),
                    )
                )

            return _security(call, "GetSecurityInfo")

        def write_all(self, handle: int, data: bytes) -> None:
            written = wintypes.DWORD()
            if not _k32.WriteFile(handle, data, len(data), ctypes.byref(written), None):
                raise _last_error("WriteFile")
            if written.value != len(data):
                raise Win32Error("WriteFile (short write)", 0)

        def flush(self, handle: int) -> None:
            if not _k32.FlushFileBuffers(handle):
                raise _last_error("FlushFileBuffers")

        def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None:
            # The full path (as Rust's std::fs::rename passes it): a bare name could be read
            # relative to the working directory, not to the file's folder.
            name = str(target)
            units = len(name.encode("utf-16-le")) // 2

            class _FileRenameInfo(ctypes.Structure):
                _fields_ = (
                    ("ReplaceIfExists", wintypes.DWORD),  # a BOOLEAN in a DWORD union
                    ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD),
                    ("FileName", ctypes.c_wchar * (units + 1)),
                )

            info = _FileRenameInfo(1 if replace else 0, None, units * 2, name)
            if not _k32.SetFileInformationByHandle(
                handle, _FILE_RENAME_INFO, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _last_error("SetFileInformationByHandle(FileRenameInfo)")

        def close(self, handle: int) -> None:
            if not _k32.CloseHandle(handle):
                raise _last_error("CloseHandle")

        def open_existing(self, path: PureWindowsPath) -> int:
            # READ_CONTROL for the owner and access list, FILE_READ_ATTRIBUTES for the identity:
            # no content, and every sharing mode, so this never blocks the gateway or a writer.
            # FILE_FLAG_OPEN_REPARSE_POINT opens a link or junction itself (read() refuses it);
            # without FILE_FLAG_BACKUP_SEMANTICS a folder does not open at all.
            handle = _k32.CreateFileW(
                str(path),
                _READ_CONTROL | _FILE_READ_ATTRIBUTES,
                _FILE_SHARE_ALL,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle is None or handle == _INVALID_HANDLE_VALUE:
                raise _last_error("CreateFileW")
            return int(handle)

        def identity_of_handle(self, handle: int) -> FileIdentity:
            info = _ByHandleFileInformation()
            if not _k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise _last_error("GetFileInformationByHandle")
            return FileIdentity(
                volume=int(info.dwVolumeSerialNumber),
                file_id=(int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow),
                attributes=int(info.dwFileAttributes),
            )

        def administrators_member(self) -> bool:
            # The token's groups, as whoami /groups lists them: Administrators counts when it is
            # enabled (elevated) or deny-only (the same member without elevation).
            token = wintypes.HANDLE()
            if not _adv.OpenProcessToken(
                _k32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
            ):
                raise _last_error("OpenProcessToken")
            try:
                size = wintypes.DWORD()
                _adv.GetTokenInformation(token, _TOKEN_GROUPS, None, 0, ctypes.byref(size))
                if size.value < _TOKEN_GROUPS_OFFSET:
                    raise _last_error("GetTokenInformation(TokenGroups) size")
                buffer = ctypes.create_string_buffer(size.value)
                if not _adv.GetTokenInformation(
                    token, _TOKEN_GROUPS, buffer, size, ctypes.byref(size)
                ):
                    raise _last_error("GetTokenInformation(TokenGroups)")
                count = int(wintypes.DWORD.from_buffer(buffer).value)
                if _TOKEN_GROUPS_OFFSET + count * ctypes.sizeof(_SidAndAttributes) > len(buffer):
                    raise Win32Error("GetTokenInformation(TokenGroups) count", 0)
                groups = (_SidAndAttributes * count).from_buffer(buffer, _TOKEN_GROUPS_OFFSET)
                member = _SE_GROUP_ENABLED | _SE_GROUP_USE_FOR_DENY_ONLY
                return any(
                    group.Attributes & member and _sid_string(group.Sid) == ADMINISTRATORS_SID
                    for group in groups
                )
            finally:
                _k32.CloseHandle(token)

        def open_folder(
            self, path: PureWindowsPath, *, follow: bool, write_dac: bool = False
        ) -> int:
            # FILE_FLAG_BACKUP_SEMANTICS opens a folder at all (it grants no backup rights to an
            # account without the privilege). Without ``follow`` a reparse point at ``path`` is
            # opened as itself (``limit`` and ``mkdir`` refuse one; ``folder`` reads its owner);
            # with it, the check reads the folder a link or junction leads to. ``write_dac``
            # (``limit``) adds WRITE_DAC.
            access = _READ_CONTROL | _FILE_READ_ATTRIBUTES | (_WRITE_DAC if write_dac else 0)
            flags = _FILE_FLAG_BACKUP_SEMANTICS | (0 if follow else _FILE_FLAG_OPEN_REPARSE_POINT)
            handle = _k32.CreateFileW(
                str(path), access, _FILE_SHARE_ALL, None, _OPEN_EXISTING, flags, None
            )
            if handle is None or handle == _INVALID_HANDLE_VALUE:
                raise _last_error("CreateFileW")
            return int(handle)

        def create_folder(self, path: PureWindowsPath, sid: str) -> None:
            # The descriptor is the folder's from the moment it exists: owner this account, a
            # protected list that grants it alone full control, inherited by what is made in it.
            descriptor = ctypes.c_void_p()
            if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                f"O:{sid}D:P(A;OICI;FA;;;{sid})", _SDDL_REVISION_1, ctypes.byref(descriptor), None
            ):
                raise _last_error("ConvertStringSecurityDescriptorToSecurityDescriptor")
            try:
                attributes = _SecurityAttributes(
                    ctypes.sizeof(_SecurityAttributes), descriptor.value, False
                )
                if not _k32.CreateDirectoryW(str(path), ctypes.byref(attributes)):
                    raise _last_error("CreateDirectoryW")
            finally:
                _k32.LocalFree(descriptor)

        def limit_dacl(self, handle: int, sid: str, keep: Callable[[Ace], bool]) -> None:
            # Read the DACL through the handle, copy the entries ``keep`` keeps, add one that
            # grants ``sid`` full control (inherited by files and folders), and set the result
            # as a protected DACL through the same handle.
            dacl = ctypes.c_void_p()
            descriptor = ctypes.c_void_p()
            code = _adv.GetSecurityInfo(
                handle,
                _SE_FILE_OBJECT,
                _DACL_SECURITY_INFORMATION,
                None,
                None,
                ctypes.byref(dacl),
                None,
                ctypes.byref(descriptor),
            )
            if code != 0:
                raise Win32Error("GetSecurityInfo", code)
            user = ctypes.c_void_p()
            try:
                if not _adv.ConvertStringSidToSidW(sid, ctypes.byref(user)):
                    raise _last_error("ConvertStringSidToSid")
                kept: list[tuple[int, int]] = []  # (address, size) of each entry kept
                revision = _ACL_REVISION
                if dacl.value:
                    # ACL_REVISION_DS (4) when the list holds object entries.
                    revision = max(revision, int(ctypes.c_ubyte.from_address(dacl.value).value))
                    size = _AclSizeInformation()
                    if not _adv.GetAclInformation(
                        dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION
                    ):
                        raise _last_error("GetAclInformation")
                    for index in range(size.AceCount):
                        ace = ctypes.c_void_p()
                        if not _adv.GetAce(dacl, index, ctypes.byref(ace)):
                            raise _last_error("GetAce")
                        address = ace.value or 0
                        header = _AceHeader.from_address(address)
                        trustee: str | None = None
                        if header.AceType in (ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE):
                            trustee = _sid_string(address + _ACE_SID_OFFSET)
                        entry = Ace(int(header.AceType), int(header.AceFlags), trustee)
                        if keep(entry):
                            kept.append((address, int(header.AceSize)))
                own = _ACE_SID_OFFSET + int(_adv.GetLengthSid(user))
                total = _ACL_HEADER_SIZE + sum(length for _address, length in kept) + own
                acl = ctypes.create_string_buffer(total)
                if not _adv.InitializeAcl(ctypes.addressof(acl), total, revision):
                    raise _last_error("InitializeAcl")
                for address, length in kept:
                    if not _adv.AddAce(
                        ctypes.addressof(acl), revision, _APPEND_ACE, address, length
                    ):
                        raise _last_error("AddAce")
                if not _adv.AddAccessAllowedAceEx(
                    ctypes.addressof(acl),
                    revision,
                    _OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE,
                    _FILE_ALL_ACCESS,
                    user,
                ):
                    raise _last_error("AddAccessAllowedAceEx")
                code = _adv.SetSecurityInfo(
                    handle,
                    _SE_FILE_OBJECT,
                    _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                    None,
                    None,
                    ctypes.addressof(acl),
                    None,
                )
                if code != 0:
                    raise Win32Error("SetSecurityInfo", code)
            finally:
                if user.value:
                    _k32.LocalFree(user)
                _k32.LocalFree(descriptor)

else:

    class WindowsApi:
        """Off Windows every call fails; main() refuses before it gets here."""

        def _fail(self) -> OSError:
            return OSError("owners and access lists are read on Windows only")

        def current_sid(self) -> str:
            raise self._fail()

        def create_private(self, path: PureWindowsPath, sid: str) -> int:
            raise self._fail()

        def set_delete(self, handle: int, delete: bool) -> None:
            raise self._fail()

        def security_of_handle(self, handle: int) -> Security:
            raise self._fail()

        def write_all(self, handle: int, data: bytes) -> None:
            raise self._fail()

        def flush(self, handle: int) -> None:
            raise self._fail()

        def rename(self, handle: int, target: PureWindowsPath, replace: bool) -> None:
            raise self._fail()

        def close(self, handle: int) -> None:
            raise self._fail()

        def open_existing(self, path: PureWindowsPath) -> int:
            raise self._fail()

        def identity_of_handle(self, handle: int) -> FileIdentity:
            raise self._fail()

        def administrators_member(self) -> bool:
            raise self._fail()

        def open_folder(
            self, path: PureWindowsPath, *, follow: bool, write_dac: bool = False
        ) -> int:
            raise self._fail()

        def create_folder(self, path: PureWindowsPath, sid: str) -> None:
            raise self._fail()

        def limit_dacl(self, handle: int, sid: str, keep: Callable[[Ace], bool]) -> None:
            raise self._fail()


if __name__ == "__main__":
    raise SystemExit(main())
