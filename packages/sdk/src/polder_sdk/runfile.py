"""The supervisor's run file: how a client finds a running Polder supervisor (ADR 0015).

When ``tools/run-all.py`` opens its control channel, it writes ``run.json`` next to
``state.json``: ``<data>/run.json`` with ``POLDER_DATA_DIR`` set, else ``<checkout>/data/run.json``.
The file names the supervisor's process id, the loopback port of the control channel, the
random token every request must carry, and the API key of the run's local llama-servers
(``llama_api_key``, see :mod:`polder_sdk.net`), so only the current user may read it: mode 0600
on POSIX, and on Windows a protected access list that grants only the current user (set with
``icacls``, which also removes the SYSTEM, Administrators, and OWNER RIGHTS entries Python's
``os.mkdir`` adds). :func:`folder_access_problems` reads a folder's access list back and names
anyone else it lets in. The supervisor removes it when it exits. A file whose supervisor no
longer runs is *stale*: :func:`supervisor_reachable` tells the two apart, and a client removes a
stale file before it starts a new supervisor.

A run file is trusted only when it is a regular file owned by the current user that nobody else
can read or change (POSIX), or whose owner is the current user (Windows). On Windows a file of
the Administrators group is trusted too, when the user is a member and the access list lets in
nobody else: normally an elevated run of the same user wrote it
(:func:`polder_sdk.winacl.private_administrators_file`). :func:`folder_access_problems` accepts a
data folder of that group on the same conditions. Any other run file is refused as *unsafe*
(:class:`RunFileUnsafe`) and never removed automatically: someone may have planted it. Its
``gateway_url`` must be an http(s) address on loopback with a port and no path.

``launch_id`` is the random id ``polder start`` passed to the run-all it started
(``--launch-id``): the launcher knows its supervisor by that id, not by the pid, because on
Windows the process it starts (the virtual environment's ``python.exe``) runs run-all as a child
with a pid of its own. Optional fields such as this one are added without a version bump: a
reader ignores keys it does not know and gives a missing one its default.

``session`` and ``groups`` (ADR 0016) are what :mod:`polder_sdk.leftovers` needs to stop the
services of a supervisor that was killed: ``session`` is true when run-all leads a session of its
own (POSIX, started by ``polder start``), and ``groups`` names the process group of each running
service, in inventory order. Both are empty on Windows and in a console run. A reader drops any
entry it cannot trust (see :func:`run_groups`). ``boot`` names this start of the computer (and,
on Linux, the pid namespace) that the pids belong to (:func:`polder_sdk.leftovers.boot_id`):
after a restart, or read from another system, the pids mean other processes.

Standard library only (plus :mod:`polder_sdk.paths` and :mod:`polder_sdk.profile` for the
location): the supervisor and the ``polder`` command both read and write it through here.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from polder_sdk import paths
from polder_sdk.net import valid_llama_key
from polder_sdk.profile import state_file

RUN_FILE_NAME = "run.json"
RUN_FILE_VERSION = 1
#: ``Authorization: Bearer <token>`` on every control-channel request.
AUTH_SCHEME = "Bearer"
PRIVATE_FILE_MODE = 0o600
#: A run file is a few hundred bytes; anything much larger is not one.
MAX_RUN_FILE_BYTES = 64 * 1024
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
#: The client's challenge and the supervisor's answer: proof that the listener knows the token,
#: asked for before the token is ever sent (a program squatting on a stale port does not).
NONCE_HEADER = "X-Polder-Nonce"
PROOF_HEADER = "X-Polder-Proof"
#: At most this many service groups; a run file that lists more is not trusted with any.
MAX_RUN_GROUPS = 64
#: The longest service name a group may carry.
MAX_GROUP_NAME = 64
#: Process group ids above 1 (never init's) and within a C ``pid_t``.
_PGID_LIMIT = 2**31
#: ``<system>:<id>``: ``linux:<boot_id>:<pid namespace inode>`` or ``darwin:<boot session uuid>``.
_BOOT = re.compile(r"[a-z]{1,16}:[A-Za-z0-9][A-Za-z0-9:-]{0,110}")


def valid_boot(value: str) -> bool:
    """A boot identifier in the one format :func:`polder_sdk.leftovers.boot_id` writes."""
    return _BOOT.fullmatch(value) is not None


def channel_proof(token: str, nonce: str) -> str:
    """HMAC-SHA256 of the client's nonce under the run's token, as hex."""
    return hmac.new(token.encode("utf-8"), f"polder-control:{nonce}".encode(), "sha256").hexdigest()


def valid_key(key: str) -> bool:
    """A llama-server key in the one format :func:`polder_sdk.net.valid_llama_key` accepts."""
    return valid_llama_key(key)


def valid_nonce(nonce: str) -> bool:
    """A nonce is 32 to 128 hex digits."""
    return 32 <= len(nonce) <= 128 and all(c in "0123456789abcdef" for c in nonce)


class RunFileError(ValueError):
    """``run.json`` exists but cannot be used (not JSON, wrong shape, unknown version)."""


class RunFileUnsafe(RunFileError):
    """``run.json`` is not one this user wrote: wrong owner, readable by others, not a regular
    file, or an address off loopback. It is refused and left in place for the user to inspect."""


def loopback_url(url: str) -> str:
    """``url`` in canonical form when it is ``http(s)://<loopback>:<port>/``; else ``""``.

    Only these addresses are ever opened in a browser or used as a prefix: a run file could
    otherwise make the launcher open any URL or file.
    """
    if not url or not url.isprintable() or any(c.isspace() for c in url):
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or port is None:
        return ""
    if parts.username or parts.password or parts.query or parts.fragment:
        return ""
    if parts.path not in ("", "/") or parts.hostname not in LOOPBACK_HOSTS:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}:{port}/"


@dataclass(frozen=True)
class RunGroup:
    """One running service and the id of its process group (POSIX, ``--detached``)."""

    name: str
    pgid: int


def run_groups(raw: object) -> tuple[RunGroup, ...]:
    """The valid entries of ``groups`` in a run file, in their order.

    An entry counts when it is an object with a ``name`` (1 to :data:`MAX_GROUP_NAME` printable
    characters) and an integer ``pgid`` above 1 (never a bool or a float); a repeated pgid keeps
    its first entry. Anything that is not a list, or a list of more than :data:`MAX_RUN_GROUPS`
    entries, gives none at all.
    """
    if not isinstance(raw, list) or len(raw) > MAX_RUN_GROUPS:
        return ()
    groups: list[RunGroup] = []
    seen: set[int] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name, pgid = entry.get("name"), entry.get("pgid")
        if not isinstance(name, str) or not 0 < len(name) <= MAX_GROUP_NAME:
            continue
        if not name.isprintable() or not isinstance(pgid, int) or isinstance(pgid, bool):
            continue
        if not 1 < pgid < _PGID_LIMIT or pgid in seen:
            continue
        seen.add(pgid)
        groups.append(RunGroup(name, pgid))
    return tuple(groups)


@dataclass(frozen=True)
class RunInfo:
    """What ``run.json`` holds about one running supervisor."""

    pid: int
    port: int
    token: str = field(repr=False)
    started_at: str = ""
    profile: str = ""
    gateway_url: str = ""
    detached: bool = False
    grace_s: float = 20.0
    log_dir: str = ""
    #: The id of the `polder start` that started this supervisor ("" when none, or invalid).
    launch_id: str = ""
    #: The API key of this run's llama-servers ("" when none, or invalid). A secret like
    #: ``token``: never in a repr, never printed.
    llama_api_key: str = field(default="", repr=False)
    #: True when run-all leads a session of its own: its pid is the session id of everything it
    #: started (POSIX, under `polder start`). False on Windows and in a console run.
    session: bool = False
    #: The process group of each running service, in inventory order (empty when none).
    groups: tuple[RunGroup, ...] = ()
    #: Which start of the computer (and pid namespace) the pids are from ("" when unknown).
    boot: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"version": RUN_FILE_VERSION, **asdict(self)}

    @classmethod
    def from_dict(cls, raw: object, source: Path) -> RunInfo:
        if not isinstance(raw, dict) or raw.get("version") != RUN_FILE_VERSION:
            raise RunFileError(f"{source}: not a version {RUN_FILE_VERSION} run file")
        pid, port, token = raw.get("pid"), raw.get("port"), raw.get("token")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not 0 < port < 65536
            or not isinstance(token, str)
            or not token
        ):
            raise RunFileError(f"{source}: `pid`, `port` and `token` are missing or invalid")
        gateway = str(raw.get("gateway_url") or "")
        if gateway and not loopback_url(gateway):
            raise RunFileUnsafe(f"{source}: `gateway_url` is not a loopback address; refusing it")
        grace = raw.get("grace_s", 20.0)
        launch_id = raw.get("launch_id")
        llama_key = raw.get("llama_api_key")
        session, boot = raw.get("session"), raw.get("boot")
        return cls(
            pid=pid,
            port=port,
            token=token,
            started_at=str(raw.get("started_at") or ""),
            profile=str(raw.get("profile") or ""),
            gateway_url=loopback_url(gateway),
            detached=bool(raw.get("detached", False)),
            grace_s=float(grace) if isinstance(grace, int | float) else 20.0,
            log_dir=str(raw.get("log_dir") or ""),
            launch_id=launch_id if isinstance(launch_id, str) and valid_nonce(launch_id) else "",
            llama_api_key=llama_key if isinstance(llama_key, str) and valid_key(llama_key) else "",
            session=session if isinstance(session, bool) else False,
            groups=run_groups(raw.get("groups")),
            boot=boot if isinstance(boot, str) and valid_boot(boot) else "",
        )


def run_file(env: Mapping[str, str] | None = None, root: Path | None = None) -> Path:
    """``run.json`` next to ``state.json`` (see :func:`polder_sdk.profile.state_file`).

    Raises:
        paths.DataDirError: ``POLDER_DATA_DIR`` is set to a relative path.
    """
    return state_file(env, root).parent / RUN_FILE_NAME


# ---------------------------------------------------------------------------
# Owner-only on Windows
# ---------------------------------------------------------------------------


def system_icacls() -> str:
    """Absolute path of ``icacls.exe`` in the Windows system directory.

    Asked of Windows itself (``GetSystemDirectoryW``), not taken from ``PATH`` or
    ``%SystemRoot%``: a program called ``icacls`` earlier on the search path, or a changed
    environment variable, cannot stand in for it. Raises OSError outside Windows.
    """
    return _system_directory() + "\\icacls.exe"


def system_taskkill() -> str:
    """Absolute path of ``taskkill.exe`` in the Windows system directory.

    Found like :func:`system_icacls`, for the same reason. Raises OSError outside Windows.
    """
    return _system_directory() + "\\taskkill.exe"


#: The accounts Python 3.12.4+ grants a folder made with ``os.mkdir(path, 0o700)`` on Windows
#: (CVE-2024-4030): LocalSystem, the Administrators group, and OWNER RIGHTS.
#: ``icacls_owner_only`` removes them.
MKDIR_TRUSTEES = ("S-1-5-18", "S-1-5-32-544", "S-1-3-4")


def _removed_trustees(sid: str) -> list[str]:
    """``*<SID>`` of each of :data:`MKDIR_TRUSTEES`, except the user's own (Polder as SYSTEM)."""
    return [f"*{other}" for other in MKDIR_TRUSTEES if other.upper() != sid.upper()]


