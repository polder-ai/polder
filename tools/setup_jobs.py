#!/usr/bin/env python3
"""Setup jobs for the setup wizard: what run-all runs through its control channel (#48).

The wizard in the web app never runs a program itself. The gateway asks run-all, through the
token-protected control channel (ADR 0015), for one of a few allow-listed jobs, and run-all runs
it as one-off child processes under its own supervision. This module holds both halves:

* **Planning** (imported by run-all): :func:`plan_job` validates a request and builds the argv of
  every step, always ``sys.executable`` (the interpreter run-all runs on, in a checkout and in a
  bundle) with a script of this installation. Nothing from the request reaches a command line
  except a validated profile id, license id, and absolute path, each as one argument.

  ``hardware``          detect the hardware and recommend a profile (this script's ``hardware``)
  ``download-models``   ``download-models.py download --profile P --progress json``, then the
                        configs, then ``polder_sdk.profile record P``. The download verifies every
                        file against its pin (also the ones already present), so its success means
                        every file is verified. This is the only job that uses the network (ADR
                        0008), and only because the user asked for it.
  ``import-pack``       ``check-pack PATH``, ``model-pack.py import PATH --progress json``, then
                        ``download-models.py verify --profile P`` (a pack need not hold every
                        file the profile needs), then the configs, then the record.

  Both model jobs take only a profile whose ``role`` is ``serving``. In a running Polder run-all
  takes them only for the recorded profile while its models are missing (an update gave it
  another model, #422), and then restarts its services once the job succeeded (``reload_after``).
  ``filesystem-root``   point the filesystem agent at a folder (this script's ``filesystem-root``);
                        then, in a running Polder, run-all restarts the agent (the runner's
                        restart hook), so the next index run reads the new folder (#224)
  ``find-packs``        list the model packs on this computer (this script's ``find-packs``): a
                        read-only listing of the places in ``setup_jobs.find_packs`` of
                        ``tools/run-all.yaml``, for the wizard to choose from
  ``find-libreoffice``  list the installed LibreOffice programs (standard places per OS, each
                        checked with ``soffice --version``, without network), the stored choice,
                        and ``confinement`` (can LibreOffice run without network here, ADR
                        0022); read-only
  ``libreoffice``       ``{enabled: true, path}`` validates that program and stores the choice
                        (refused where LibreOffice cannot run without network), or
                        ``{enabled: false}`` switches it off; the choice is a file next to the
                        filesystem agent's config (``polder_sdk.libreoffice``, issue #239), which
                        the runner's restart hook then makes the agent re-read
  ``ocr``               ``{enabled: true|false}`` stores whether the filesystem agent reads scans
                        (``polder_sdk.ocr_choice``, issue #472): a file next to the agent's
                        config, which the restart hook then makes the agent re-read. It never
                        overrules ``parsers.ocr.enabled: false`` in that config
  ``start-menu-shortcut`` add Polder to the user's own Start menu (``polder_launcher.shortcut``,
                        #234); takes no arguments, so no path reaches it from the request. Only a
                        Windows bundle offers it (``setup_status``'s ``start_menu_shortcut``)
  ``benchmark``         "Test this computer" (#313, ``tools/setup_bench.py``): measure one serving
                        profile whose models are on disk (the recorded one, or ``profile``) and
                        recommend keeping it or a smaller or larger one; records the result in
                        state.json, never the profile. Downloads nothing; limited by
                        ``setup_jobs.benchmark.timeout_s``

  The profile is recorded, and the configs are created, only after every file is verified: a
  failed or cancelled download records nothing and leaves its ``.part`` files for the next try.

* **Running** (:class:`JobRunner`): one job at a time, each step a child process whose output is
  read line by line. JSON lines with a ``phase`` are progress (the ``--progress json`` events of
  ``download-models.py`` and ``model-pack.py``); ``{"result": ...}`` and ``{"error": ...}`` are
  what this script's steps report; every other line goes to run-all's log. A job never sees the
  control channel's address or token.

* **Steps** (``python tools/setup_jobs.py <step>``): ``hardware``, ``configs`` (the data directory
  and the configs setup creates, with tools/setup.py's own helpers), ``check-pack``,
  ``filesystem-root``, ``find-packs`` (:func:`find_packs`), ``find-libreoffice``,
  ``libreoffice`` (:mod:`polder_sdk.libreoffice`), ``ocr`` (:mod:`polder_sdk.ocr_choice`) and
  ``start-menu-shortcut``. Planning only reads the request's text; what a path leads to (links
  and junctions followed, a share or not, whether it exists) is checked by the job's own step,
  so a path on an unreachable host cannot block the control channel.

* **Derived status** (:func:`setup_status`): whether a profile is recorded, its models are there,
  the configs exist, and where the filesystem agent looks. Nothing of it is stored.

The filesystem agent's root is rewritten only while its config is untouched: byte for byte the
example setup copies (``agents/filesystem/config.example.yaml``; line ends do not count), or what
this job wrote for an earlier folder. The example that 0.1.0-beta.1 and beta.2 shipped counts too
(a pinned digest): updates keep the copy setup made of it. A config edited by hand is never
changed; the job says how to set the folder there.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from control_channel import ENV_CONTROL_TOKEN, ENV_CONTROL_URL
from polder_sdk import libreoffice, ocr_choice, paths
from polder_sdk.bundle import detect_bundle
from polder_sdk.env import UnresolvedEnvVarError, resolve_env_refs
from polder_sdk.profile import ProfileError, read_profile_state, state_file

ROOT = Path(__file__).resolve().parent.parent

KINDS = (
    "hardware",
    "download-models",
    "import-pack",
    "filesystem-root",
    "find-packs",
    "find-libreoffice",
    "libreoffice",
    "ocr",
    "start-menu-shortcut",
    "benchmark",
)
#: The kinds that change the installation (models, the recorded profile): setup mode only, and
#: in a running Polder only for the recorded profile while its models are missing (#422).
INSTALLING_KINDS = ("download-models", "import-pack")
#: Changes nothing that is installed, but needs the memory a running Polder holds.
SETUP_ONLY_KINDS = ("benchmark",)
STATES = ("running", "succeeded", "failed", "cancelled")
FILESYSTEM_EXAMPLE = Path("agents") / "filesystem" / "config.example.yaml"
#: The config the filesystem agent's service names as its `requires_config` (tools/run-all.yaml).
FILESYSTEM_CONFIG = FILESYSTEM_EXAMPLE.with_name("config.yaml")
FILESYSTEM_CONFIG_ENV = "POLDER_FILESYSTEM_CONFIG"
#: The one variable the sample config's folder may reference (config.example.yaml).
FILESYSTEM_ROOT_ENV = "POLDER_FILESYSTEM_ROOT"
PLATFORM_CONFIG = Path("polder.yaml")
PLATFORM_CONFIG_ENV = "POLDER_CONFIG"
#: The root entry of the example that the job points at the chosen folder.
ROOT_KEY = "corpus"

#: A license id or model name for ``--accept-license`` (SPDX ids, ``tools/models.yaml`` names).
_LICENSE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
MAX_LICENSES = 32
MAX_PATH_CHARS = 1024
#: The progress fields of ``download-models.py --progress json`` (and ``model-pack.py``).
EVENT_FIELDS = ("model", "file", "phase", "bytes", "total", "rate", "eta")
_EXTRA_TEXT_FIELDS = ("message", "sha256")
_TEXT_CAP = 500
ERROR_CAP = 1000
#: How many finished jobs the runner remembers.
KEEP_JOBS = 20
#: How long the cancel route waits for the job to end (then 202), and how long a stop waits.
CANCEL_WAIT_S = 5.0
CLOSE_WAIT_S = 15.0
#: The progress step of a job's restart hook (after its last step), and why the job fails when
#: the hook does: the job's own steps did their work, the running services do not use it yet.
RESTART_STEP = "restart"
RESTART_FAILED = "The folder is saved, but the documents agent did not restart: restart Polder."
#: Why a model job in a running Polder fails when run-all cannot restart its services (#422).
RELOAD_FAILED = (
    "The models are installed, but Polder could not restart its services: restart Polder."
)
LIBREOFFICE_RESTART_FAILED = (
    "The LibreOffice setting is saved, but the documents agent did not restart: restart Polder."
)
OCR_RESTART_FAILED = (
    "The setting for scanned documents is saved, but the documents agent did not restart: "
    "restart Polder."
)
#: Seconds the ``ocr`` step may run: it writes one small file.
SET_OCR_TIMEOUT_S = 30.0
#: Seconds the LibreOffice steps may run: ``find-libreoffice`` starts ``soffice --version`` once
#: per installation found (at most FIND_LIBREOFFICE_MAX of them, each limited by
#: ``polder_sdk.libreoffice.VERSION_TIMEOUT_S``), ``libreoffice`` once.
FIND_LIBREOFFICE_MAX = 4
FIND_LIBREOFFICE_TIMEOUT_S = FIND_LIBREOFFICE_MAX * libreoffice.VERSION_TIMEOUT_S + 20.0
SET_LIBREOFFICE_TIMEOUT_S = libreoffice.VERSION_TIMEOUT_S + 20.0
#: Seconds the ``start-menu-shortcut`` step may run: the interpreter start, then the shortcut is
#: written in process through COM and read back (``polder_launcher.shortcut``), with no other
#: program started; seconds on a slow disk, so this leaves ample headroom.
SHORTCUT_TIMEOUT_S = 30.0


#: Shape of an error or warning code, and of the names of its values: a page looks the code up
#: as ``setup.job.errors.<code>`` and shows the English text when it does not know it.
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
#: At most this many values go with a code.
MAX_PARAMS = 8


class JobError(ValueError):
    """A request run-all refuses (400), or a step that cannot do its work; safe to show.

    ``code`` names the reason for a page in another language (``setup.job.errors.<code>`` in
    the wizard), ``params`` the values it names (paths the administrator typed, numbers); the
    message stays the English text, the fallback. Without a code, ``code`` is None.
    """

    def __init__(self, message: str, code: str | None = None, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, Any] = params


def clean_params(params: object) -> dict[str, Any]:
    """The values of a code that may travel: named as :data:`_PARAM_NAME`, at most
    :data:`MAX_PARAMS`, each a string (capped), a finite number, a bool, or None."""
    out: dict[str, Any] = {}
    if not isinstance(params, Mapping):
        return out
    for name, value in params.items():
        if len(out) >= MAX_PARAMS:
            break
        if not isinstance(name, str) or not _PARAM_NAME.fullmatch(name):
            continue
        if isinstance(value, str):
            out[name] = value[:ERROR_CAP]
        elif value is None or isinstance(value, bool | int):
            out[name] = value
        elif isinstance(value, float) and math.isfinite(value):
            out[name] = round(value, 3)
    return out


def coded(code: object, params: object) -> dict[str, Any]:
    """``{"code", "params"}`` for an error or warning event, or ``{}`` without a usable code."""
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return {}
    return {"code": code, "params": clean_params(params)}


@dataclass(frozen=True)
class JobWarning:
    """A warning a job's result carries: the English ``text``, and its ``code`` and values."""

    code: str
    text: str
    params: Mapping[str, Any] = field(default_factory=dict)

    def detail(self) -> dict[str, Any]:
        """``{"code", "params", "text"}``, an entry of a result's ``warning_details``."""
        return {"code": self.code, "params": clean_params(self.params), "text": self.text}


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobContext:
    """What planning needs from run-all."""

    root: Path
    #: The interpreter and its flags (``sys.executable``; in a bundle with ``-E -s``).
    python: tuple[str, ...]
    #: The profile ids in ``profiles/``.
    profiles: Callable[[], Sequence[str]]
    #: A profile's ``role`` (``serving`` or ``ingest``); raises ProfileError when unreadable.
    role: Callable[[str], str]
    #: The installed llama-server, which hardware detection can ask for its devices.
    llama_server: Callable[[], Path | None] = lambda: None
    tools_dir: Path | None = None
    #: ``sys.platform`` of this computer (tests set it); the Start menu shortcut is Windows only.
    platform: str = sys.platform

    @property
    def tools(self) -> Path:
        return self.tools_dir or self.root / "tools"


