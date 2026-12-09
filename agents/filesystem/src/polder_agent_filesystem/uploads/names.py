"""The file name the agent writes for an upload into the documents folder (ADR 0020).

The client's file name is only a suggestion. :func:`stored_stem` turns it into a stem that is
safe as one path component on Windows, macOS and Linux:

- the base name only: everything up to the last ``/`` or ``\\`` is dropped;
- control characters, lone surrogates, line and paragraph separators, format characters (the
  byte order mark, bidirectional marks, overrides and isolates, zero-width characters, the soft
  hyphen, tag characters), and the characters Windows forbids (``< > : " / \\ | ? *``) are
  removed;
- the name is normalized to NFC; the accepted extension is dropped from its end (the agent adds
  it again, in lowercase);
- leading dots and spaces, and trailing dots and spaces, are removed (Windows drops trailing
  ones itself, and a leading dot hides a file);
- every dot left in the stem becomes ``_``, so no inner extension survives: ``x.docx.exe``
  uploaded as a PDF is written as ``x_docx_exe.pdf``;
- a name whose part before the first dot is a reserved Windows device name (``CON``, ``PRN``,
  ``AUX``, ``NUL``, ``CONIN$``, ``CONOUT$``, ``COM0`` to ``COM9``, ``LPT0`` to ``LPT9``, and the
  ``COM``/``LPT`` forms with the superscript digits ``¹ ² ³``), in any case, gets an ``_`` after
  that part, so it is no longer reserved;
- the result is cut so that the whole name, with a collision suffix such as `` (100)`` and the
  extension, fits in NAME_MAX_BYTES bytes of UTF-8 (the tightest common limit: ext4 and APFS
  count bytes, NTFS counts UTF-16 units, which are never more than UTF-8 bytes);
- an empty result becomes PLACEHOLDER_STEM.

:func:`candidate_names` then yields ``stem.ext``, ``stem (2).ext`` ... ``stem (100).ext``: the
writer tries them in order with an exclusive create and never overwrites.

Pure functions: no file system access, no configuration.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from typing import Final

#: Device names Windows reserves in every folder (also with an extension), compared in upper case.
#: The superscript digits are those Windows treats as digits here (as Python's os.path.isreserved);
#: ``COM0`` and ``LPT0`` are included as well, since some Windows versions reserve them.
RESERVED_DEVICE_NAMES: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{d}" for d in "0123456789¹²³"}
    | {f"LPT{d}" for d in "0123456789¹²³"}
)

#: Characters Windows forbids in a file name (``/`` and ``\\`` are path separators everywhere).
_FORBIDDEN: Final = frozenset('<>:"/\\|?*')

#: Bidirectional marks, embeddings, overrides and isolates: they can make ``evil‮txt.pdf``
#: look like another name.
_BIDI: Final = frozenset("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")

#: Unicode categories removed: controls, format characters (zero-width characters, the soft
#: hyphen, tag characters, and the bidirectional controls above), lone surrogates, line and
#: paragraph separators.
_REMOVED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

#: The stem of a name that has nothing left after cleaning.
PLACEHOLDER_STEM: Final = "upload"

#: The longest file name written, in UTF-8 bytes.
NAME_MAX_BYTES: Final = 255

#: The highest collision number tried: ``stem (2).ext`` up to ``stem (100).ext``.
MAX_COLLISION_NUMBER: Final = 100

#: Room kept for the longest collision suffix, `` (100)``.
_SUFFIX_RESERVE: Final = len(f" ({MAX_COLLISION_NUMBER})")

_SEPARATORS: Final = re.compile(r"[\\/]")


def is_reserved_device_name(name: str) -> bool:
    """True when Windows treats ``name`` as a device: its part before the first dot, without
    trailing spaces, is in RESERVED_DEVICE_NAMES (case-insensitive)."""
    base = name.split(".", 1)[0].rstrip(" ")
    return base.upper() in RESERVED_DEVICE_NAMES


def _keep(ch: str) -> bool:
    return (
        ch not in _FORBIDDEN
        and ch not in _BIDI
        and ch != "﻿"
        and unicodedata.category(ch) not in _REMOVED_CATEGORIES
    )


def _trim(name: str) -> str:
    """Strip leading dots and white space, and trailing dots and white space, until stable."""
    previous = None
    while previous != name:
        previous = name
        name = name.strip().lstrip(".").rstrip(".")
    return name


def _cut(name: str, max_bytes: int) -> str:
    """``name`` cut at a character boundary to at most ``max_bytes`` bytes of UTF-8."""
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    out: list[str] = []
    used = 0
    for ch in name:
        size = len(ch.encode("utf-8"))
        if used + size > max_bytes:
            break
        out.append(ch)
        used += size
    return "".join(out)


def stored_stem(suggested: str, extension: str) -> str:
    """The stem to write for an upload named ``suggested`` with the accepted ``extension``.

    See the module docstring for the rules. ``extension`` is the lowercase extension without a
    dot that the type checks accepted.
    """
    ext = extension.lower().lstrip(".")
    name = _SEPARATORS.split(suggested or "")[-1]
    name = unicodedata.normalize("NFC", "".join(ch for ch in name if _keep(ch)))
    stem, dot, suffix = name.rpartition(".")
    if dot and suffix.strip().lower() == ext:
        name = stem
    # One byte more for the "_" a reserved name gets.
    budget = NAME_MAX_BYTES - len(f".{ext}".encode()) - _SUFFIX_RESERVE - 1
    name = _trim(_cut(_trim(name), budget)).replace(".", "_")
    if is_reserved_device_name(name):
        base = len(name.split(".", 1)[0].rstrip(" "))
        name = f"{name[:base]}_{name[base:]}"
    return name or PLACEHOLDER_STEM


def candidate_names(stem: str, extension: str) -> Iterator[str]:
    """``stem.ext``, then ``stem (2).ext`` up to ``stem (MAX_COLLISION_NUMBER).ext``."""
    ext = extension.lower().lstrip(".")
    yield f"{stem}.{ext}"
    for number in range(2, MAX_COLLISION_NUMBER + 1):
        yield f"{stem} ({number}).{ext}"