def icacls_owner_only(
    path: Path, sid: str, *, folder: bool = False, program: str | None = None
) -> list[str]:
    """The ``icacls`` argv that leaves ``path`` to the user ``sid`` alone (protected DACL).

    Inherited entries go (``/inheritance:r``), and so do the explicit grants Python's
    ``os.mkdir`` adds (``/remove:g``, see :data:`MKDIR_TRUSTEES`; deny entries stay). The
    user's own entry is replaced (``/grant:r``). Removing an account that has no entry is not
    an error. ``program`` defaults to :func:`system_icacls`.
    """
    grant = f"*{sid}:(OI)(CI)F" if folder else f"*{sid}:F"
    return [
        program or system_icacls(),
        str(path),
        "/inheritance:r",
        "/remove:g",
        *_removed_trustees(sid),
        "/grant:r",
        grant,
    ]


def restrict_to_owner(
    path: Path,
    *,
    folder: bool = False,
    windows: bool | None = None,
    sid: str | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """On Windows, give ``path`` an access list that grants only the current user.

    Returns ``""`` on success and outside Windows (POSIX uses the file mode), else why it failed,
    for the caller to warn about. No shell: the argv is a list.
    """
    if not (sys.platform == "win32" if windows is None else windows):
        return ""
    try:
        user = sid or current_user_sid()
        done = run(
            icacls_owner_only(path, user, folder=folder),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not make {path} private to you ({type(exc).__name__}: {exc})"
    if done.returncode != 0:
        return f"could not make {path} private to you (icacls exit code {done.returncode})"
    return ""


# ---------------------------------------------------------------------------
# Who else a folder's access list lets in (Windows)
# ---------------------------------------------------------------------------

#: SDDL writes these accounts as two-letter aliases; each maps to its SID, so a user who runs
#: as one of them (a service as SYSTEM) is recognized as the user.
SDDL_ALIASES: dict[str, str] = {
    "SY": "S-1-5-18",
    "LS": "S-1-5-19",
    "NS": "S-1-5-20",
    "BA": "S-1-5-32-544",
    "BU": "S-1-5-32-545",
    "BG": "S-1-5-32-546",
    "WD": "S-1-1-0",
    "AU": "S-1-5-11",
    "IU": "S-1-5-4",
    "NU": "S-1-5-2",
    "AN": "S-1-5-7",
    "OW": "S-1-3-4",
    "CO": "S-1-3-0",
    "CG": "S-1-3-1",
    "AC": "S-1-15-2-1",
}
#: Fixed English names for messages, keyed by SID (whatever language Windows speaks). Any other
#: account is named by its SID.
ACCOUNT_NAMES: dict[str, str] = {
    "S-1-5-18": "SYSTEM",
    "S-1-5-19": "LOCAL SERVICE",
    "S-1-5-20": "NETWORK SERVICE",
    "S-1-5-32-544": "Administrators",
    "S-1-5-32-545": "Users",
    "S-1-5-32-546": "Guests",
    "S-1-1-0": "Everyone",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-4": "INTERACTIVE",
    "S-1-5-2": "NETWORK",
    "S-1-5-7": "ANONYMOUS LOGON",
    "S-1-3-4": "OWNER RIGHTS",
    "S-1-3-0": "CREATOR OWNER",
    "S-1-3-1": "CREATOR GROUP",
    "S-1-15-2-1": "ALL APPLICATION PACKAGES",
}
#: Access-allowed entry types; deny entries grant nothing. Any other type in a DACL is not
#: understood here, and the whole list is treated as unreadable (fail closed).
_ALLOW_ACE_TYPES = frozenset({"A", "OA", "XA", "ZA"})
_DENY_ACE_TYPES = frozenset({"D", "OD", "XD"})
_TRUSTEE = r"(?:S-1-[0-9-]+|[A-Z]{2})"
#: Optional owner and group, then the DACL's flags.
_DACL_START = re.compile(rf"(?:O:{_TRUSTEE})?(?:G:{_TRUSTEE})?D:([A-Z_]*)")
_ACE = re.compile(r"\(([^()]*)\)")
#: The trustee is the sixth field of an entry: type;flags;rights;object;inherited object;SID.
_ACE_TRUSTEE_FIELD = 5
#: Characters PowerShell or Command Prompt would change inside a double-quoted path, among
#: them the typographic quotes PowerShell reads as ``"``; Polder prints no command for such a
#: path.
_SHELL_CHANGES = ("$", "`", "%", "\u201c", "\u201d", "\u201e")

#: Resolves an SDDL alias that :data:`SDDL_ALIASES` does not list (``LA``, ``LG``, ``DU``,
#: ``DA`` …: they depend on the computer or domain) to its SID; None when it cannot.
AliasResolver = Callable[[str], str | None]


def _trustee_sid(trustee: str, resolve: AliasResolver | None) -> str:
    """The SID an entry names, in upper case; an alias nobody resolves stays as written."""
    if trustee in SDDL_ALIASES:
        return SDDL_ALIASES[trustee]
    if not trustee.upper().startswith("S-1-") and resolve is not None:
        resolved = resolve(trustee)
        if resolved:
            return resolved.upper()
    return trustee.upper()


def sddl_other_trustees(
    sddl: str, user_sid: str, *, resolve: AliasResolver | None = None
) -> list[str] | None:
    """The accounts other than ``user_sid`` that an allow entry of the DACL in ``sddl`` names.

    Inherited and inherit-only entries count; deny entries do not. A null DACL
    (``D:NO_ACCESS_CONTROL``) lets everyone in. Each account is named once, by
    :data:`ACCOUNT_NAMES` or else by its SID, in the order of the entries; an alias that
    ``resolve`` cannot turn into a SID is named as written. None when the text cannot be read
    entirely: no DACL, an entry with nested parentheses (a conditional or callback entry), an
    entry type that is neither allow nor deny, or anything but the SACL (``S:``) after the last
    entry. A caller treats None as a problem (fail closed). Ported from the gateway's
    ``parseSddl`` (``apps/api/src/admin/admin-token.ts``).
    """
    entries = _other_entries(sddl, user_sid, resolve)
    return None if entries is None else _account_names(entries)


def _account_names(entries: list[tuple[str, bool]]) -> list[str]:
    names: list[str] = []
    for entry_sid, _from_above in entries:
        name = ACCOUNT_NAMES.get(entry_sid, entry_sid)
        if name not in names:
            names.append(name)
    return names


def _other_entries(
    sddl: str, user_sid: str, resolve: AliasResolver | None = None
) -> list[tuple[str, bool]] | None:
    """(SID, inherited) of each allow entry in ``sddl`` for anyone but ``user_sid``.

    The parse behind :func:`sddl_other_trustees`, with its None for text it cannot read. A
    null DACL is one entry for Everyone.
    """
    text = sddl.strip()
    start = _DACL_START.match(text)
    if start is None:
        return None
    if "NO_ACCESS_CONTROL" in start.group(1):
        return [("S-1-1-0", False)]
    rest = text[start.end() :]
    user = user_sid.upper()
    entries: list[tuple[str, bool]] = []
    while (entry := _ACE.match(rest)) is not None:
        rest = rest[entry.end() :]
        fields = entry.group(1).split(";")
        if len(fields) <= _ACE_TRUSTEE_FIELD:
            return None
        if fields[0] in _DENY_ACE_TYPES:
            continue
        if fields[0] not in _ALLOW_ACE_TYPES:
            return None
        entry_sid = _trustee_sid(fields[_ACE_TRUSTEE_FIELD], resolve)
        if entry_sid != user:
            flags = fields[1]
            from_above = "ID" in (flags[i : i + 2] for i in range(0, len(flags), 2))
            entries.append((entry_sid, from_above))
    if rest and not rest.startswith("S:"):
        return None
    return entries


def icacls_repair_command(path: Path, sid: str) -> str:
    """The command a user runs to leave the folder ``path`` to ``sid`` alone.

    It grants the user first (a folder Python made with mode 0o700 may let the user in only
    through OWNER RIGHTS), then removes the accounts of :data:`MKDIR_TRUSTEES`. One folder, no
    ``/T``: ``icacls /T`` follows junctions into folders elsewhere (``/L`` does not stop it),
    while the change to this folder reaches the files and folders that inherit from it without
    crossing a junction. Quoted so it runs as shown in both PowerShell and Command Prompt.
    """
    removed = " ".join(_removed_trustees(sid))
    return f'icacls "{path}" /grant:r "*{sid}:(OI)(CI)F" /remove:g {removed}'


def _private_administrators_folder(path: Path) -> bool:
    # Imported here, not at the top: winacl imports this module.
    from polder_sdk import winacl

    return winacl.private_administrators_folder(PureWindowsPath(path))


def folder_access_problems(
    path: Path,
    *,
    sid: str | None = None,
    read: Callable[[Path], str] | None = None,
    owned: Callable[[Path], bool] | None = None,
    administrators: Callable[[Path], bool] | None = None,
    resolve: AliasResolver | None = None,
) -> list[str]:
    """Why the folder ``path`` is not the current user's alone (Windows).

    Its owner must be the user (or the token's default owner), and its access list must let in
    nobody else. A folder of the Administrators group passes the owner check too, when the user
    is a member and nobody else is let in: normally an elevated first start of the same user made
    it (:func:`polder_sdk.winacl.private_administrators_folder`). An owner or access list that
    cannot be read or checked is a problem too. Each command printed runs as shown, on its own
    between ``" ; "`` separators or at the end; a path with ``$``, a backtick, ``%``, or a
    typographic quote gets no command at all. ``sid`` (the user), ``read`` (returns the SDDL),
    ``owned``, ``administrators``, and ``resolve`` (see :data:`AliasResolver`) are for tests.
    """
    problems: list[str] = []
    try:
        if not (owned or _owned_by_you)(path) and not (
            administrators or _private_administrators_folder
        )(path):
            problems.append(f"{path} is not owned by you")
    except OSError as exc:
        problems.append(f"{path}: {exc}")
    try:
        user = sid or current_user_sid()
        sddl = (read or _dacl_sddl)(path)
    except OSError as exc:
        return [*problems, f"could not read the permissions of {path} ({exc})"]
    resolver = resolve if resolve is not None else _resolve_alias
    return [*problems, *_access_list_problems(path, sddl, user, resolver)]


def _access_list_problems(path: Path, sddl: str, user: str, resolve: AliasResolver) -> list[str]:
    entries = _other_entries(sddl, user, resolve)
    printable = not any(character in str(path) for character in _SHELL_CHANGES)
    troubleshooting = "see Troubleshooting in the Polder docs"
    if entries is None:
        if not printable:
            return [f"{path} has permissions Polder cannot check; {troubleshooting}"]
        return [f'{path} has permissions Polder cannot check; look at them with: icacls "{path}"']
    if not entries:
        return []
    names = ", ".join(_account_names(entries))
    if not printable:
        return [
            f"{path} is also open to {names}; its name holds a character a shell would change "
            f"($, `, % or a typographic quote), so Polder prints no command: {troubleshooting}"
        ]
    repair = icacls_repair_command(path, user)
    standard = set(MKDIR_TRUSTEES)
    explicit = list(
        dict.fromkeys(
            entry_sid
            for entry_sid, from_above in entries
            if not from_above and entry_sid not in standard
        )
    )
    inherited = any(from_above for _entry_sid, from_above in entries)
    if not explicit and not inherited:
        return [f"{path} is also open to {names}; to leave it to you alone, run: {repair}"]
    steps = [
        "first give yourself full control and remove SYSTEM, Administrators, and OWNER RIGHTS: "
        + repair
    ]
    by_sid = [entry_sid for entry_sid in explicit if entry_sid.startswith("S-1-")]
    unnamed = [entry_sid for entry_sid in explicit if not entry_sid.startswith("S-1-")]
    if by_sid:
        removed = " ".join(f"*{entry_sid}" for entry_sid in by_sid)
        steps.append(f'then remove the other accounts: icacls "{path}" /remove:g {removed}')
    if inherited:
        steps.append(
            f'then drop the entries inherited from the folder above: icacls "{path}" /inheritance:r'
        )
    if unnamed:
        steps.append(
            f"remove {', '.join(unnamed)} on the Security tab of the folder's Properties "
            "(Polder cannot name the account)"
        )
    return [f"{path} is also open to {names}; " + " ; ".join(steps) + f" ; {troubleshooting}"]


#: The DACL flags of a folder Python made: ``P`` (protected) as created, ``PAI`` once the
#: pre-#52 ``icacls_owner_only`` added the user's entry.
_PYTHON_MKDIR_FLAGS = frozenset({"P", "PAI"})
#: The first five fields of each entry Python writes: allow, inherited by files and folders,
#: full access, no object types.
_PYTHON_MKDIR_ACE = ["A", "OICI", "FA", "", ""]


def is_python_mkdir_default(
    sddl: str, user_sid: str, *, resolve: AliasResolver | None = None
) -> bool:
    """True when the DACL in ``sddl`` is exactly the one ``os.mkdir(path, 0o700)`` writes.

    That is Python 3.12.4+ on Windows (CVE-2024-4030): protected, and one
    ``(A;OICI;FA;;;<account>)`` entry each for SYSTEM, Administrators, and OWNER RIGHTS,
    optionally one more of the same form for ``user_sid`` (also as an alias ``resolve`` turns
    into it), and nothing else. Any other account, inherited entry, deny entry, other rights,
    or text that does not parse makes it False. Without OWNER RIGHTS it is False too: only the
    descriptor Python is known to write counts. Only such a folder is repaired without asking
    (:func:`repair_python_default`); anything else is reported.
    """
    text = sddl.strip()
    start = _DACL_START.match(text)
    if start is None or start.group(1) not in _PYTHON_MKDIR_FLAGS:
        return False
    rest = text[start.end() :]
    seen: list[str] = []
    while (entry := _ACE.match(rest)) is not None:
        rest = rest[entry.end() :]
        fields = entry.group(1).split(";")
        if (
            len(fields) != _ACE_TRUSTEE_FIELD + 1
            or fields[:_ACE_TRUSTEE_FIELD] != _PYTHON_MKDIR_ACE
        ):
            return False
        seen.append(_trustee_sid(fields[_ACE_TRUSTEE_FIELD], resolve))
    if rest and not rest.startswith("S:"):
        return False
    required = set(MKDIR_TRUSTEES)
    return len(seen) == len(set(seen)) and required <= set(seen) <= required | {user_sid.upper()}


def repair_python_default(
    path: Path,
    *,
    sid: str | None = None,
    read: Callable[[Path], str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    owned: Callable[[Path], bool] | None = None,
    resolve: AliasResolver | None = None,
) -> str:
    """Give the folder ``path`` an access list for the current user alone, if Python made it.

    Only when the folder is the user's own (its owner is the user or the token's default owner,
    so an administrator's elevated run never takes over another user's folder) and
    :func:`is_python_mkdir_default` holds: then the same ``icacls`` call as for a new folder
    (:func:`icacls_owner_only`) replaces the list, and grants the user, who may have had no
    entry of their own. Any other folder, or one whose owner or access list cannot be read, is
    left exactly as it is, for :func:`folder_access_problems` to report. Returns ``""``, or why
    the repair failed. ``sid``, ``read`` (returns the SDDL), ``run``, ``owned``, and
    ``resolve`` are for tests.
    """
    try:
        if not (owned or _owned_by_you)(path):
            return ""
        user = sid or current_user_sid()
        sddl = (read or _dacl_sddl)(path)
    except OSError:
        return ""
    resolver = resolve if resolve is not None else _resolve_alias
    if not is_python_mkdir_default(sddl, user, resolve=resolver):
        return ""
    return restrict_to_owner(path, folder=True, windows=True, sid=user, run=run)


# ---------------------------------------------------------------------------
# Writing, reading, removing
# ---------------------------------------------------------------------------


def write_run_file(
    path: Path, info: RunInfo, on_problem: Callable[[str], None] | None = None
) -> Path:
    """Write ``run.json`` owner-only and atomically (a temporary file, then a rename).

    The folder is created owner-only when it does not exist. The temporary file has a random name
    and is created exclusively with mode 0600 (``mkstemp``); on Windows it gets an owner-only
    access list before the token is written. ``on_problem`` hears about an access list that could
    not be set (a warning: the per-user folder still protects it).
    """
    report = on_problem or (lambda _message: None)
    created = not path.parent.exists()
    paths.ensure_private_dir(path.parent)
    if created:
        problem = restrict_to_owner(path.parent, folder=True)
        if problem:
            report(problem)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        # Wrapped at once, so the file is closed before the cleanup below (Windows cannot remove
        # an open file), and secured before the first byte of the token is written.
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            if sys.platform != "win32":
                os.fchmod(out.fileno(), PRIVATE_FILE_MODE)
            else:
                problem = restrict_to_owner(temporary)
                if problem:
                    report(problem)
            json.dump(info.to_dict(), out, indent=2)
            out.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as exc:  # e.g. a virus scanner holds it; never hide the original error
            report(f"could not remove {temporary}: {exc}")
        raise
    return path


def _ownership_problem(path: Path, info: os.stat_result) -> str:
    if not stat.S_ISREG(info.st_mode):
        return f"{path} is not a regular file; refusing it"
    if sys.platform == "win32":
        return _windows_owner_problem(path)
    if info.st_uid != os.getuid():
        return f"{path} is not owned by you (uid {info.st_uid}); refusing it"
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        return f"{path} can be read or changed by other users (mode {mode:o}); refusing it"
    return ""


def read_run_file(path: Path) -> RunInfo | None:
    """The run file's contents, or None when there is none.

    Raises:
        RunFileUnsafe: the file is not a regular file this user owns and alone can read, or it
            names an address off loopback.
        RunFileError: the file exists but is not a valid run file.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:  # also a symbolic link (O_NOFOLLOW)
        raise RunFileUnsafe(f"{path} cannot be opened safely ({exc}); refusing it") from exc
    with os.fdopen(fd, "rb") as handle:
        problem = _ownership_problem(path, os.fstat(handle.fileno()))
        if problem:
            raise RunFileUnsafe(problem)
        data = handle.read(MAX_RUN_FILE_BYTES + 1)
    if len(data) > MAX_RUN_FILE_BYTES:
        raise RunFileError(f"{path} is too large to be a run file")
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise RunFileError(f"{path} is not JSON ({exc})") from exc
    return RunInfo.from_dict(raw, path)


def remove_run_file(path: Path, pid: int | None = None, token: str | None = None) -> bool:
    """Remove ``run.json``; with ``pid`` (and ``token``), only when it still names that run.

    A supervisor passes its own pid and token, so it never removes the file of a newer one. A
    file that is unsafe to read is never removed here. Returns True when a file was removed.
    """
    if pid is not None or token is not None:
        try:
            current = read_run_file(path)
        except RunFileError:
            return False
        if current is None or (pid is not None and current.pid != pid):
            return False
        if token is not None and not hmac.compare_digest(current.token, token):
            return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def private_file_problems(path: Path) -> list[str]:
    """Why ``path`` is not a run file only this user owns and reads (empty when absent)."""
    try:
        info = path.lstat()
    except OSError:
        return []
    problem = _ownership_problem(path, info)
    return [problem] if problem else []


# ---------------------------------------------------------------------------
# Windows: processes, owners, SIDs
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000
    _STILL_ACTIVE = 259
    _WAIT_TIMEOUT = 0x102
    _ERROR_ACCESS_DENIED = 5
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _DACL_SECURITY_INFORMATION = 0x4
    _SDDL_REVISION_1 = 1
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    _TOKEN_OWNER = 4

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.GetSystemDirectoryW.restype = wintypes.UINT
    _kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.EqualSid.restype = wintypes.BOOL
    _advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    _advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    ]

    def _win_error(what: str) -> OSError:
        code = ctypes.get_last_error()
        return OSError(f"{what} failed (win32 error {code})")

    def _windows_pid_alive(pid: int) -> bool:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Access denied means the process exists but belongs to someone else.
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)

    def _windows_process_watch(pid: int) -> Callable[[], bool]:
        # The handle pins this very process: a later process with the same id is not it.
        handle = _kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return lambda: False

        def alive() -> bool:
            return bool(_kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT)

        return alive

    def _token_sids() -> list[tuple[Any, Any]]:
        """(buffer, SID pointer) of this process's user and default owner."""
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
        ):
            raise _win_error("OpenProcessToken")
        try:
            sids: list[tuple[Any, Any]] = []
            for kind in (_TOKEN_USER, _TOKEN_OWNER):
                size = wintypes.DWORD()
                _advapi32.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
                buffer = ctypes.create_string_buffer(size.value)
                if not _advapi32.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
                    raise _win_error("GetTokenInformation")
                sids.append((buffer, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]))
            return sids
        finally:
            _kernel32.CloseHandle(token)

    def _owned_by_you(path: Path) -> bool:
        """True when the owner of ``path`` is this process's user or the token's default owner.

        Raises:
            OSError: the owner (``its owner cannot be read (win32 error N)``) or this process's
                account (``your account cannot be read (…)``) cannot be read.
        """
        owner = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        code = _advapi32.GetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION,
            ctypes.byref(owner),
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if code != 0:
            raise OSError(f"its owner cannot be read (win32 error {code})")
        try:
            try:
                sids = _token_sids()
            except OSError as exc:
                raise OSError(f"your account cannot be read ({exc})") from exc
            # The user, or the token's default owner (an elevated administrator's files are
            # owned by the Administrators group).
            return any(_advapi32.EqualSid(owner, sid) for _buffer, sid in sids)
        finally:
            _kernel32.LocalFree(descriptor)

    def _windows_owner_problem(path: Path) -> str:
        try:
            if _owned_by_you(path):
                return ""
            # Imported here, not at the top: winacl imports this module.
            from polder_sdk import winacl

            if winacl.private_administrators_file(PureWindowsPath(path)):
                return ""
        except OSError as exc:
            return f"{path}: {exc}; refusing it"
        return f"{path} is not owned by you; refusing it"

    def _resolve_alias(alias: str) -> str | None:
        """The SID Windows gives an SDDL alias (``LA`` → ``S-1-5-21-…-500``); None if none."""
        if not (len(alias) == 2 and alias.isascii() and alias.isalpha() and alias.isupper()):
            return None
        sid = ctypes.c_void_p()
        if not _advapi32.ConvertStringSidToSidW(alias, ctypes.byref(sid)):
            return None
        try:
            text = wintypes.LPWSTR()
            if not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                return None
            try:
                return str(text.value) if text.value else None
            finally:
                _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
        finally:
            _kernel32.LocalFree(sid)

    def _dacl_sddl(path: Path) -> str:
        """The DACL of ``path`` as SDDL (``D:P(A;OICI;FA;;;S-1-5-21-…)``).

        Raises:
            OSError: the access list cannot be read (``win32 error N``).
        """
        descriptor = ctypes.c_void_p()
        code = _advapi32.GetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION,
            None,
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if code != 0:
            raise OSError(f"win32 error {code}")
        try:
            text = wintypes.LPWSTR()
            if not _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, _SDDL_REVISION_1, _DACL_SECURITY_INFORMATION, ctypes.byref(text), None
            ):
                raise _win_error("ConvertSecurityDescriptorToStringSecurityDescriptor")
            try:
                return str(text.value or "")
            finally:
                _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
        finally:
            _kernel32.LocalFree(descriptor)

    def current_user_sid() -> str:
        """The current user's SID as a string (``S-1-5-21-…``)."""
        _buffer, sid = _token_sids()[0]
        text = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _win_error("ConvertSidToStringSid")
        try:
            return str(text.value)
        finally:
            _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))

    def _system_directory() -> str:
        """The Windows system directory (``System32``), as Windows reports it."""
        size = _kernel32.GetSystemDirectoryW(None, 0)  # length including the terminator
        if not size:
            raise _win_error("GetSystemDirectory")
        buffer = ctypes.create_unicode_buffer(size)
        written = _kernel32.GetSystemDirectoryW(buffer, size)
        if not written or written >= size:
            raise _win_error("GetSystemDirectory")
        return buffer.value