@dataclass(frozen=True)
class Step:
    name: str
    argv: tuple[str, ...]
    #: Seconds the step may run; then the runner kills it and the job fails with
    #: ``timeout_error``. None: no limit (a download takes as long as it takes).
    timeout_s: float | None = None
    timeout_error: str = ""
    #: The code of ``timeout_error`` (``setup.job.errors.<code>``).
    timeout_code: str = "timed_out"


@dataclass(frozen=True)
class JobPlan:
    kind: str
    steps: tuple[Step, ...]
    warnings: tuple[str, ...] = ()
    #: ``warnings`` with their codes, in the same order (:meth:`JobWarning.detail`).
    warning_details: tuple[dict[str, Any], ...] = ()
    #: The result of a job whose steps report none.
    result: dict[str, Any] | None = None
    #: A config the job writes (relative to the installation, `/` separated): once every step
    #: succeeded, the runner's restart hook restarts the running services whose
    #: `requires_config` names it (run-all; #224). None: nothing to restart.
    restart_services_for: str | None = None
    #: What the job fails with when that restart fails, and its code.
    restart_failed: str = RESTART_FAILED
    restart_failed_code: str = "restart_failed"
    #: Once every step succeeded, the runner's reload hook asks run-all to restart every service
    #: but the gateway with the recorded profile, as the end of setup does (#422: a model job
    #: in a running Polder). run-all sets it, never the request.
    reload_after: bool = False


_DRIVE_ROOT = re.compile(r"^[A-Za-z]:\\")
_SHARE_WARNING = (
    "is on a network share: indexing is slower, and stops while the share cannot be reached"
)
#: Where a path leads that a job refuses (:func:`_location_refusal`), as a code.
LOCATION_CODES = ("device", "webdav", "share")
#: The places :func:`_protected_places` names, as a code (``other`` for any other).
PLACE_CODES = {"the Polder installation": "installation", "Polder's data directory": "data_dir"}
#: What a path names, as a code of the ``what`` value of a refused path (``other`` for any other).
WHAT_CODES = {"model pack": "pack", "folder": "folder", "LibreOffice program": "libreoffice"}


@dataclass(frozen=True)
class PathKind:
    """Where a path points, from its text alone: ``local``, ``unc`` (a share), or ``device``."""

    kind: str
    #: The server part of a share (``host`` of ``\\\\host\\share``).
    server: str = ""


def path_kind(text: str) -> PathKind:
    """Classify ``text`` without touching the file system (either slash counts).

    ``\\\\server\\share`` and ``\\\\?\\UNC\\server\\share`` are shares; ``\\\\?\\`` followed by a
    drive letter, a colon, and a backslash is a local drive; every other ``\\\\.\\...`` or
    ``\\\\?\\...`` is a device path.
    """
    normalized = text.replace("/", "\\")
    if normalized.startswith("\\\\?\\"):
        rest = normalized[4:]
        if rest[:4].upper() == "UNC\\":
            return PathKind("unc", rest[4:].split("\\", 1)[0])
        return PathKind("local") if _DRIVE_ROOT.match(rest) else PathKind("device")
    if normalized.startswith("\\\\.\\"):
        return PathKind("device")
    if normalized.startswith("\\\\"):
        return PathKind("unc", normalized[2:].split("\\", 1)[0])
    return PathKind("local")


def is_unc(path: str) -> bool:
    """True for a network share: ``\\\\server\\share``, ``\\\\?\\UNC\\...``, ``//server/...``."""
    return path_kind(path).kind == "unc"


def _location_refusal(text: str, what: str, *, share_ok: bool) -> tuple[str, str] | None:
    """``(code, reason)`` when the place ``text`` names is refused for the ``what``, else None.

    The code is one of :data:`LOCATION_CODES`.
    """
    found = path_kind(text)
    if found.kind == "device":
        return "device", f"a device path is not accepted for the {what}; give its ordinary path"
    if found.kind == "unc":
        if not found.server or "@" in found.server:
            # \\host@SSL@443\x and \\host@80\x go through WebDAV, over HTTP(S).
            return (
                "webdav",
                f"a {what} behind a web address (WebDAV, `@` in the server name) is refused",
            )
        if not share_ok:
            return (
                "share",
                f"a {what} on a network share is not imported: copy it to this computer first",
            )
    return None


def _location_problem(text: str, what: str, *, share_ok: bool) -> str | None:
    """Why the place ``text`` names is refused for the ``what``; None when it may be used."""
    refusal = _location_refusal(text, what, share_ok=share_ok)
    return None if refusal is None else refusal[1]


def _resolved(path: Path) -> str:
    """Where ``path`` really leads (links and junctions followed); a step runs this, not the
    channel, because it can touch the network."""
    return str(path.resolve())


