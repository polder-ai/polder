"""Which Tesseract reads the text in images, for every agent and service (ADR 0029).

:func:`find_tesseract` looks in this order: the path in the configuration, the program a Polder
bundle ships, ``PATH``. The bundled program comes with its own language data, which it only finds
through ``TESSDATA_PREFIX``. :meth:`Tesseract.selected` sets both for ``pytesseract``. That package
is an optional extra of the callers, so they import it and pass it in; this module does not.

The bundled program reads no compressed image format but PNG. ``pytesseract`` hands over a PIL
picture in the format it was opened from, and as PNG when it has none: convert a picture first
(``image.convert(...)`` drops the format).
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polder_sdk.bundle import current_bundle

#: The program looked up on ``PATH``.
PROGRAM = "tesseract"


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
        shell would, which breaks a Windows path with a space or a backslash. It hands
        ``os.environ`` to the program, so the variables are set there and put back after the
        block: a lasting change would reach every later child process. Not for two threads at once.
        """
        pytesseract.pytesseract.tesseract_cmd = self.command
        if self.tessdata is not None:
            variables["TESSDATA_PREFIX"] = str(self.tessdata)
        before = {name: os.environ.get(name) for name in variables}
        try:
            os.environ.update(variables)
            yield
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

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
        env = dict(os.environ)
        if self.tessdata is not None:
            env["TESSDATA_PREFIX"] = str(self.tessdata)
        result = subprocess.run(
            [self.command, option],
            env=env,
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
