"""Verify a GGUF model against its tools/models.yaml pin before llama-server serves it (#311).

The systemd units and the Windows task run ``download-models.py verify`` before they start a
llama-server. ``tools/run-all.py``, the path of every macOS install and of the bundle, uses this
module instead. A full SHA-256 of a 22 to 29 GB model takes 10 to 30 seconds, so it is not paid at
every start: after a full hash that matches the pin, a stamp beside the model records the pin and
the file's size, modification time and inode. A later start compares the stamp with the file and
hashes again only when the stamp is missing, unreadable or differs, or the pin changed.

The stamp only saves time: it is not a signature. Whoever can write the models directory can
also write the stamp, which is why run-all warns when others can write that directory.

Standard library only, like the other bootstrap helpers.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

_CHUNK = 8 * 1024 * 1024


class ModelPinError(ValueError):
    """The model does not match its pin; llama-server must not start with it."""


def stamp_path(model: Path) -> Path:
    """The stamp beside ``model``: a hidden file, so a listing of the models stays clean."""
    return model.with_name(f".{model.name}.verified.json")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fingerprint(model: Path, pin: str) -> dict[str, object]:
    st = model.stat()
    return {"sha256": pin, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "inode": st.st_ino}


def _stamp_matches(model: Path, pin: str) -> bool:
    try:
        recorded = json.loads(stamp_path(model).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(recorded, dict) and recorded == _fingerprint(model, pin)


def _write_stamp(model: Path, pin: str) -> None:
    """Best effort: a models directory that cannot be written only costs a hash next time."""
    target = stamp_path(model)
    temp = target.with_name(target.name + ".tmp")
    try:
        temp.write_text(json.dumps(_fingerprint(model, pin)), encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        temp.unlink(missing_ok=True)


def verify_model(model: Path, pin: str) -> str:
    """Check ``model`` against the SHA-256 ``pin``; returns ``"stamp"`` or ``"hashed"``.

    Raises:
        ModelPinError: the file's SHA-256 is not the pin. A stale stamp is removed first, so a
            corrected file is hashed again on the next start.
    """
    pin = pin.lower()
    if _stamp_matches(model, pin):
        return "stamp"
    actual = sha256_of(model)
    if actual != pin:
        stamp_path(model).unlink(missing_ok=True)
        raise ModelPinError(
            f"{model.name} does not match its pinned SHA-256 in tools/models.yaml "
            f"(expected {pin}, got {actual}). The file is damaged or was replaced; "
            "download it again."
        )
    _write_stamp(model, pin)
    return "hashed"


def pin_for(inventory: object, target_path: str) -> str | None:
    """The ``sha256`` of the GGUF entry of a parsed tools/models.yaml with this ``target_path``.

    None when no GGUF entry has that path (an operator's own model) or the entry is unpinned.
    """
    if not isinstance(inventory, dict):
        return None
    wanted = Path(target_path).as_posix()
    for entry in inventory.get("models") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "gguf":
            continue
        target = entry.get("target_path")
        if isinstance(target, str) and Path(target).as_posix() == wanted:
            digest = entry.get("sha256")
            return digest.lower() if isinstance(digest, str) and digest else None
    return None