def _args(args: object, allowed: set[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise JobError("`args` must be an object")
    unknown = set(args) - allowed
    if unknown:
        raise JobError("unknown argument(s): " + ", ".join(sorted(map(str, unknown))))
    missing = required - set(args)
    if missing:
        raise JobError("missing argument(s): " + ", ".join(sorted(missing)))
    return args


def _profile(value: object, ctx: JobContext) -> str:
    """A profile in profiles/ that serves (an ingest machine is set up with tools/setup.py)."""
    if not isinstance(value, str) or not value:
        raise JobError("`profile` must be a profile id")
    if value not in set(ctx.profiles()):
        raise JobError(f"no profile {value!r} in profiles/", "profile_unknown", profile=value)
    try:
        role = ctx.role(value)
    except ProfileError as exc:
        raise JobError(str(exc)) from exc
    if role != "serving":
        raise JobError(
            "this profile only indexes; set it up with tools/setup.py",
            "profile_not_serving",
            profile=value,
        )
    return value


def _licenses(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_LICENSES:
        raise JobError(f"`accept_licenses` must be a list of at most {MAX_LICENSES} license ids")
    for item in value:
        if not isinstance(item, str) or not _LICENSE.fullmatch(item):
            raise JobError("`accept_licenses` holds an entry that is no license id or model name")
    return list(value)


def _absolute(value: object, what: str, *, share_ok: bool) -> Path:
    """A checked absolute path, from its text alone: planning never touches the file system
    (a path on an unreachable host would block the channel). The job's first step checks
    what the path leads to (:func:`check_pack`, :func:`check_folder`)."""
    if not isinstance(value, str) or not value.strip():
        raise JobError(f"`path` must be the full path of the {what}")
    if len(value) > MAX_PATH_CHARS or any(ord(c) < 32 for c in value):
        raise JobError(f"`path` is not a usable path for the {what}")
    refusal = _location_refusal(value, what, share_ok=share_ok)
    if refusal:
        code, problem = refusal
        raise JobError(problem, f"path_{code}", what=WHAT_CODES.get(what, "other"))
    path = Path(value)
    if not path.is_absolute():  # on Windows: a drive and a root, or a share
        raise JobError(
            f"`path` must be an absolute path to the {what}, not {value!r}",
            "path_not_absolute",
            what=WHAT_CODES.get(what, "other"),
            path=value,
        )
    return path


def _pack(value: object) -> Path:
    path = _absolute(value, "model pack", share_ok=False)
    if path.suffix.lower() != ".zip":
        raise JobError("a model pack is a .zip file", "pack_name_not_zip", path=str(value))
    return path


def _libreoffice_program(value: object) -> Path:
    """The path of ``soffice`` from the request, judged from its text alone: absolute, named as
    LibreOffice's program, not on a share. The step checks what it leads to and runs it once
    (:func:`polder_sdk.libreoffice.validate`); nothing is run from here."""
    path = _absolute(value, "LibreOffice program", share_ok=False)
    if path.name.lower() not in libreoffice.BINARY_NAMES:
        raise JobError(
            "the LibreOffice program is named " + ", ".join(libreoffice.BINARY_NAMES),
            "libreoffice_wrong_name",
            names=", ".join(libreoffice.BINARY_NAMES),
            name=path.name,
        )
    return path


def _folder(value: object) -> tuple[Path, tuple[JobWarning, ...]]:
    if isinstance(value, str) and "${" in value:
        raise JobError(
            "a folder whose path holds `${` cannot be set (it reads as a variable)",
            "folder_has_variable",
            path=value,
        )
    path = _absolute(value, "folder", share_ok=True)
    warnings = (
        (JobWarning("folder_on_share", f"{value} {_SHARE_WARNING}", {"path": str(value)}),)
        if is_unc(str(value))
        else ()
    )
    return path, warnings


def check_pack(raw: str) -> None:
    """The pack step's first check: what ``raw`` leads to is a local .zip file."""
    path = Path(raw)
    try:
        real = _resolved(path)
    except (OSError, RuntimeError) as exc:
        raise JobError(f"cannot read {raw}: {exc}", "pack_unreadable", path=raw) from exc
    refusal = _location_refusal(real, "model pack", share_ok=False)
    if refusal:
        code, problem = refusal
        raise JobError(
            f"{raw} leads to {real}: {problem}", f"pack_leads_to_{code}", path=raw, target=real
        )
    if not path.is_file():
        raise JobError(f"{raw} does not exist or is not a file", "pack_missing", path=raw)
    if Path(real).suffix.lower() != ".zip":
        raise JobError(
            f"{raw} leads to {real}, which is not a .zip file",
            "pack_not_zip",
            path=raw,
            target=real,
        )


def _protected_places(
    root: Path | None = None, env: Mapping[str, str] | None = None
) -> list[tuple[str, Path]]:
    """The folders that hold Polder's own configs, tokens, and indexes: never a corpus."""
    places = [("the Polder installation", root or ROOT)]
    data = paths.data_dir(env)
    if data is not None:
        places.append(("Polder's data directory", data))
    return places


def _same_or_inside(child: str, parent: str) -> bool:
    """True when ``child`` is ``parent`` or lies under it (case-insensitive on Windows)."""
    inner = os.path.normcase(os.path.normpath(child))
    outer = os.path.normcase(os.path.normpath(parent))
    return inner == outer or inner.startswith(outer.rstrip("\\/") + os.sep)


def _overlap_problem(raw: str, real: str, places: Sequence[tuple[str, Path]]) -> JobError | None:
    """Why the folder ``real`` would index one of ``places``; None when it is clear of them."""
    for what, place in places:
        try:
            # Not _resolved: that one stands for what the request's path leads to.
            where = str(Path(place).resolve())
        except (OSError, RuntimeError):
            where = str(place)
        values = {"path": raw, "place": PLACE_CODES.get(what, "other"), "where": where}
        if _same_or_inside(real, where):
            return JobError(
                f"{raw} is inside {what} ({where}), which holds Polder's own configuration "
                "and keys; choose a folder outside it",
                "folder_inside_protected",
                **values,
            )
        if _same_or_inside(where, real):
            return JobError(
                f"{raw} contains {what} ({where}), which holds Polder's own configuration "
                "and keys; choose a folder that does not contain it",
                "folder_contains_protected",
                **values,
            )
    return None


def check_folder(raw: str, places: Sequence[tuple[str, Path]] | None = None) -> list[str]:
    """The folder step's first check: ``raw`` leads to a folder; the warnings to show.

    A folder that is, contains, or lies inside the installation or the data directory
    (``places``, default :func:`_protected_places`) is refused: indexing it would put Polder's
    own configs and tokens into the index. :func:`folder_warnings` gives the warnings with
    their codes.
    """
    return [warning.text for warning in folder_warnings(raw, places)]


def folder_warnings(raw: str, places: Sequence[tuple[str, Path]] | None = None) -> list[JobWarning]:
    """:func:`check_folder`, with the warnings as :class:`JobWarning`."""
    path = Path(raw)
    try:
        real = _resolved(path)
    except (OSError, RuntimeError) as exc:
        raise JobError(f"cannot read {raw}: {exc}", "folder_unreadable", path=raw) from exc
    refusal = _location_refusal(real, "folder", share_ok=True)
    if refusal:
        code, problem = refusal
        raise JobError(
            f"{raw} leads to {real}: {problem}", f"folder_leads_to_{code}", path=raw, target=real
        )
    overlap = _overlap_problem(raw, real, _protected_places() if places is None else places)
    if overlap:
        raise overlap
    if not path.exists():
        raise JobError(f"{raw} does not exist", "folder_missing", path=raw)
    if not path.is_dir():
        raise JobError(f"{raw} is not a folder", "folder_not_a_folder", path=raw)
    if is_unc(real) and not is_unc(raw):
        return [
            JobWarning(
                "folder_leads_to_share",
                f"{raw} leads to {real}, which {_SHARE_WARNING}",
                {"path": raw, "target": real},
            )
        ]
    return []


def plan_job(kind: str, args: object, ctx: JobContext) -> JobPlan:
    """Validate a job request and build its steps; raises :class:`JobError` (a 400)."""
    py = tuple(ctx.python)
    tools = ctx.tools
    jobs_script = str(tools / "setup_jobs.py")
    download = str(tools / "download-models.py")
    if kind == "hardware":
        _args(args, set(), set())
        argv: tuple[str, ...] = (*py, jobs_script, "hardware")
        server = ctx.llama_server()
        if server is not None:
            argv += ("--with-llama", str(server))
        return JobPlan(kind, (Step("hardware", argv),))
    if kind == "find-packs":
        _args(args, set(), set())
        # Reads only this installation's own tools/run-all.yaml, never a place it names.
        limit = load_find_packs(ctx.root).timeout_s
        step = Step(
            "find-packs",
            (*py, jobs_script, "find-packs"),
            timeout_s=limit,
            timeout_error=f"the search for model packs did not finish within {limit:g} s",
        )
        return JobPlan(kind, (step,))
    if kind == "find-libreoffice":
        _args(args, set(), set())
        step = Step(
            "find-libreoffice",
            (*py, jobs_script, "find-libreoffice"),
            timeout_s=FIND_LIBREOFFICE_TIMEOUT_S,
            timeout_error="the search for LibreOffice did not finish in time",
        )
        return JobPlan(kind, (step,))
    if kind == "libreoffice":
        checked = _args(args, {"enabled", "path"}, {"enabled"})
        enabled = checked["enabled"]
        if not isinstance(enabled, bool):
            raise JobError("`enabled` must be true or false")
        if enabled:
            program = _libreoffice_program(checked.get("path"))
            argv = (*py, jobs_script, "libreoffice", "--on", str(program))
        elif "path" in checked:
            raise JobError("`path` goes with `enabled: true` only")
        else:
            argv = (*py, jobs_script, "libreoffice", "--off")
        step = Step(
            "libreoffice",
            argv,
            timeout_s=SET_LIBREOFFICE_TIMEOUT_S,
            timeout_error="LibreOffice did not answer in time",
        )
        return JobPlan(
            kind,
            (step,),
            restart_services_for=FILESYSTEM_CONFIG.as_posix(),
            restart_failed=LIBREOFFICE_RESTART_FAILED,
            restart_failed_code="libreoffice_restart_failed",
        )
    if kind == "ocr":
        enabled = _args(args, {"enabled"}, {"enabled"})["enabled"]
        if not isinstance(enabled, bool):
            raise JobError("`enabled` must be true or false")
        step = Step(
            "ocr",
            (*py, jobs_script, "ocr", "--on" if enabled else "--off"),
            timeout_s=SET_OCR_TIMEOUT_S,
            timeout_error="the setting could not be saved in time",
        )
        return JobPlan(
            kind,
            (step,),
            restart_services_for=FILESYSTEM_CONFIG.as_posix(),
            restart_failed=OCR_RESTART_FAILED,
            restart_failed_code="ocr_restart_failed",
        )
    if kind in ("download-models", "import-pack"):
        allowed = (
            {"profile", "accept_licenses"} if kind == "download-models" else {"profile", "path"}
        )
        required = {"profile"} if kind == "download-models" else {"profile", "path"}
        checked = _args(args, allowed, required)
        profile = _profile(checked["profile"], ctx)
        finish = (
            Step("configs", (*py, jobs_script, "configs")),
            Step(
                "record",
                (*py, "-m", "polder_sdk.profile", "record", profile, "--chosen", "explicit"),
            ),
        )
        result = {"profile": profile, "recorded": True}
        if kind == "download-models":
            accepted = _licenses(checked.get("accept_licenses", []))
            licenses = tuple(arg for name in accepted for arg in ("--accept-license", name))
            fetch = Step(
                "download",
                (*py, download, "download", "--profile", profile, "--progress", "json", *licenses),
            )
            return JobPlan(kind, (fetch, *finish), result=result)
        pack = _pack(checked["path"])
        steps = (
            Step("check", (*py, jobs_script, "check-pack", str(pack))),
            Step(
                "import",
                (*py, str(tools / "model-pack.py"), "import", str(pack), "--progress", "json"),
            ),
            Step("verify", (*py, download, "verify", "--profile", profile)),
            *finish,
        )
        return JobPlan(kind, steps, result=result)
    if kind == "filesystem-root":
        checked = _args(args, {"path"}, {"path"})
        folder, warnings = _folder(checked["path"])
        step = Step("filesystem-root", (*py, jobs_script, "filesystem-root", str(folder)))
        return JobPlan(
            kind,
            (step,),
            warnings=tuple(warning.text for warning in warnings),
            warning_details=tuple(warning.detail() for warning in warnings),
            restart_services_for=FILESYSTEM_CONFIG.as_posix(),
        )
    if kind == "start-menu-shortcut":
        _args(args, set(), set())
        if not start_menu_offered(ctx.root, ctx.platform):
            raise JobError(
                "a Start menu shortcut is made only for a Polder bundle on Windows",
                "start_menu_not_offered",
            )
        step = Step(
            "start-menu-shortcut",
            (*py, jobs_script, "start-menu-shortcut"),
            timeout_s=SHORTCUT_TIMEOUT_S,
            timeout_error="the Start menu shortcut was not written in time",
        )
        return JobPlan(kind, (step,))
    if kind == "benchmark":
        checked = _args(args, {"profile"}, set())
        argv = (*py, jobs_script, "benchmark")
        if "profile" in checked:
            argv += ("--profile", _profile(checked["profile"], ctx))
        import setup_bench

        try:
            limit = setup_bench.load_bench_config(ctx.root).timeout_s
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise JobError(
                f"the test of this computer is not configured: {exc}",
                "benchmark_not_configured",
                detail=str(exc)[:ERROR_CAP],
            ) from None
        step = Step(
            "benchmark",
            argv,
            timeout_s=limit + setup_bench.RUNNER_GRACE_S,
            timeout_error=f"the test of this computer did not finish within {limit:g} s",
        )
        return JobPlan(kind, (step,))
    raise JobError(f"unknown job kind {kind!r}")


def start_menu_offered(root: Path, platform: str = sys.platform) -> bool:
    """Whether this installation can add itself to the Start menu: a bundle on Windows (#234)."""
    return platform == "win32" and detect_bundle(root, platform=platform).is_bundle


# ---------------------------------------------------------------------------
# The filesystem agent's root
# ---------------------------------------------------------------------------

_KEY_LINE = re.compile(r"""^\s*-\s*key:\s*["']?(?P<key>[^"'#\s]+)["']?\s*(#.*)?$""")
_PATH_LINE = re.compile(r"^(?P<indent>\s*)path:\s*\S")
_ITEM_LINE = re.compile(r"^\s*-\s")

#: SHA-256 of ``agents/filesystem/config.example.yaml`` as each release since 0.1.0-beta.1 shipped
#: it: 0.1.0-beta.1 (and beta.2, the same bytes) up to 0.1.1, all with ``\n`` line ends. Setup
#: copied it to the agent's config.yaml and updates keep that copy, so it still counts as
#: untouched, also with a folder this job set (#308). Any other difference makes it edited:
#: write_root replaces the whole file. Pin the digest of the example of every release before the
#: example changes (``git show <tag>:agents/filesystem/config.example.yaml | sha256sum``).
_EARLIER_EXAMPLE_SHA256 = frozenset(
    {
        # 0.1.0-beta.1 and 0.1.0-beta.2
        "ee5145c30f90947f3d72b422d1fcd7f04fbec8713792f0813e25d9893f46dc83",
        # 0.1.0-beta.3
        "54f6409df1524b05f87d5a992774b25a82e6aa13577d90e082a09ccc03be51e5",
        # 0.1.0-beta.4
        "9f1e7dd3ce7d313a901aeabe82109462e7d6acb1584b1c57dc2f76d5ee4d2b80",
        # 0.1.0-rc.1
        "34820336c2cb36b13a940a21044d15e2b70c6a5e6701e82e1f9fd81b9d5cf1cc",
        # 0.1.0
        "fef4b56565ff01087bcd2633120d6bffbb08385989c10779d90b0b03dba429fd",
        # 0.1.1
        "4b3cd648683a0a8077de8987e064d2006e6756efe5fc4b940928618cb930fe50",
    }
)
#: The root ``path:`` line of those examples, put back before hashing a copy.
_EARLIER_EXAMPLE_ROOT_LINE = '      path: "${POLDER_FILESYSTEM_ROOT:-../../examples/corpus}"\n'


def _text(raw: bytes) -> str | None:
    """``raw`` as text with ``\\n`` line ends; None when it is not UTF-8."""
    try:
        return raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return None


def set_root(template: str, folder: str) -> str:
    """``template`` with the ``path:`` of its ``corpus`` root set to ``folder``; nothing else.

    Raises ValueError when the template has no such root, or the result would not read back
    as ``folder``.
    """
    lines = template.splitlines(keepends=True)
    at = _root_path_line(lines)
    found = _PATH_LINE.match(lines[at]) if at is not None else None
    if at is None or found is None:
        raise ValueError(f"the filesystem config has no `{ROOT_KEY}` root with a `path:`")
    ending = "\n" if lines[at].endswith("\n") else ""
    # JSON is a YAML double-quoted scalar; ASCII only, so no line separator slips in.
    lines[at] = f"{found.group('indent')}path: {json.dumps(folder)}{ending}"
    result = "".join(lines)
    if _first_root(result) != folder:
        raise ValueError("the folder does not read back from the config")
    return result


def _root_path_line(lines: Sequence[str]) -> int | None:
    """The index of the ``path:`` line of the ``corpus`` root in ``lines``; None without one."""
    for index, line in enumerate(lines):
        match = _KEY_LINE.match(line)
        if match is None or match.group("key") != ROOT_KEY:
            continue
        for at in range(index + 1, len(lines)):
            if _PATH_LINE.match(lines[at]) is not None:
                return at
            if _ITEM_LINE.match(lines[at]):
                break
    return None


def _earlier_example(text: str) -> str | None:
    """The example an earlier release shipped, when ``text`` differs from it at most in the root.

    ``text`` has ``\\n`` line ends. Its root ``path:`` line is put back as shipped, and the result
    must hash to :data:`_EARLIER_EXAMPLE_SHA256`; root_state then checks that this job wrote the
    root line. None for any other text.
    """
    lines = text.splitlines(keepends=True)
    at = _root_path_line(lines)
    if at is None:
        return None
    lines[at] = _EARLIER_EXAMPLE_ROOT_LINE
    restored = "".join(lines)
    if hashlib.sha256(restored.encode("utf-8")).hexdigest() not in _EARLIER_EXAMPLE_SHA256:
        return None
    return restored


def _first_root(text: str) -> str | None:
    try:
        document = yaml.safe_load(text)
        path = document["sources"]["roots"][0]["path"]
    except (yaml.YAMLError, KeyError, IndexError, TypeError):
        return None
    return path if isinstance(path, str) else None


def root_state(current: bytes | None, example: bytes) -> tuple[str, str | None]:
    """How the filesystem config stands, and the folder it indexes first.

    ``missing`` (no config), ``sample`` (the example, untouched: the sample corpus), ``set`` (the
    example with a folder this job set), or ``edited`` (changed by hand: the job leaves it alone).
    The examples that 0.1.0-beta.1 to 0.1.1 shipped count as the example too (#308).
    """
    if current is None:
        return "missing", None
    text = _text(current)
    if text is None:
        return "edited", None
    path = _first_root(text)
    template = _text(example)
    earlier = _earlier_example(text)
    if text in (template, earlier):
        return "sample", path
    if path is not None:
        for base in (template, earlier):
            if base is None:
                continue
            with contextlib.suppress(ValueError):
                if set_root(base, path) == text:
                    return "set", path
    return "edited", path


def sample_root(path: str | None, env: Mapping[str, str], base: Path) -> str | None:
    """The folder the sample config's ``path`` stands for, expanded for display.

    Only ``POLDER_FILESYSTEM_ROOT`` is expanded (the resolver sees a one-key environment), so no
    other variable can reach the UI. A relative result is joined to ``base``, the folder the
    filesystem agent resolves relative roots against (``agents/filesystem`` of the installation),
    and normalized without touching the filesystem. ``None`` when the path cannot be expanded.
    """
    if path is None:
        return None
    # The value as the agent takes it: not stripped, so the status names the folder it indexes.
    limited = {FILESYSTEM_ROOT_ENV: env.get(FILESYSTEM_ROOT_ENV, "")}
    try:
        expanded = resolve_env_refs(path, limited)
    except UnresolvedEnvVarError:
        return None
    # A leftover "${" (the "$${" escape, or a value that holds one) is never shown as a folder.
    if not isinstance(expanded, str) or not expanded.strip() or "${" in expanded:
        return None
    return os.path.normpath(base / expanded)


def write_root(target: Path, example: Path, folder: str) -> dict[str, Any]:
    """Point the filesystem config at ``folder`` while it is untouched; raises JobError if not."""
    try:
        example_bytes = example.read_bytes()
    except OSError as exc:
        raise JobError(f"cannot read {example}: {exc}") from exc
    if target.exists() and not target.is_file():
        raise JobError(f"{target} is not a file")
    current = target.read_bytes() if target.exists() else None
    state, _path = root_state(current, example_bytes)
    if state == "edited":
        raise JobError(
            f"{target} was changed by hand, so setup leaves it as it is. To index this folder, "
            "open that file and set the `path:` of the first entry under sources.roots to it, "
            "then restart Polder. Or delete the file and choose the folder again."
        )
    template = _text(example_bytes)
    if template is None:
        raise JobError(f"{example} is not UTF-8 text")
    try:
        text = set_root(template, folder)
    except ValueError as exc:
        raise JobError(str(exc)) from exc
    if not target.parent.exists():
        paths.ensure_private_dir(target.parent)
    _replace_config(target, text)
    return {"config": str(target), "root": folder}


def _replace_config(target: Path, text: str) -> None:
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_bytes(text.encode("utf-8"))
    os.replace(temporary, target)


def refresh_root_config(target: Path, example: Path) -> bool:
    """Bring an untouched filesystem config of an earlier release up to ``example``.

    True when it was rewritten. Setup copied the example of that release, so its settings are
    nobody's choice, and what a new version improves there (Dutch next to English for OCR) would
    never reach the user. The chosen folder stays. A config that was changed by hand in any
    other way, or that is a link to another file, is left alone. For a start of Polder, when no
    service reads the file. Raises OSError or ValueError; the file is then as it was.
    """
    if target.is_symlink() or not target.is_file():
        return False
    current, example_bytes = target.read_bytes(), example.read_bytes()
    state, folder = root_state(current, example_bytes)
    template = _text(example_bytes)
    if template is None or folder is None or state not in ("sample", "set"):
        return False
    text = template if state == "sample" else set_root(template, folder)
    if text == _text(current):
        return False
    _replace_config(target, text)
    return True


# ---------------------------------------------------------------------------
# Derived status
# ---------------------------------------------------------------------------

_LOADED: dict[tuple[str, str], ModuleType] = {}
_LOAD_LOCK = threading.Lock()


def _installed_sdk_paths() -> ModuleType:
    """The installed ``polder_sdk.paths``: what a loaded tools/setup.py gets as its SDK paths.

    A bundle has no SDK sources for setup to load by path, and one module for all of them is the
    point. Lent through the loaded module, not ``sys.modules``: an entry there would outlive this
    loader and replace what other code in the process finds under that name.
    """
    return paths


def _load_tool(tools: Path, filename: str, name: str) -> ModuleType:
    """A tools/ script loaded by path (once per folder), with tools/ importable meanwhile."""
    key = (str(tools.resolve()), filename)
    with _LOAD_LOCK:
        if key in _LOADED:
            return _LOADED[key]
        module_name = f"{name}_{len(_LOADED)}"
        spec = importlib.util.spec_from_file_location(module_name, tools / filename)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {tools / filename}")
        module = importlib.util.module_from_spec(spec)
        added = str(tools) not in sys.path
        if added:
            sys.path.insert(0, str(tools))
        sys.modules[module_name] = module  # dataclasses resolve annotations through it
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
        finally:
            if added:
                sys.path.remove(str(tools))
        if filename == "setup.py":
            # every caller in setup.py looks ``load_sdk_paths`` up when it runs
            module.load_sdk_paths = _installed_sdk_paths  # type: ignore[attr-defined]
        _LOADED[key] = module
        return module


#: The most missing model names the status lists.
MAX_MISSING_MODELS = 8


def missing_model_files(tools: Path, profile_id: str) -> list[str]:
    """The models ``profile_id`` needs that are not in place (no hashing: a cheap check).

    A GGUF file by its file name (``Qwen3.5-9B-Q4_K_M.gguf``), a Hugging Face snapshot by its
    repository id. The hashes were checked when the files arrived: a profile is recorded only
    after that. Ollama tags are Ollama's own business and do not count.
    """
    dm = _load_tool(tools, "download-models.py", "polder_download_models_for_jobs")
    models_dir = dm.models_location()
    dm.use_models_location(models_dir)
    entries = dm.select_entries(
        dm.load_entries(tools / "models.yaml", models_dir=models_dir), profile_id
    )
    missing: list[str] = []
    for entry in entries:
        if entry.kind == "gguf":
            if entry.target_path is None or not entry.target_path.is_file():
                target = entry.target_path
                missing.append(target.name if target is not None else entry.filename or entry.name)
        elif entry.kind == "hf" and not dm.hf_snapshot_present(entry):
            missing.append(entry.repo_id or entry.name)
    return missing


def installed_models_present(tools: Path, profile_id: str) -> bool:
    """Whether every model file ``profile_id`` needs is in place (:func:`missing_model_files`)."""
    return not missing_model_files(tools, profile_id)


def _platform_config_present(root: Path, env: Mapping[str, str]) -> bool:
    """In data-directory mode ``<data>/config/polder.yaml`` (or what setup leaves in charge)."""
    target = paths.platform_config_file(env)
    if target is None:
        return True  # a checkout reads polder.example.yaml until the user copies it
    if env.get(PLATFORM_CONFIG_ENV, "").strip():
        return True
    return target.is_file() or (root / PLATFORM_CONFIG).is_file()


#: The most of ``index-state.json`` that is read; run-all writes well under 100 bytes.
INDEX_STATE_MAX_BYTES = 4096


def _index_started(root: Path, env: Mapping[str, str], problems: list[str]) -> bool:
    """Whether run-all recorded an index run: ``index-state.json`` with an ``index_started_at``.

    Only a regular file of at most :data:`INDEX_STATE_MAX_BYTES` is read, and its
    ``index_started_at`` counts only when it is an ISO 8601 time. Anything else (missing, a
    folder or pipe, too large, not JSON, no valid time) is False; a file that cannot be read for
    another reason than not being there is False and a problem.
    """
    try:
        path = paths.index_state_file(env, root)
    except paths.DataDirError:  # already a problem: the recorded profile could not be read
        return False
    try:
        if not path.is_file():
            return False
        with path.open("rb") as handle:
            raw = handle.read(INDEX_STATE_MAX_BYTES + 1)
    except FileNotFoundError:
        return False
    except OSError as exc:
        problems.append(f"index state: {exc}")
        return False
    if len(raw) > INDEX_STATE_MAX_BYTES:
        return False
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # not JSON or UTF-8: the next index run rewrites it
        return False
    started_at = document.get("index_started_at") if isinstance(document, dict) else None
    if not isinstance(started_at, str):
        return False
    try:
        datetime.fromisoformat(started_at)
    except ValueError:
        return False
    return True


def setup_status(
    root: Path,
    env: Mapping[str, str],
    *,
    tools_dir: Path | None = None,
    models_present: Callable[[str], bool] | None = None,
    platform: str = sys.platform,
) -> dict[str, Any]:
    """What setup has done so far, derived from the files every time.

    ``state`` is the first thing missing: ``models-missing`` (no profile recorded, which happens
    only once its models are verified, or its files are gone), ``configs-missing``, or ``ready``.
    ``missing_models`` names the recorded profile's models that are not on disk (at most
    :data:`MAX_MISSING_MODELS`), for instance after an update gave the profile another model
    (#422); absent when none is missing or ``models_present`` decides (tests).
    ``index_started`` says whether run-all ever started an index run here (its
    ``index-state.json``). ``start_menu_shortcut`` says whether the wizard may offer the
    Start menu shortcut (a Windows bundle). ``problem`` appears when something could not be read.
    """
    tools = tools_dir or root / "tools"
    problems: list[str] = []
    profile_id: str | None = None
    try:
        recorded = read_profile_state(state_file(env, root))
        profile_id = recorded.profile_id if recorded is not None else None
    except (ProfileError, paths.DataDirError, OSError) as exc:
        problems.append(str(exc))
    models = "missing"
    missing: list[str] = []
    if profile_id:
        try:
            if models_present is not None:
                models = "verified" if models_present(profile_id) else "missing"
            else:
                missing = missing_model_files(tools, profile_id)
                models = "missing" if missing else "verified"
        except Exception as exc:  # an unreadable inventory: report, never fail the status
            problems.append(f"models: {exc}")
    setup = _load_tool(tools, "setup.py", "polder_setup_for_jobs")
    target = Path(setup.filesystem_config_target(root, env))
    try:
        current = target.read_bytes() if target.is_file() else None
    except OSError as exc:
        current = None
        problems.append(f"{target}: {exc}")
    try:
        example = (root / FILESYSTEM_EXAMPLE).read_bytes()
    except OSError:
        example = b""
    fs_state, fs_path = root_state(current, example)
    # The variable picks the folder only while the config is still the sample.
    from_env = fs_state == "sample" and bool(env.get(FILESYSTEM_ROOT_ENV))
    if fs_state == "sample":
        fs_path = sample_root(fs_path, env, (root / FILESYSTEM_EXAMPLE).parent)
    filesystem_ok = current is not None or bool(env.get(FILESYSTEM_CONFIG_ENV, "").strip())
    configs = filesystem_ok and _platform_config_present(root, env)
    if models != "verified":
        state = "models-missing"
    elif not configs:
        state = "configs-missing"
    else:
        state = "ready"
    filesystem_root: dict[str, Any] = {"state": fs_state, "path": fs_path}
    if from_env:
        filesystem_root["from_env"] = True
    status: dict[str, Any] = {
        "state": state,
        "profile": profile_id,
        "models": models,
        "configs": configs,
        "filesystem_root": filesystem_root,
        "index_started": _index_started(root, env, problems),
        "start_menu_shortcut": start_menu_offered(root, platform),
    }
    if missing:
        status["missing_models"] = missing[:MAX_MISSING_MODELS]
    if problems:
        status["problem"] = "; ".join(problems)
    return status


# ---------------------------------------------------------------------------
# Model packs on this computer (find-packs)
# ---------------------------------------------------------------------------

#: The file whose ``setup_jobs.find_packs`` block names the places and the name pattern.
RUN_ALL_CONFIG = Path("tools") / "run-all.yaml"
#: The shape of a profile id (profiles/schema.json, capped like the gateway's
#: ``SETUP_PROFILE_ID_PATTERN``): the part of a pack's name its ``*`` stands for.
_PACK_PROFILE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_FIND_PACKS_KEYS = {"pattern", "places", "max_results", "max_scanned_per_folder"}
_FIND_PACKS_OPTIONAL = {"timeout_s"}
#: How long the search may take when ``timeout_s`` is not set, and its range.
FIND_PACKS_TIMEOUT_S = 20.0
FIND_PACKS_TIMEOUT_RANGE = (1.0, 300.0)
_PLACE_KEYS = {"path", "os"}
MAX_PACK_RESULTS = 100


@dataclass(frozen=True)
class PackPlace:
    """One place to look in: a folder with placeholders, on the given ``sys.platform`` values."""

    path: str
    #: The ``sys.platform`` values the place applies to; empty: every one.
    platforms: tuple[str, ...] = ()


@dataclass(frozen=True)
class FindPacksConfig:
    """The ``setup_jobs.find_packs`` block of ``tools/run-all.yaml``."""

    #: The name before the ``*`` (matched as it is) and after it (case-insensitive, ends .zip).
    prefix: str
    suffix: str
    places: tuple[PackPlace, ...]
    max_results: int
    #: Entries listed per folder at most, matching or not: a huge folder cannot hold up the job.
    max_scanned_per_folder: int
    #: Seconds the whole search may take (a hung network mount, a privacy prompt): then the
    #: runner ends it and the job fails.
    timeout_s: float = FIND_PACKS_TIMEOUT_S


def _positive(source: str, key: str, value: object, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise JobError(f"{source}: find_packs.{key} must be a whole number from 1 to {maximum}")
    return value


def _place(source: str, item: object) -> PackPlace:
    shape = "a folder, or a mapping with `path` and `os`"
    if isinstance(item, str):
        item = {"path": item}
    if not isinstance(item, dict):
        raise JobError(f"{source}: every find_packs.places entry must be {shape}")
    unknown = set(item) - _PLACE_KEYS
    if unknown:
        keys = ", ".join(sorted(map(str, unknown)))
        raise JobError(f"{source}: unknown key(s) in a find_packs.places entry: {keys}")
    path = item.get("path")
    if not isinstance(path, str) or not path.strip():
        raise JobError(f"{source}: every find_packs.places entry needs a `path`")
    for name in _PLACEHOLDER.findall(path):
        if name not in ("root", "root_parent", "home"):
            raise JobError(
                f"{source}: unknown placeholder {{{name}}} in find_packs.places "
                "(known: {root}, {root_parent}, {home})"
            )
    platforms = item.get("os", [])
    if isinstance(platforms, str):
        platforms = [platforms]
    if not isinstance(platforms, list) or not all(
        isinstance(p, str) and p.strip() for p in platforms
    ):
        raise JobError(f"{source}: find_packs.places `os` must be a sys.platform name or a list")
    return PackPlace(path.strip(), tuple(p.strip() for p in platforms))


def parse_find_packs(raw: object, source: str = str(RUN_ALL_CONFIG)) -> FindPacksConfig:
    """Validate a ``find_packs`` block; raises :class:`JobError`."""
    if not isinstance(raw, dict):
        raise JobError(f"{source}: `setup_jobs.find_packs` must be a mapping")
    unknown = set(raw) - _FIND_PACKS_KEYS - _FIND_PACKS_OPTIONAL
    if unknown:
        keys = ", ".join(sorted(map(str, unknown)))
        raise JobError(f"{source}: unknown key(s) in `setup_jobs.find_packs`: {keys}")
    missing = _FIND_PACKS_KEYS - set(raw)
    if missing:
        keys = ", ".join(sorted(missing))
        raise JobError(f"{source}: `setup_jobs.find_packs` lacks {keys}")
    pattern = raw["pattern"]
    prefix, _, suffix = pattern.partition("*") if isinstance(pattern, str) else ("", "", "")
    if (
        not isinstance(pattern, str)
        or pattern.count("*") != 1
        or any(c in pattern for c in "?[]/\\:")
        or not suffix.lower().endswith(".zip")
    ):
        raise JobError(
            f"{source}: find_packs.pattern must be a file name with one `*` (the profile id) "
            "that ends in .zip, such as polder-models-*.zip"
        )
    places = raw["places"]
    if not isinstance(places, list):
        raise JobError(f"{source}: find_packs.places must be a list")
    timeout_s = raw.get("timeout_s", FIND_PACKS_TIMEOUT_S)
    low, high = FIND_PACKS_TIMEOUT_RANGE
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, int | float)
        or not low <= timeout_s <= high
    ):
        raise JobError(f"{source}: find_packs.timeout_s must be a number from {low:g} to {high:g}")
    return FindPacksConfig(
        prefix=prefix,
        suffix=suffix,
        places=tuple(_place(source, item) for item in places),
        max_results=_positive(source, "max_results", raw["max_results"], MAX_PACK_RESULTS),
        max_scanned_per_folder=_positive(
            source, "max_scanned_per_folder", raw["max_scanned_per_folder"], 1_000_000
        ),
        timeout_s=float(timeout_s),
    )


def load_find_packs(root: Path) -> FindPacksConfig:
    """The ``setup_jobs.find_packs`` block of the installation's ``tools/run-all.yaml``."""
    source = str(RUN_ALL_CONFIG)
    try:
        raw = yaml.safe_load((root / RUN_ALL_CONFIG).read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise JobError(f"{source} is not valid YAML: {exc}") from exc
    block = raw.get("setup_jobs") if isinstance(raw, dict) else None
    if not isinstance(block, dict) or "find_packs" not in block:
        raise JobError(f"{source} has no `setup_jobs.find_packs` block")
    return parse_find_packs(block["find_packs"], source)


def pack_folders(
    config: FindPacksConfig, *, root: Path, home: Path | None, platform: str = sys.platform
) -> list[Path]:
    """The folders to look in on ``platform``, placeholders filled in, in the order configured.

    A place under ``{home}`` is left out when the home folder is unknown, a place that is not
    an absolute path once filled in is left out too.
    """
    values = {"root": str(root), "root_parent": str(root.parent)}
    if home is not None:
        values["home"] = str(home)
    folders: list[Path] = []
    for place in config.places:
        if place.platforms and platform not in place.platforms:
            continue
        names = _PLACEHOLDER.findall(place.path)
        if any(name not in values for name in names):
            continue
        folder = Path(_PLACEHOLDER.sub(lambda m: values[m.group(1)], place.path))
        if folder.is_absolute():
            folders.append(folder)
    return folders


def _pack_profile(name: str, config: FindPacksConfig) -> tuple[bool, str | None]:
    """Whether ``name`` is a pack's name, and the profile id its ``*`` part names (or None)."""
    if len(name) < len(config.prefix) + len(config.suffix):
        return False, None
    if not name.startswith(config.prefix):
        return False, None
    if name[len(name) - len(config.suffix) :].lower() != config.suffix.lower():
        return False, None
    middle = name[len(config.prefix) : len(name) - len(config.suffix)]
    return True, middle if _PACK_PROFILE.fullmatch(middle) else None


def _packs_in(folder: Path, config: FindPacksConfig) -> list[tuple[float, dict[str, Any]]]:
    """The packs directly in ``folder`` as ``(mtime, entry)``; [] for a folder it cannot use.

    Lists names and their own metadata only: no pack is opened. A link is never followed (a
    link to a share would pass for a local file), the folder itself only when it resolves to a
    local place (the rules of :func:`check_pack`). On POSIX only files of the user run-all runs
    as count (in a shared folder another user could plant one). A path longer than
    :data:`MAX_PATH_CHARS` is left out (the import would refuse it). Listing stops after
    ``max_scanned_per_folder`` entries; a folder that is missing, no folder, or not readable
    is skipped.
    """
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        real = Path(_resolved(folder))
    except (OSError, RuntimeError):
        return []
    if _location_problem(str(real), "model pack", share_ok=False):
        return []
    found: list[tuple[float, dict[str, Any]]] = []
    try:
        with os.scandir(real) as entries:
            for scanned, entry in enumerate(entries, start=1):
                if scanned > config.max_scanned_per_folder:
                    break
                matches, profile = _pack_profile(entry.name, config)
                if not matches:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    modified = datetime.fromtimestamp(info.st_mtime).astimezone()
                except (OSError, OverflowError, ValueError):
                    continue
                if uid is not None and info.st_uid != uid:
                    continue
                path = str(real / entry.name)
                if len(path) > MAX_PATH_CHARS:
                    continue
                if _location_problem(path, "model pack", share_ok=False):
                    continue
                pack = {
                    "path": path,
                    "size": info.st_size,
                    "modified": modified.isoformat(timespec="seconds"),
                    "profile": profile,
                }
                found.append((info.st_mtime, pack))
    except OSError:  # missing, no folder, no permission, or gone while listing
        pass
    return found


def find_packs(
    config: FindPacksConfig, *, root: Path, home: Path | None, platform: str = sys.platform
) -> list[dict[str, Any]]:
    """The model packs in the configured places: newest first, at most ``max_results``.

    Each entry is ``{"path", "size", "modified", "profile"}``: the full path, the size in
    bytes, the modification time (ISO 8601 to the second, local time with its offset), and the
    profile id from the name (None when the name holds none). A pack found through two places
    (the install folder's parent can be the Downloads folder) is listed once. A modification
    time in the future sorts as now, so a planted time cannot push a pack to the top; its
    ``modified`` stays the real one.
    """
    now = time.time()
    seen: set[str] = set()
    found: list[tuple[float, dict[str, Any]]] = []
    for folder in pack_folders(config, root=root, home=home, platform=platform):
        for mtime, pack in _packs_in(folder, config):
            key = os.path.normcase(pack["path"])
            if key not in seen:
                seen.add(key)
                found.append((min(mtime, now), pack))
    found.sort(key=lambda item: (-item[0], item[1]["path"]))
    return [pack for _, pack in found[: config.max_results]]


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


#: Words in a tool's output line that say something went wrong (the downloader and the pack
#: import print ``ERROR``, ``FAILED``, ``REFUSED``, ``MISSING``, ``SHA256 MISMATCH``).
_FAILURE_WORDS = ("refused", "failed", "mismatch")
_FAILURE_MARKS = ("ERROR", "error:", "MISSING")


def reads_as_failure(line: str) -> bool:
    """True for an output line that reports a failure rather than progress or information."""
    lowered = line.lower()
    return any(word in lowered for word in _FAILURE_WORDS) or any(
        mark in line for mark in _FAILURE_MARKS
    )


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """The known progress fields of one event, typed and capped; everything else is dropped."""
    out: dict[str, Any] = {}
    for key in ("model", "file", "phase"):
        value = event.get(key)
        out[key] = value[:_TEXT_CAP] if isinstance(value, str) else None
    for key in ("bytes", "total", "rate", "eta"):
        value = event.get(key)
        number = isinstance(value, int | float) and not isinstance(value, bool)
        out[key] = value if number else None
    for key in _EXTRA_TEXT_FIELDS:
        value = event.get(key)
        if isinstance(value, str):
            out[key] = value[:_TEXT_CAP]
    if isinstance(event.get("pinned"), bool):
        out["pinned"] = event["pinned"]
    return out


@dataclass
class Job:
    id: str
    kind: str
    plan: JobPlan
    state: str = "running"
    progress: dict[str, Any] | None = None
    result: Any = None
    error: str | None = None
    #: ``error`` as a code with its values (:func:`coded`), when the cause has one.
    error_code: str | None = None
    error_params: dict[str, Any] | None = None
    started_at: str = field(default_factory=_now)
    ended_at: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    proc: subprocess.Popen[str] | None = None
    thread: threading.Thread | None = None
    step_result: Any = None
    step_error: str | None = None
    #: The code and values of ``step_error`` (:func:`coded`), or ``{}``.
    step_error_code: dict[str, Any] = field(default_factory=dict)
    # The current step's first sign of what went wrong: a `failed` progress event of the
    # downloader or the pack import, and the first output line that reads as a failure.
    failed_event: str | None = None
    #: The code and values of ``failed_event`` (:func:`coded`) when the tool gave it one, or ``{}``.
    failed_event_code: dict[str, Any] = field(default_factory=dict)
    failure_line: str | None = None
    #: The current step ran past its ``timeout_s`` and was killed.
    timed_out: bool = False
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=20))

    def to_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }
        if self.error is not None and self.error_code is not None:
            out["error_code"] = self.error_code
            out["error_params"] = dict(self.error_params or {})
        return out


