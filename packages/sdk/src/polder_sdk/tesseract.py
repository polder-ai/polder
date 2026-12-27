"""Which Tesseract reads the text in images, for every agent and service (ADR 0029).

:func:`find_tesseract` looks in this order: the path in the configuration, the program a Polder
bundle ships, ``PATH``. The bundled program comes with its own language data, which it only finds
through ``TESSDATA_PREFIX``. :meth:`Tesseract.selected` sets both for ``pytesseract``. That package
is an optional extra of the callers, so they import it and pass it in; this module does not.

The bundled program reads no compressed image format but PNG. ``pytesseract`` hands over a PIL
picture in the format it was opened from, and as PNG when it has none: convert a picture first
(``image.convert(...)`` drops the format).

The program gets only the environment variables it needs, not the API tokens of the agent, and the
pictures and texts it exchanges with ``pytesseract`` are in a folder only this user can open.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polder_sdk.bundle import current_bundle
from polder_sdk.libreoffice import ENV_ALLOWLIST, ENV_ALLOWLIST_PREFIXES

#: The program looked up on ``PATH``.
PROGRAM = "tesseract"
#: What Tesseract may inherit beyond the names LibreOffice may (compared upper-case): its language
#: data, its threads, and the libraries of a build of the user's own.
_ENV_NAMES = ENV_ALLOWLIST | {"TESSDATA_PREFIX", "LD_LIBRARY_PATH"}
_ENV_PREFIXES = (*ENV_ALLOWLIST_PREFIXES, "OMP_", "DYLD_")
_MISSING = object()


@dataclass(frozen=True)
class Tesseract:
    """The program to run and, for the one in the bundle, its language data."""

    command: str
    #: The folder with the ``*.traineddata`` files; None: the program finds its own.
    tessdata: Path | None = None

    @contextlib.contextmanager
    def selected(self, pytesseract: Any, **variables: str) -> Iterator[None]:
        """Let ``pytesseract`` run this program inside the block, with ``variables`` set for it.

        ``TESSDATA_PREFIX`` rather than ``--tessdata-dir``: pytesseract splits its options as a
        shell would, which breaks a Windows path with a space or a backslash.

        pytesseract takes neither an environment nor a folder for its files: it hands over its
        ``environ`` and writes world-readable files next to a ``NamedTemporaryFile``. Those two
        names in its module are replaced for the block, so ``os.environ`` and the temporary folder
        of this process stay as they are. Not for two threads at once.
        """
        module = pytesseract.pytesseract
        with tempfile.TemporaryDirectory(prefix="polder-ocr-", ignore_cleanup_errors=True) as tmp:
            # Not found: a path without a program, which pytesseract reports as not installed.
            module.tesseract_cmd = self._program() or str(Path(tmp) / PROGRAM)
            replaced = {
                "environ": self._environment(**variables),
                "NamedTemporaryFile": functools.partial(tempfile.NamedTemporaryFile, dir=tmp),
            }
            before = {name: getattr(module, name, _MISSING) for name in replaced}
            try:
                for name, value in replaced.items():
                    setattr(module, name, value)
                yield
            finally:
                for name, value in before.items():
                    if value is _MISSING:
                        delattr(module, name)
                    else:
                        setattr(module, name, value)

    def _environment(self, **variables: str) -> dict[str, str]:
        """What the program inherits: no token or key, whatever this process holds."""
        env = {
            name: value
            for name, value in os.environ.items()
            if name.upper() in _ENV_NAMES or name.upper().startswith(_ENV_PREFIXES)
        }
        env.update(variables)
        if self.tessdata is not None:
            env["TESSDATA_PREFIX"] = str(self.tessdata)
        return env

    def _program(self) -> str | None:
        """The program to start: a bare name as its absolute path on ``PATH``, None without one.

        Relative ``PATH`` entries are skipped, and Windows is not left to look itself: the working
        directory can never supply the program.
        """
        if os.path.dirname(self.command):
            return self.command
        for entry in os.get_exec_path():
            folder = Path(entry.strip().strip('"'))
            if folder.is_absolute() and (found := shutil.which(str(folder / self.command))):
                return found
        return None

    def version(self, timeout_s: float | None = None) -> str:
        """The version the program reports (``5.5.6``); see :meth:`_ask` for the errors."""
        words = self._ask("--version", timeout_s).split()
        return words[1].lstrip("v") if len(words) > 1 else "unknown"

    def languages(self, timeout_s: float | None = None) -> frozenset[str]:
        """The languages the program has data for, such as ``eng``; see :meth:`_ask`."""
        lines = self._ask("--list-langs", timeout_s).splitlines()
        return frozenset(name for line in lines if (name := line.strip()) and " " not in name)

    def _ask(self, option: str, timeout_s: float | None) -> str:
        """What the program prints for ``option``.

        ``pytesseract`` waits for these answers without a limit, also for a program that hangs.
        Raises ``OSError`` when it cannot start and ``subprocess.SubprocessError`` when it fails
        or takes longer than ``timeout_s`` (None or 0: no limit); it is ended then.
        """
        program = self._program()
        if program is None:
            raise FileNotFoundError(errno.ENOENT, "not found on PATH", self.command)
        result = subprocess.run(
            [program, option],
            env=self._environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # version 3 answers there
            timeout=timeout_s or None,
            check=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # Windows only
        )
        return result.stdout


def find_tesseract(configured: str = "") -> Tesseract:
    """The Tesseract to use: ``configured`` (a path or a name), the bundled one, or ``PATH``.

    Whether the program exists and runs is not checked; pytesseract reports that.
    """
    if configured.strip():
        return Tesseract(configured.strip())
    bundle = current_bundle()
    if bundle is not None and bundle.tesseract is not None and bundle.tesseract.is_file():
        return Tesseract(str(bundle.tesseract), bundle.tessdata_dir)
    return Tesseract(PROGRAM)
