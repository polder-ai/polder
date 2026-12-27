"""A rotating log file that several processes may have open (issue #525).

An agent's server and its pipeline or index rebuild write to the same log file. Windows refuses to
rename a file that another process has open, and :class:`logging.handlers.RotatingFileHandler`
then prints a traceback for every line and writes none of them.
:class:`SharedRotatingFileHandler` keeps writing to the current file and tries again later.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

#: Seconds until the next attempt after a rotation that failed. Internal timing, not
#: configuration: it only bounds how often the file is closed and opened again for nothing.
RETRY_S = 60.0
#: Added to the name of a full log file while the backups make room for it.
PENDING_SUFFIX = ".rotating"


class SharedRotatingFileHandler(RotatingFileHandler):
    """A ``RotatingFileHandler`` that loses no line and no backup when a rename fails.

    The full file first gets a temporary name (:data:`PENDING_SUFFIX`); only when that worked do
    the backups move up. When a rename fails, lines go on to the current file, which then grows
    past ``maxBytes``, and the next attempt follows after :data:`RETRY_S`. A file still under its
    temporary name (a backup was locked, or the process ended) becomes ``.1`` at the next attempt,
    before anything else is renamed. ``namer`` and ``rotator`` are not used. With ``backupCount``
    0 the file never rotates.
    """

    #: ``time.monotonic()`` before which no rotation is tried.
    _retry_at = float("-inf")

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self._replaced_by_another_process():
            self._close_stream()  # the next write opens the new file
        if self.backupCount <= 0 or time.monotonic() < self._retry_at:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:
        self._close_stream()  # Windows does not rename a file this process has open either
        try:
            self._place_pending()
            os.rename(self.baseFilename, self.baseFilename + PENDING_SUFFIX)
            self._place_pending()
        except OSError:
            self._retry_at = time.monotonic() + RETRY_S
        if not self.delay:
            self.stream = self._open()

    def _close_stream(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None

    def _replaced_by_another_process(self) -> bool:
        """True when another process rotated the file this one still has open (POSIX).

        Lines written to the old file would be lost once it is the oldest backup and dropped, so
        this is checked for every line, as ``logging.handlers.WatchedFileHandler`` does. Windows
        cannot rename the file while this process has it open.
        """
        if sys.platform == "win32" or not self.stream:
            return False
        with contextlib.suppress(OSError):
            ours = os.fstat(self.stream.fileno())
            try:
                return not os.path.samestat(ours, os.stat(self.baseFilename))
            except FileNotFoundError:
                return True
        return False

    def _place_pending(self) -> None:
        """Make the file under the temporary name backup ``.1``; nothing to do without one.

        Backups move up only as far as the first free number, so an attempt that stopped halfway
        is finished by the next one without dropping another backup.
        """
        pending = self.baseFilename + PENDING_SUFFIX
        if not os.path.exists(pending):
            return
        numbers = range(1, self.backupCount + 1)
        free = next((n for n in numbers if not os.path.exists(self._backup(n))), self.backupCount)
        for number in range(free - 1, 0, -1):
            os.replace(self._backup(number), self._backup(number + 1))
        os.replace(pending, self._backup(1))

    def _backup(self, number: int) -> str:
        return f"{self.baseFilename}.{number}"