def job_env() -> dict[str, str]:
    """run-all's environment without the control channel's address and token."""
    return {k: v for k, v in os.environ.items() if k not in (ENV_CONTROL_URL, ENV_CONTROL_TOKEN)}


class JobRunner:
    """Runs one setup job at a time, each step a child process; remembers the last jobs.

    Every method answers ``(HTTP status, JSON body)`` for the control channel.

    ``restart`` is called on the job's thread once every step of a job whose plan names a
    config (``restart_services_for``) succeeded, also when a cancel arrived after the last step
    (the config is written by then), as one more progress step (:data:`RESTART_STEP`). It gets
    that config and returns the names of the services it restarted, which the result carries as
    ``restarted``; when it raises, the job fails with :data:`RESTART_FAILED`. It must return
    within a bounded time.

    ``reload`` is called on the job's thread once every step of a job whose plan says
    ``reload_after`` succeeded (#422), before the job counts as succeeded, so whoever sees the job
    end also sees the reload under way. It only asks run-all for the reload and returns at once;
    when it raises, the job fails with :data:`RELOAD_FAILED`.
    """

    def __init__(
        self,
        planner: Callable[[str, dict[str, Any]], JobPlan],
        *,
        cwd: Path,
        new_group: bool,
        log: Callable[[str], None],
        env: Callable[[], dict[str, str]] = job_env,
        popen: Callable[..., subprocess.Popen[str]] | None = None,
        restart: Callable[[str], Sequence[str]] | None = None,
        reload: Callable[[], None] | None = None,
    ) -> None:
        self._planner = planner
        self._reload = reload
        self._cwd = cwd
        self._new_group = new_group
        self._log = log
        self._env = env
        self._popen = popen
        self._restart = restart
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._closed = False

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._running() is not None

    def running_kind(self) -> str | None:
        """The kind of the job that runs now, or None."""
        with self._lock:
            running = self._running()
            return running.kind if running is not None else None

    def _running(self) -> Job | None:
        return next((job for job in self._jobs.values() if job.state == "running"), None)

    def _restarts(self, job: Job) -> bool:
        """Whether ``job`` ends with the restart step."""
        return job.plan.restart_services_for is not None and self._restart is not None

    def _step_count(self, job: Job) -> int:
        return len(job.plan.steps) + (1 if self._restarts(job) else 0)

    def submit(self, kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            plan = self._planner(kind, args)
        except JobError as exc:
            return 400, {"error": str(exc), **coded(exc.code, exc.params)}
        with self._lock:
            if self._closed:
                return 409, {"error": "Polder is stopping"}
            running = self._running()
            if running is not None:
                return 409, {"error": f"another setup job runs ({running.kind}, {running.id})"}
            job = Job(id=secrets.token_hex(8), kind=kind, plan=plan)
            self._jobs[job.id] = job
            self._forget_old()
            job.thread = threading.Thread(
                target=self._run, args=(job,), name=f"setup-job-{kind}", daemon=True
            )
            job.thread.start()
        self._log(f"setup job {job.id} ({kind}) started")
        return 202, {"id": job.id, "kind": kind, "state": "running"}

    def get(self, job_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return 404, {"error": f"no setup job {job_id}"}
            return 200, job.to_dict()

    def cancel(self, job_id: str, wait_s: float = CANCEL_WAIT_S) -> tuple[int, dict[str, Any]]:
        """End a running job: 200 with the final job, 202 while it still ends, 409 once done."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return 404, {"error": f"no setup job {job_id}"}
            if job.state != "running":
                return 409, {"error": f"the setup job is {job.state}", **job.to_dict()}
            job.cancel.set()
            proc = job.proc
        if proc is not None:
            self._kill(proc)
        if job.thread is not None:
            job.thread.join(wait_s)
        _status, body = self.get(job_id)
        return (200 if body.get("state") != "running" else 202), body

    def close(self, timeout_s: float = CLOSE_WAIT_S) -> None:
        """No new job from here on; a running one is cancelled (run-all is stopping)."""
        with self._lock:
            self._closed = True
            running = self._running()
        if running is not None:
            self.cancel(running.id, wait_s=timeout_s)

    def _forget_old(self) -> None:
        while len(self._jobs) > KEEP_JOBS:
            oldest = next(iter(self._jobs.values()))
            if oldest.state == "running":
                return
            self._jobs.popitem(last=False)

    # --- the job's thread -----------------------------------------------------------------

    def _run(self, job: Job) -> None:
        state, error, done = "succeeded", None, 0
        # The code of `error` and its values (`coded`), when it has one.
        code: dict[str, Any] = {}
        steps = job.plan.steps
        total = self._step_count(job)
        try:
            for index, step in enumerate(steps):
                if job.cancel.is_set():
                    break
                with self._lock:
                    job.progress = {"step": step.name, "step_index": index + 1, "steps": total}
                    job.progress.update(dict.fromkeys(EVENT_FIELDS))
                rc = self._run_step(job, index, step)
                if job.cancel.is_set():
                    break
                if job.timed_out:
                    state, error = "failed", step.timeout_error or f"{step.name} took too long"
                    code = coded(step.timeout_code, {"seconds": step.timeout_s})
                    break
                if rc != 0:
                    state, error = "failed", self._failure(job, step, rc)
                    code = self._failure_code(job)
                    break
                done += 1
        except Exception as exc:  # the supervisor must outlive a broken job
            state, error = "failed", f"the job could not run ({type(exc).__name__})"
            code = coded("job_crashed", {})
        # A cancel that arrives once every step is done changes nothing: the work is complete.
        if job.cancel.is_set() and done < len(steps):
            state, error, code = "cancelled", "cancelled", {}
        restarted: list[str] | None = None
        # A cancel after the last step does not skip the restart: the config is written.
        if state == "succeeded" and self._restarts(job):
            restarted, error = self._run_restart(job, total)
            if error is not None:
                state = "failed"
                code = coded(job.plan.restart_failed_code, {})
        if state == "succeeded" and job.plan.reload_after and self._reload is not None:
            try:
                self._reload()
            except Exception as exc:  # a failing hook fails the job, never the supervisor
                self._log(f"setup job {job.id} ({job.kind}): reload failed: {exc}")
                state, error, code = "failed", RELOAD_FAILED, coded("reload_failed", {})
        with self._lock:
            job.state, job.error, job.ended_at = state, error, _now()
            job.error_code = code.get("code") if error is not None else None
            job.error_params = code.get("params") if error is not None else None
            if state == "succeeded":
                job.result = self._result(job)
                if restarted is not None:
                    result = job.result if isinstance(job.result, dict) else {"value": job.result}
                    job.result = {**result, "restarted": restarted}
        self._log(f"setup job {job.id} ({job.kind}) {state}")

    def _run_restart(self, job: Job, total: int) -> tuple[list[str] | None, str | None]:
        """The restart step: ``(restarted service names, None)``, or ``(None, the error)``."""
        target, restart = job.plan.restart_services_for, self._restart
        if target is None or restart is None:
            return None, None
        with self._lock:
            job.progress = {"step": RESTART_STEP, "step_index": total, "steps": total}
            job.progress.update(dict.fromkeys(EVENT_FIELDS))
        try:
            return [str(name) for name in restart(target)], None
        except Exception as exc:  # a failing hook fails the job, never the supervisor
            self._log(f"setup job {job.id} ({job.kind}): restart failed: {exc}")
            return None, job.plan.restart_failed

    def _run_step(self, job: Job, index: int, step: Step) -> int:
        group: dict[str, Any] = {}
        if self._new_group:
            if sys.platform == "win32":
                group["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                group["process_group"] = 0
        popen = self._popen or subprocess.Popen
        job.step_result, job.step_error, job.step_error_code = None, None, {}
        job.failed_event, job.failed_event_code, job.failure_line = None, {}, None
        job.timed_out = False
        job.tail.clear()
        proc = popen(
            list(step.argv),
            cwd=str(self._cwd),
            env=self._env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
            **group,
        )
        with self._lock:
            job.proc = proc
            cancelled = job.cancel.is_set()
        if cancelled:
            self._kill(proc)
        timer: threading.Timer | None = None
        if step.timeout_s is not None:

            def expire() -> None:
                if proc.poll() is None:  # a step that just ended in time did not time out
                    job.timed_out = True
                    self._kill(proc)

            timer = threading.Timer(step.timeout_s, expire)
            timer.daemon = True
            timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                self._line(job, index, step, line)
            return proc.wait()
        finally:
            if timer is not None:
                timer.cancel()
            with self._lock:
                job.proc = None

    def _line(self, job: Job, index: int, step: Step, line: str) -> None:
        text = line.strip()
        if not text:
            return
        if text.startswith("{"):
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if isinstance(value, dict):
                if "phase" in value:
                    progress = {"step": step.name, "step_index": index + 1}
                    progress["steps"] = self._step_count(job)
                    progress.update(_clean_event(value))
                    with self._lock:
                        job.progress = progress
                    if progress["phase"] == "failed" and job.failed_event is None:
                        where = [str(progress[key]) for key in ("model", "file") if progress[key]]
                        message = str(progress.get("message") or "failed")
                        job.failed_event = ": ".join([*where, message])
                        job.failed_event_code = coded(value.get("code"), value.get("params"))
                    return
                if set(value) == {"result"}:
                    job.step_result = value["result"]
                    return
                if (
                    "error" in value
                    and set(value) <= {"error", "code", "params"}
                    and isinstance(value["error"], str)
                ):
                    job.step_error = value["error"][:ERROR_CAP]
                    job.step_error_code = coded(value.get("code"), value.get("params"))
                    return
        job.tail.append(text[:ERROR_CAP])
        if job.failure_line is None and reads_as_failure(text):
            job.failure_line = text[:ERROR_CAP]
        self._log(f"[setup:{job.kind}] {text}")

    @staticmethod
    def _failure(job: Job, step: Step, rc: int) -> str:
        """Why a step failed, named by the step: the cause, not whatever it printed last.

        In order: the step's own ``{"error": ...}`` event, its first ``failed`` progress event,
        its first line that reads as a failure (:func:`reads_as_failure`), its last line.
        """
        cause = job.step_error or job.failed_event or job.failure_line
        if cause is None and job.tail:
            cause = job.tail[-1]
        if not cause:
            return f"{step.name} failed (exit code {rc})"
        return f"{step.name}: {cause}"[:ERROR_CAP]

    @staticmethod
    def _failure_code(job: Job) -> dict[str, Any]:
        """The code of the cause :meth:`_failure` names: the step's own error, else its first
        ``failed`` event; ``{}`` for a cause without a code (a line it printed)."""
        if job.step_error:
            return job.step_error_code
        return job.failed_event_code if job.failed_event else {}

    @staticmethod
    def _result(job: Job) -> Any:
        result = job.step_result if job.step_result is not None else job.plan.result
        if job.plan.warnings:
            result = dict(result) if isinstance(result, dict) else {"value": result}
            result["warnings"] = [*result.get("warnings", []), *job.plan.warnings]
            if job.plan.warning_details:
                result["warning_details"] = [
                    *result.get("warning_details", []),
                    *job.plan.warning_details,
                ]
        return result

    def _kill(self, proc: subprocess.Popen[str]) -> None:
        """End a step at once: a cancelled download keeps its .part files to resume from."""
        if proc.poll() is not None:
            return
        with contextlib.suppress(OSError):
            if self._new_group and sys.platform != "win32":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()


# ---------------------------------------------------------------------------
# Steps: python tools/setup_jobs.py hardware | configs | filesystem-root PATH | find-packs | ...
# ---------------------------------------------------------------------------


def _emit(key: str, value: Any) -> None:
    print(json.dumps({key: value}), flush=True)


def _emit_error(message: str, code: str | None = None, **params: Any) -> None:
    """The step's ``{"error"}`` event, with ``code`` and ``params`` when the cause has a code."""
    event: dict[str, Any] = {"error": message[:ERROR_CAP], **coded(code, params)}
    print(json.dumps(event), flush=True)


def _step_hardware(with_llama: Path | None) -> int:
    from polder_sdk.hardware import detect_hardware
    from polder_sdk.profile import (
        load_all_profiles,
        profiles_dir,
        select_profile,
        smaller_alternatives,
    )

    path = state_file()
    profiles = load_all_profiles()
    if not profiles:
        _emit_error(f"no profiles found in {profiles_dir()}", "no_profiles")
        return 1
    report = detect_hardware(llama_server=with_llama)
    selection = select_profile(report, profiles, state=read_profile_state(path), role="serving")
    result = selection.to_dict()
    # The smaller serving profiles that can run here too, marked `recommended: false`; the
    # wizard offers them next to the recommendation (#279). They come after the candidates:
    # those match every rule, the alternatives only fit with room to spare. The order is not
    # the wizard's order (it lists the recommendation first, see `profileChoices`), and an
    # alternative's `score` is not comparable with a candidate's.
    result["candidates"] = [
        *result["candidates"],
        *(
            {**asdict(candidate), "recommended": False}
            for candidate in smaller_alternatives(
                report,
                profiles,
                role="serving",
                exclude=(c.profile_id for c in selection.candidates),
            )
        ),
    ]
    result.update(profile_downloads(ROOT / "tools" / "models.yaml", profile_ids(result)))
    _emit("result", {**result, "state_file": str(path), "hardware": report.to_dict()})
    return 0


def profile_ids(result: Mapping[str, Any]) -> list[str]:
    """Every profile the wizard can offer from a hardware result, as ``profileChoices`` does."""
    ids = [result.get("profile_to_use"), result.get("profile_id")]
    ids += [c.get("profile_id") for c in result.get("candidates", []) if isinstance(c, dict)]
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))


