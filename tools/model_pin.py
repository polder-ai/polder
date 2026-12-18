"""Verify a GGUF model against its tools/models.yaml pin before llama-server starts (#311).

The systemd units and the Windows task run ``download-models.py verify``, which hashes the file at
every start. ``tools/run-all.py``, the path of every macOS install and of the bundle, uses this
module instead. A full SHA-256 of a 22 to 29 GB model takes 10 to 30 seconds, so it is not paid at
every start: after a full hash that matches the pin, a stamp beside the model records the pin and
the file's identity (size, modification and change time, inode, device). A later start compares
the stamp with the file and hashes again when the stamp is missing, is not a plain file, cannot be
read, or differs.

Limits, stated plainly:

* The stamp saves time; it is not a signature. Whoever can write the models folder can write the
  stamp too, and a same-size edit that restores the old modification time is only caught through
  the change time (POSIX; Windows has no change time to compare).
* The check runs before llama-server opens the file. A swap in between, or after a crash restart
  of that server, is not caught.

Standard library only, like the other bootstrap helpers.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

_CHUNK = 8 * 1024 * 1024


class ModelPinError(ValueError):
    """The model cannot be verified against its pin; llama-server must not start with it."""


class ModelPinMismatch(ModelPinError):
    """The model was read and is not the pinned file: damaged or replaced, so permanent."""


def stamp_path(model: Path) -> Path:
    """The stamp beside ``model``: a hidden file, so a listing of the models stays clean."""
    return model.with_name(f".{model.name}.verified.json")


def _identity(st: os.stat_result, pin: str) -> dict[str, object]:
    ident: dict[str, object] = {
        "sha256": pin,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "inode": st.st_ino,
        "device": st.st_dev,
    }
    if os.name != "nt":  # on Windows st_ctime is the creation time, which never changes
        ident["ctime_ns"] = st.st_ctime_ns
    return ident


def _stamp_matches(model: Path, pin: str) -> bool:
    stamp = stamp_path(model)
    try:
        # A stamp that is a link, a pipe or anything but a plain file is not trusted (a pipe
        # would also hang the read).
        if not stat.S_ISREG(os.lstat(stamp).st_mode):
            return False
        recorded = json.loads(stamp.read_text(encoding="utf-8"))
        return bool(recorded == _identity(model.stat(), pin))
    except (OSError, ValueError):
        return False


def _hash_with_identity(model: Path) -> tuple[str, os.stat_result]:
    """The SHA-256 of ``model`` and its identity, taken through one open handle.

    Raises OSError when the file cannot be read, and ModelPinError when it changed while it was
    being hashed (the hash would then describe no file that exists).
    """
    digest = hashlib.sha256()
    with model.open("rb") as handle:
        before = os.fstat(handle.fileno())
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    if _identity(before, "") != _identity(after, "") or _identity(after, "") != _identity(
        model.stat(), ""
    ):
        raise ModelPinError(f"{model.name} changed while it was being verified; start again.")
    return digest.hexdigest(), after


def sha256_of(path: Path) -> str:
    return _hash_with_identity(path)[0]


def _write_stamp(model: Path, ident: dict[str, object]) -> bool:
    """Write the stamp; False when the folder cannot be written (the next start hashes again)."""
    target = stamp_path(model)
    temp_name = ""
    try:
        fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=target.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(ident, handle)
        os.replace(temp_name, target)
        return True
    except OSError:
        if temp_name:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
        return False


def verify_model(model: Path, pin: str) -> str:
    """Check ``model`` against the SHA-256 ``pin``.

    Returns ``"stamp"`` (a matching stamp, no hash), ``"hashed"`` (hashed and stamped) or
    ``"hashed-unstamped"`` (hashed, but the stamp could not be written).

    Raises:
        ModelPinMismatch: the file's SHA-256 is not the pin. A stale stamp is removed first, so a
            corrected file is hashed again.
        ModelPinError: it cannot be read, or changed while it was hashed.
    """
    pin = pin.lower()
    if _stamp_matches(model, pin):
        return "stamp"
    try:
        actual, st = _hash_with_identity(model)
    except OSError as exc:
        raise ModelPinError(f"{model.name} cannot be read for verification: {exc}") from exc
    if actual != pin:
        with contextlib.suppress(OSError):
            stamp_path(model).unlink(missing_ok=True)
        raise ModelPinMismatch(
            f"{model.name} does not match its pinned SHA-256 in tools/models.yaml "
            f"(expected {pin}, got {actual}). The file is damaged or was replaced; "
            "download it again."
        )
    return "hashed" if _write_stamp(model, _identity(st, pin)) else "hashed-unstamped"


def _same_file(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` are the same file: by device and inode where both exist (so
    links and letter case on a case-insensitive disk do not matter), else by resolved path."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        pass
    try:
        return os.path.normcase(a.resolve()) == os.path.normcase(b.resolve())
    except (OSError, RuntimeError):  # RuntimeError: a link loop on Python 3.12
        return False


def find_pin(
    inventory: object, model: Path, to_path: Callable[[str], Path]
) -> tuple[bool, str | None]:
    """``(found, pin)`` for ``model`` in a parsed tools/models.yaml.

    A GGUF entry matches when its ``target_path``, turned into a path by ``to_path`` (so a
    relocated models folder counts), is the same file as ``model`` after resolving links and
    case. ``found`` False: no entry covers it (an operator's own model). ``found`` True with a
    ``pin`` of None: the entry has no ``sha256``, which ``download-models.py verify`` refuses too.

    Raises:
        ModelPinError: the inventory is not a mapping with a ``models`` list (empty or damaged).
    """
    models = inventory.get("models") if isinstance(inventory, dict) else None
    if not isinstance(models, list):
        raise ModelPinError("tools/models.yaml has no `models:` list; the model cannot be verified")
    for entry in models:
        if not isinstance(entry, dict) or entry.get("kind") != "gguf":
            continue
        target = entry.get("target_path")
        if isinstance(target, str) and _same_file(to_path(target), model):
            digest = entry.get("sha256")
            return True, (digest.lower() if isinstance(digest, str) and digest else None)
    return False, None
