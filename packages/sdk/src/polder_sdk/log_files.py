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
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler

if sys.platform != "win32":
    import fcntl

#: Seconds until the next attempt after a rotation that failed. Internal timing, not
#: configuration: it only bounds how often the file is closed and opened again for nothing.
RETRY_S = 60.0
#: Added to the name of a full log file while the backups make room for it.
PENDING_SUFFIX = ".rotating"


class SharedRotatingFileHandler(RotatingFileHandler):
    """A ``RotatingFileHandler`` that keeps every line and backup when a rename fails.

    The full file first gets a temporary name (:data:`PENDING_SUFFIX`); only when that worked do
    the backups move up. When a rename fails, lines go on to the current file, which then grows
    past ``maxBytes``, and the next attempt follows after :data:`RETRY_S`. A file still under its
    temporary name (a backup was locked, or the process ended) becomes ``.1`` at the next attempt,
    before anything else is renamed. ``namer`` and ``rotator`` are not used. With ``backupCount``
    0 the file never rotates.

    One process rotates at a time (POSIX): it holds a lock on the folder, and one that finds the
    lock taken, or the file already rotated, only opens the new file. Where that lock is missing
    (Windows, some network drives) two that rotate at the very same moment can still leave a
    short backup or lose one.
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
        with self._alone() as alone:
            # Another process may have rotated since shouldRollover() looked.
            rotate = alone and not self._replaced_by_another_process()
            self._close_stream()  # Windows does not rename a file this process has open either
            if rotate:
                self._rotate()
        if not self.delay:
            self.stream = self._open()

    @contextlib.contextmanager
    def _alone(self) -> Iterator[bool]:
        """Keep other processes from rotating during the block; False when one already is.

        The lock is on the folder, because the log file itself gets another name meanwhile. It
        never waits, so a process that hangs cannot hang the others.
        """
        if sys.platform == "win32":
            yield True
        else:  # in an else, so that mypy on Windows leaves fcntl alone
            try:
                folder = os.open(os.path.dirname(self.baseFilename), os.O_RDONLY)
            except OSError:
                yield True
                return
            try:
                alone = True
                try:
                    fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    alone = False
                except OSError:
                    pass  # a file system without locks: rotate as before
                yield alone
            finally:
                with contextlib.suppress(OSError):  # not only close(): a fork may share the lock
                    fcntl.flock(folder, fcntl.LOCK_UN)
                os.close(folder)

    def _rotate(self) -> None:
        try:
            self._place_pending()
            try:
                os.rename(self.baseFilename, self.baseFilename + PENDING_SUFFIX)
            except FileNotFoundError:
                return  # another process renamed it just now, and moves the backups up itself
            self._place_pending()
        except OSError:
            self._retry_at = time.monotonic() + RETRY_S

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