def profile_downloads(models_yaml: Path, ids: Sequence[str]) -> dict[str, Any]:
    """Download size and disk space per profile, from ``tools/models.yaml`` (#279).

    ``downloads`` maps each id to ``download_bytes`` (the ``size`` of its ``kind: gguf``
    entries) and ``disk_bytes`` (that plus ``download_estimate.headroom_fraction``);
    ``download_mbit_s`` is the speed the wizard states a rough time for. Empty when the file
    or its ``download_estimate`` block cannot be read: the wizard then shows no figures.
    """
    from polder_sdk.model_fit import load_inventory

    try:
        raw = yaml.safe_load(models_yaml.read_text(encoding="utf-8")) or {}
        estimate = raw.get("download_estimate") if isinstance(raw, dict) else None
        if not isinstance(estimate, dict):
            return {}
        headroom = float(estimate["headroom_fraction"])
        speed = float(estimate["reference_mbit_s"])
        models = load_inventory(models_yaml).models
    except (OSError, ValueError, TypeError, KeyError, ProfileError, yaml.YAMLError):
        return {}
    if not (0 <= headroom <= 10 and 0 < speed <= 1e6):
        return {}
    downloads = {}
    for profile_id in ids:
        size = sum(m.size_bytes for m in models if m.wanted_by(profile_id))
        downloads[profile_id] = {
            "download_bytes": size,
            "disk_bytes": int(size * (1 + headroom)),
        }
    return {"downloads": downloads, "download_mbit_s": speed}