else:

    def current_user_sid() -> str:
        """Windows only."""
        raise OSError("SIDs exist on Windows only")

    def _system_directory() -> str:
        """Windows only."""
        raise OSError("the system directory exists on Windows only")

    def _windows_owner_problem(path: Path) -> str:
        return ""

    def _owned_by_you(path: Path) -> bool:
        """Windows only."""
        raise OSError("its owner is read on Windows only")

    def _resolve_alias(alias: str) -> str | None:
        """Windows only: SDDL aliases are resolved by Windows."""
        return None

    def _dacl_sddl(path: Path) -> str:
        """Windows only."""
        raise OSError("access lists exist on Windows only")


# ---------------------------------------------------------------------------
# Is a process still running?
# ---------------------------------------------------------------------------


def supervisor_reachable(info: RunInfo, timeout_s: float = 0.5) -> bool:
    """True when the run file's process still runs and its control port accepts a connection.

    A run file whose process is gone, or whose pid now belongs to an unrelated process that
    does not listen on the port, is stale. Whether the listener really is that supervisor is
    proven over the channel (the client's challenge), not here.
    """
    if not pid_alive(info.pid):
        return False
    try:
        with socket.create_connection(("127.0.0.1", info.port), timeout=timeout_s):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    """True while a process with this id exists (on POSIX also when it belongs to another user)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_watch(pid: int) -> Callable[[], bool]:
    """A check that stays True while that one process runs.

    On Windows it holds a handle to the process from now on, so a new process that reuses the id
    later does not count. On POSIX it probes the pid.
    """
    if sys.platform == "win32":
        return _windows_process_watch(pid)
    return lambda: pid_alive(pid)
