#!/usr/bin/env python3
"""Daily log file sink for run-all (stdlib only, like bootstrap_helpers).

`run-all.py` used to be redirected by its caller into one ever-growing
`run-all.log` without a time on any line. `DailyFileSink` replaces that:

* every line starts with an ISO 8601 timestamp with UTC offset
  (`2026-10-19T06:38:52+02:00`);
* the file name carries the LOCAL date: `<prefix>-YYYY-MM-DD.log`. The sink
  switches to the next file on the first line after midnight, so a day is one
  file whatever DST does to the clock. Above `max_file_mb` the day continues
  in `<prefix>-YYYY-MM-DD.1.log`, `.2`, and so on;
* old files are pruned on the date in their NAME (never the mtime), only when
  the name matches the pattern above, never recursively, and never anything
  else in the directory;
* an I/O error is never fatal: one warning, the sink pauses until the next
  day change and then tries again.

The clock is injectable (`now`), so the day change, DST and retention are
testable without sleeping.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import IO

_MB = 1024 * 1024


def local_now() -> datetime:
    """Timezone-aware local time, as written in the log lines."""
    return datetime.now().astimezone()


def _stderr_warn(message: str) -> None:
    print(f"[log-sink] WARN: {message}", file=sys.stderr, flush=True)


@dataclass
class SinkConfig:
    """Where and how long run-all keeps its daily logs."""

    directory: Path
    file_prefix: str = "run-all"
    retention_days: int = 10  # today + 9 earlier days; 0 = never prune
    max_file_mb: float = 200  # per day, then a .N part; 0 = no limit


class DailyFileSink:
    """Thread-safe, line-oriented log file with a new file per local day."""

    def __init__(
        self,
        config: SinkConfig,
        now: Callable[[], datetime] = local_now,
        warn: Callable[[str], None] = _stderr_warn,
    ) -> None:
        self.config = config
        self._now = now
        self._warn = warn
        self._lock = threading.RLock()
        self._name_re = re.compile(
            rf"{re.escape(config.file_prefix)}-([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})(?:\.([0-9]+))?\.log"
        )
        self._fh: IO[bytes] | None = None  # binary append handle of the file being written
        self._date: date | None = None
        self._part = 0
        self._size = 0
        self._failed_on: date | None = None  # day of the last I/O error

    # -- public API -------------------------------------------------------

    @property
    def active(self) -> bool:
        """False while the sink is paused after an I/O error."""
        return self._failed_on is None

    @property
    def current_path(self) -> Path | None:
        """File the next line goes to (None before the first line)."""
        if self._date is None:
            return None
        return self._path_for(self._date, self._part)

    def write(self, line: str) -> bool:
        """Append ``line`` with a timestamp prefix; True when it was written.

        An embedded newline starts a new, separately stamped line. Never
        raises on I/O errors.
        """
        with self._lock:
            stamp = self._now()
            today = stamp.date()
            if self._failed_on is not None:
                if self._failed_on == today:
                    return False  # paused until the next day change
                self._failed_on = None
            try:
                if self._fh is None or today != self._date:
                    self._open_day(today)
                prefix = stamp.isoformat(timespec="seconds")
                for text in line.splitlines() or [""]:
                    payload = f"{prefix} {text}\n".encode("utf-8", "replace")
                    self._rotate_if_full(len(payload))
                    handle = self._fh
                    assert handle is not None  # opened above, kept by _rotate_if_full
                    handle.write(payload)
                    handle.flush()
                    self._size += len(payload)
            except OSError as exc:
                self._close_quietly()
                self._failed_on = today
                self._warn(
                    f"cannot write to {self.config.directory} ({exc}); "
                    "file logging is paused until the next day"
                )
                return False
            return True

    def prune(self) -> int:
        """Delete log files older than the retention; returns how many."""
        with self._lock:
            return self._prune(self._now().date())

    def close(self) -> None:
        with self._lock:
            self._close_quietly()
            self._date = None

    # -- internals --------------------------------------------------------

    def _path_for(self, day: date, part: int) -> Path:
        suffix = f".{part}" if part else ""
        return self.config.directory / f"{self.config.file_prefix}-{day.isoformat()}{suffix}.log"

    @property
    def _max_bytes(self) -> int:
        return int(self.config.max_file_mb * _MB) if self.config.max_file_mb > 0 else 0

    def _open_day(self, day: date) -> None:
        self._close_quietly()
        self.config.directory.mkdir(parents=True, exist_ok=True)
        # Continue in the newest part of this day (run-all restarted today).
        part = 0
        for entry in os.scandir(self.config.directory):
            match = self._name_re.fullmatch(entry.name)
            if match and match.group(1) == day.isoformat():
                part = max(part, int(match.group(2) or 0))
        path = self._path_for(day, part)
        size = path.stat().st_size if path.exists() else 0
        if self._max_bytes and size >= self._max_bytes:
            part += 1
            size = 0
        self._part = part
        self._size = size
        self._date = day
        # Kept open across writes; closed on a day change, rotation or close().
        self._fh = open(self._path_for(day, part), "ab")  # noqa: SIM115
        self._prune(day)

    def _rotate_if_full(self, incoming: int) -> None:
        if self._max_bytes and self._size > 0 and self._size + incoming > self._max_bytes:
            self._close_quietly()
            self._part += 1
            self._size = 0
            assert self._date is not None  # set together with the open handle
            self._fh = open(self._path_for(self._date, self._part), "ab")  # noqa: SIM115

    def _prune(self, today: date) -> int:
        if self.config.retention_days <= 0:
            return 0
        cutoff = today - timedelta(days=self.config.retention_days - 1)
        removed = 0
        warned = False
        try:
            entries = list(os.scandir(self.config.directory))
        except OSError as exc:
            self._warn(f"cannot list {self.config.directory} for pruning ({exc})")
            return 0
        for entry in entries:
            match = self._name_re.fullmatch(entry.name)
            if match is None:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date >= cutoff:
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                os.unlink(entry.path)
                removed += 1
            except OSError as exc:
                if not warned:  # e.g. an old file somebody is still tailing
                    warned = True
                    self._warn(f"cannot remove old log {entry.name} ({exc})")
        return removed

    def _close_quietly(self) -> None:
        handle, self._fh = self._fh, None
        if handle is not None:
            with contextlib.suppress(OSError):
                handle.close()