def _step_configs(root: Path) -> int:
    """The data directory, ``polder.yaml``, and the filesystem config, as setup creates them."""
    setup = _load_tool(root / "tools", "setup.py", "polder_setup_for_jobs")
    env = dict(os.environ)
    setup.prepare_data_dir(env)
    setup.ensure_platform_config(root=root, env=env)
    setup.ensure_filesystem_config(root=root, env=env)
    target = Path(setup.filesystem_config_target(root, env))
    if not target.is_file() and not env.get(FILESYSTEM_CONFIG_ENV, "").strip():
        _emit_error(f"could not create {target}", "configs_not_created", path=str(target))
        return 1
    return 0


def _step_find_packs(root: Path) -> int:
    config = load_find_packs(root)
    try:
        home: Path | None = Path.home()
    except RuntimeError:  # no home folder known: the places under {home} are left out
        home = None
    _emit("result", {"packs": find_packs(config, root=root, home=home)})
    return 0


def _choice_file(root: Path) -> Path:
    """The LibreOffice choice file next to the filesystem agent's config, as the agent reads it."""
    return libreoffice.choice_file(libreoffice.agent_config_path(dict(os.environ), root))


def _step_find_libreoffice(root: Path) -> int:
    """List the installed LibreOffice programs (read-only), the stored choice, and whether this
    computer can run LibreOffice without network (``confinement``, ADR 0022).

    Without a working network block no program is started: each installation then reports the
    reason instead of its version, and the Administration page keeps the switch off.
    """
    confinement = libreoffice.confinement_status()
    installations: list[dict[str, Any]] = []
    for found in libreoffice.detect()[:FIND_LIBREOFFICE_MAX]:
        entry: dict[str, Any] = {"path": found, "version": None, "error": None}
        try:
            entry["version"] = libreoffice.read_version(Path(found))
        except libreoffice.LibreOfficeError as exc:
            entry["error"] = str(exc)
            reason = coded(exc.code, exc.params)
            if reason:
                entry["error_code"], entry["error_params"] = reason["code"], reason["params"]
        installations.append(entry)
    result: dict[str, Any] = {
        "installations": installations,
        "current": None,
        "confinement": confinement.to_dict(),
    }
    try:
        current = libreoffice.read_choice(_choice_file(root))
    except libreoffice.LibreOfficeError as exc:
        result["problem"] = str(exc)
        reason = coded(exc.code, exc.params)
        if reason:
            result["problem_code"], result["problem_params"] = reason["code"], reason["params"]
    else:
        result["current"] = current.to_dict() if current else None
    _emit("result", result)
    return 0


