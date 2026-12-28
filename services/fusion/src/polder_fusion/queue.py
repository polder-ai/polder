"""How many answers the model writes at once, and how many requests may wait for it.

The inference server is shared and has a fixed number of slots. :class:`SynthesisGate` lets
``limit`` requests of this process reach it at the same time (1 by default, see
``config.answer_limit``), lets ``max_queued`` more wait in order of arrival, and refuses the rest
with :class:`GateBusyError`, so a caller hears at once that the model is busy instead of waiting
for a place it will not get (#300, #529).

Why not always as many as the server has slots: two answers at once each get slower, which only
pays when the slots were measured (#529). No slot is kept free for the document classifier or for
follow-up rewriting: ``/rewrite`` takes a free place or gives up, and the classifier waits in the
inference server's own queue. A profile that needs a spare slot sets a limit below
``llama.parallel``.

A place is held until the upstream connection is closed: the endpoints close their stream inside
:meth:`SynthesisGate.slot`, so a disconnected client's request has ended at the inference server
before the next one starts.

The gate belongs to one event loop, like the ``asyncio.Semaphore`` in it. :func:`get_gate` builds
it lazily and builds a new one when it is called from another loop.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final, Literal

DEFAULT_LIMIT: Final = 1
DEFAULT_MAX_QUEUED: Final = 8

#: Bounds of the ``Retry-After`` a refused request gets, in seconds.
MIN_RETRY_AFTER_S: Final = 5
MAX_RETRY_AFTER_S: Final = 120
#: The same before a first answer has finished: an answer takes far longer than the lower bound on
#: most computers, and a caller that returns too early is only refused again.
UNKNOWN_RETRY_AFTER_S: Final = 30
#: How many finished answers the average behind ``Retry-After`` looks back on.
_RECENT_HOLDS: Final = 20

#: Why the gate refused: too many requests wait already, or no place came free in time.
BusyReason = Literal["queue_full", "queue_timeout"]


class GateBusyError(Exception):
    """No place for this request; ``retry_after_s`` is when trying again makes sense."""

    def __init__(self, reason: BusyReason, retry_after_s: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_s = retry_after_s


class SynthesisGate:
    """At most ``limit`` holders and ``max_queued`` waiters, first come, first served.

    Used from one event loop only. Every state change happens between two ``await`` points, so
    the counters need no lock of their own.
    """

    def __init__(self, limit: int = DEFAULT_LIMIT, max_queued: int = DEFAULT_MAX_QUEUED) -> None:
        self.limit = limit
        self.max_queued = max_queued
        self.loop = _running_loop()
        self._places = asyncio.Semaphore(limit)
        self._waiting = 0
        self._held = 0
        self._holds: deque[float] = deque(maxlen=_RECENT_HOLDS)

    @property
    def waiting(self) -> int:
        """How many requests wait for a place now."""
        return self._waiting

    @property
    def in_use(self) -> bool:
        """Whether a request holds a place, so the model is working for this service now."""
        return self._held > 0

    def locked(self) -> bool:
        """Whether a request that arrives now would have to wait."""
        return self._places.locked()

    def full(self) -> bool:
        """Whether a request that arrives now would be refused."""
        return self.locked() and self._waiting >= self.max_queued

    def retry_after_s(self) -> int:
        """Seconds until the requests that wait now have probably had their turn.

        The average time recent answers held a place, times the waiting requests (at least one),
        divided by the places; :data:`UNKNOWN_RETRY_AFTER_S` until a first answer has finished.
        """
        if not self._holds:
            return UNKNOWN_RETRY_AFTER_S
        average = sum(self._holds) / len(self._holds)
        estimate = math.ceil(average * max(1, self._waiting) / self.limit)
        return min(MAX_RETRY_AFTER_S, max(MIN_RETRY_AFTER_S, estimate))

    @asynccontextmanager
    async def slot(self, timeout_s: float, *, answer: bool = True) -> AsyncGenerator[float, None]:
        """Hold a place for the body of the ``async with``; yields the seconds waited for it.

        Raises :class:`GateBusyError` at once when the queue is full, and after ``timeout_s``
        without a place. With ``timeout_s`` 0 it never waits. ``answer=False`` keeps a short call
        (a rewrite) out of the average behind ``Retry-After``; so does an exception in the body: a
        failed or abandoned request does not say how long an answer takes.

        A caller that is cancelled while it waits leaves the queue: the semaphore passes a place
        it was just given on to the next waiter.
        """
        started = time.monotonic()
        if self.locked():
            if timeout_s <= 0 or self.full():
                raise self.busy("queue_full")
            await self._wait(timeout_s)
        else:
            await self._places.acquire()  # Free, so this does not suspend.
        # No await between getting the place and this try: a cancellation cannot lose it.
        held_from = time.monotonic()
        self._held += 1
        try:
            yield held_from - started
            if answer:
                self._holds.append(time.monotonic() - held_from)
        finally:
            self._held -= 1
            self._places.release()

    async def _wait(self, timeout_s: float) -> None:
        """Wait in the queue for a place, which the caller then holds."""
        self._waiting += 1
        try:
            async with asyncio.timeout(timeout_s):
                await self._places.acquire()
        except TimeoutError:
            timed_out = True
        else:
            timed_out = False
        finally:
            self._waiting -= 1
        if timed_out:
            raise self.busy("queue_timeout")

    def busy(self, reason: BusyReason) -> GateBusyError:
        """The error for a request this gate has no place for."""
        return GateBusyError(reason, self.retry_after_s())


_limits: tuple[int, int] = (DEFAULT_LIMIT, DEFAULT_MAX_QUEUED)
_gate: SynthesisGate | None = None


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def configure(limit: int, max_queued: int) -> None:
    """Set the limits and drop the gate, so the next caller gets one with them on its own loop."""
    global _limits, _gate
    _limits = (limit, max_queued)
    _gate = None


def get_gate() -> SynthesisGate:
    """This process's gate, built on first use and again when the event loop is another one.

    A semaphore of another loop would work until two requests compete for a place, and then
    raise. Outside an event loop the gate can be inspected, not entered.
    """
    global _gate
    loop = _running_loop()
    if _gate is None or (loop is not None and _gate.loop is not loop):
        _gate = SynthesisGate(*_limits)
    return _gate


def reset_for_tests() -> None:
    """Back to the default limits, with a new gate for the next caller (a fresh event loop)."""
    configure(DEFAULT_LIMIT, DEFAULT_MAX_QUEUED)