def _step_libreoffice(root: Path, on: str | None) -> int:
    """Validate and store the choice: ``on`` is the program's path, None switches it off."""
    file = _choice_file(root)
    choice = libreoffice.enable(file, on) if on else libreoffice.disable(file)
    _emit("result", {**choice.to_dict(), "config": str(file)})
    return 0


def _step_ocr(root: Path, enabled: bool) -> int:
    """Store the OCR switch next to the filesystem agent's config, where the agent reads it."""
    config = libreoffice.agent_config_path(dict(os.environ), root)
    ocr_choice.write_choice(ocr_choice.choice_file(config), enabled)
    _emit("result", {"enabled": enabled})
    return 0


def _step_filesystem_root(root: Path, folder: str) -> int:
    warnings = folder_warnings(folder)
    setup = _load_tool(root / "tools", "setup.py", "polder_setup_for_jobs")
    target = Path(setup.filesystem_config_target(root, dict(os.environ)))
    result = write_root(target, root / FILESYSTEM_EXAMPLE, folder)
    if warnings:
        result["warnings"] = [warning.text for warning in warnings]
        result["warning_details"] = [warning.detail() for warning in warnings]
    _emit("result", result)
    return 0


def _step_benchmark(root: Path, profile_arg: str | None) -> int:
    """Measure one serving profile whose models are on disk and recommend a profile (#313)."""
    import setup_bench
    from polder_sdk.hardware import detect_hardware
    from polder_sdk.profile import (
        load_all_profiles,
        load_profile,
        record_benchmark,
        select_profile,
        smaller_alternatives,
    )

    tools = root / "tools"
    config = setup_bench.load_bench_config(root)
    path = state_file()
    state = read_profile_state(path)
    profiles = load_all_profiles()
    report = detect_hardware()
    selection = select_profile(report, profiles, state=state, role="serving")
    profile_id = profile_arg or (state.profile_id if state else None) or selection.profile_to_use
    if not profile_id:
        _emit_error(
            "choose a profile first: no profile is recorded or recommended", "benchmark_no_profile"
        )
        return 1
    profile = load_profile(profile_id)
    if profile.role != "serving":
        _emit_error(
            f"profile {profile_id} is not a serving profile",
            "benchmark_not_serving",
            profile=profile_id,
        )
        return 1
    if not installed_models_present(tools, profile_id):
        _emit_error(
            f"the models of profile {profile_id} are not on this computer yet",
            "benchmark_models_missing",
            profile=profile_id,
        )
        return 1
    fitting = [c.profile_id for c in selection.candidates]
    fitting += [c.profile_id for c in smaller_alternatives(report, profiles, exclude=fitting)]
    ladder = setup_bench.profile_ladder(profiles, [*fitting, profile_id], profile_id)
    bench = _load_tool(tools, "bench-inference.py", "polder_bench_inference_for_jobs")
    run_all = _load_tool(tools, "run-all.py", "polder_run_all_for_jobs")
    spec = setup_bench.inference_spec(root, profile_id)
    target = setup_bench.build_target(run_all, profile, spec, setup_bench.free_port())
    model = target.model_file.name

    def progress(phase: str) -> None:
        print(json.dumps({"phase": phase, "model": model}), flush=True)

    try:
        measured, source = setup_bench.run_benchmark(
            bench=bench,
            config=config,
            profile_id=profile_id,
            command=target.command,
            model_name=model,
            running_url=bench.default_url(tools, profile_id),
            progress=progress,
            server_env=target.env,
            key_env=target.key_env,
        )
    except setup_bench.BenchStepError as exc:
        _emit_error(str(exc), exc.code, **exc.params)
        return 1
    except bench.BenchError as exc:
        _emit_error(str(exc), "benchmark_request_failed", detail=str(exc)[:ERROR_CAP])
        return 1
    advice = setup_bench.recommend(
        measured.ttft_s, measured.generation_tok_s, config, profile_id, ladder
    )
    entry = setup_bench.result_entry(
        measured, profile_id=profile_id, model=model, source=source, advice=advice, config=config
    )
    record_benchmark(entry, report, path=path)
    _emit("result", {**entry, "state_file": str(path)})
    return 0


def _step_start_menu_shortcut(root: Path) -> int:
    """Write the user's Start menu shortcut for this bundle, as ``Polder.cmd shortcut`` does."""
    from polder_launcher import shortcut
    from polder_launcher.layout import Installation, LauncherError

    installation = Installation(root=root, env=dict(os.environ))
    try:
        made = shortcut.create(installation, platform=sys.platform)
    except LauncherError as exc:
        _emit_error(str(exc), exc.code, **exc.params)
        return 1
    _emit("result", {"path": str(made.path), "icon": made.icon is not None})
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One step of a setup job (run by run-all).")
    steps = parser.add_subparsers(dest="step", required=True)
    hardware = steps.add_parser("hardware", help="detect the hardware and recommend a profile")
    hardware.add_argument("--with-llama", type=Path, default=None, metavar="PATH")
    steps.add_parser("configs", help="create the data directory and the configs")
    root = steps.add_parser("filesystem-root", help="point the filesystem agent at a folder")
    root.add_argument("folder")
    pack = steps.add_parser("check-pack", help="check that a model pack is a local .zip file")
    pack.add_argument("pack")
    steps.add_parser("find-packs", help="list the model packs in the configured places")
    steps.add_parser("find-libreoffice", help="list the installed LibreOffice programs")
    office = steps.add_parser("libreoffice", help="switch LibreOffice for .doc and .xls on or off")
    switch = office.add_mutually_exclusive_group(required=True)
    switch.add_argument("--on", metavar="PATH", default=None)
    switch.add_argument("--off", action="store_true")
    scans = steps.add_parser("ocr", help="switch reading scanned documents (OCR) on or off")
    scans_switch = scans.add_mutually_exclusive_group(required=True)
    scans_switch.add_argument("--on", action="store_true")
    scans_switch.add_argument("--off", action="store_true")
    steps.add_parser("start-menu-shortcut", help="add Polder to the user's Start menu (Windows)")
    bench = steps.add_parser("benchmark", help="test this computer's inference speed (#313)")
    bench.add_argument("--profile", default=None)
    args = parser.parse_args(argv)
    try:
        if args.step == "hardware":
            return _step_hardware(args.with_llama)
        if args.step == "configs":
            return _step_configs(ROOT)
        if args.step == "find-packs":
            return _step_find_packs(ROOT)
        if args.step == "find-libreoffice":
            return _step_find_libreoffice(ROOT)
        if args.step == "libreoffice":
            return _step_libreoffice(ROOT, None if args.off else args.on)
        if args.step == "ocr":
            return _step_ocr(ROOT, args.on)
        if args.step == "start-menu-shortcut":
            return _step_start_menu_shortcut(ROOT)
        if args.step == "benchmark":
            return _step_benchmark(ROOT, args.profile)
        if args.step == "check-pack":
            check_pack(args.pack)
            return 0
        return _step_filesystem_root(ROOT, args.folder)
    except (JobError, libreoffice.LibreOfficeError) as exc:
        _emit_error(str(exc), exc.code, **exc.params)
        return 1
    except (ProfileError, paths.DataDirError, OSError, ValueError) as exc:
        _emit_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
