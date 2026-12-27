"""The gate that bounds how many answers run and how many requests wait (#300, #529)."""

from __future__ import annotations

import asyncio

import pytest

from polder_fusion import queue as queue_mod
from polder_fusion.queue import GateBusyError, SynthesisGate


async def _settle() -> None:
    """Let every task run until it waits for something that is not ready."""
    for _ in range(5):
        await asyncio.sleep(0)


class _Holder:
    """A task that holds a place until ``leave`` is set, and records when it got one."""

    def __init__(self, gate: SynthesisGate, name: str, order: list[str]) -> None:
        self.leave = asyncio.Event()
        self.task = asyncio.create_task(self._run(gate, name, order))

    async def _run(self, gate: SynthesisGate, name: str, order: list[str]) -> None:
        async with gate.slot(10):
            order.append(name)
            await self.leave.wait()


@pytest.mark.parametrize("limit", [1, 2])
def test_limit_holders_run_and_the_rest_wait_in_order(limit: int) -> None:
    async def scenario() -> None:
        gate = SynthesisGate(limit, max_queued=8)
        order: list[str] = []
        holders = [_Holder(gate, name, order) for name in "abcd"]
        await _settle()
        assert order == list("abcd"[:limit])
        assert gate.locked()
        assert gate.waiting == 4 - limit
        for holder in holders:
            holder.leave.set()
            await holder.task
        assert order == list("abcd")
        assert (gate.locked(), gate.waiting) == (False, 0)

    asyncio.run(scenario())


def test_a_full_queue_refuses_at_once() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=1)
        order: list[str] = []
        holders = [_Holder(gate, "a", order)]
        await _settle()
        assert not gate.full()  # Busy, but one may still wait.
        holders.append(_Holder(gate, "b", order))
        await _settle()
        assert gate.full()
        with pytest.raises(GateBusyError) as excinfo:
            async with gate.slot(10):
                pytest.fail("got a place")
        assert excinfo.value.reason == "queue_full"
        assert gate.waiting == 1
        for holder in holders:
            holder.leave.set()
            await holder.task
        assert not gate.locked()

    asyncio.run(scenario())


def test_a_queue_of_zero_lets_nobody_wait() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=0)
        assert not gate.full()
        async with gate.slot(10):
            with pytest.raises(GateBusyError):
                async with gate.slot(10):
                    pytest.fail("got a place")
        async with gate.slot(10):
            pass

    asyncio.run(scenario())


def test_a_wait_ends_at_its_timeout_and_leaves_the_queue() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=8)
        async with gate.slot(10):
            with pytest.raises(GateBusyError) as excinfo:
                async with gate.slot(0.02):
                    pytest.fail("got a place")
            assert excinfo.value.reason == "queue_timeout"
            assert gate.waiting == 0
        assert not gate.locked()
        async with gate.slot(0):
            assert gate.locked()

    asyncio.run(scenario())


def test_timeout_zero_never_waits() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=8)
        async with gate.slot(0):
            with pytest.raises(GateBusyError):
                async with gate.slot(0):
                    pytest.fail("got a place")

    asyncio.run(scenario())


def test_a_cancelled_waiter_leaves_the_queue() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=8)
        order: list[str] = []
        a, b, c = (_Holder(gate, name, order) for name in "abc")
        await _settle()
        b.task.cancel()
        await asyncio.gather(b.task, return_exceptions=True)
        assert gate.waiting == 1
        a.leave.set()
        await _settle()
        assert order == ["a", "c"]
        c.leave.set()
        await c.task
        assert (gate.locked(), gate.waiting) == (False, 0)

    asyncio.run(scenario())


def test_a_waiter_cancelled_as_it_gets_the_place_passes_it_on() -> None:
    """The place was handed over, but the waiter is cancelled before it runs again."""

    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=8)
        order: list[str] = []
        b: _Holder | None = None
        async with gate.slot(10):
            b = _Holder(gate, "b", order)
            c = _Holder(gate, "c", order)
            await _settle()
            assert gate.waiting == 2
        b.task.cancel()  # No await since the release: b has the place and does not know it.
        await asyncio.gather(b.task, return_exceptions=True)
        assert b.task.cancelled()
        await _settle()
        assert order == ["c"]
        c.leave.set()
        await c.task
        assert (gate.locked(), gate.waiting) == (False, 0)

    asyncio.run(scenario())


def test_an_error_or_a_cancellation_of_the_holder_frees_the_place() -> None:
    async def scenario() -> None:
        gate = SynthesisGate(1, max_queued=8)
        with pytest.raises(ValueError, match="boom"):
            async with gate.slot(1):
                raise ValueError("boom")
        holder = _Holder(gate, "a", [])
        await _settle()
        holder.task.cancel()
        await asyncio.gather(holder.task, return_exceptions=True)
        assert not gate.locked()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("holds", "waiting", "limit", "expected"),
    [
        ([], 8, 1, 30),  # Nothing measured yet.
        ([20.0, 40.0], 3, 1, 90),
        ([20.0, 40.0], 3, 2, 45),
        ([30.0], 0, 1, 30),  # Nobody waits (a queue of 0): one answer still has to end.
        ([0.5], 1, 1, 5),
        ([100.0], 8, 1, 120),
    ],
)
def test_retry_after_follows_recent_answers(
    holds: list[float], waiting: int, limit: int, expected: int
) -> None:
    gate = SynthesisGate(limit, max_queued=8)
    gate._holds.extend(holds)
    gate._waiting = waiting
    assert gate.retry_after_s() == expected


def test_a_rewrite_does_not_count_as_an_answer() -> None:
    async def scenario() -> None:
        gate = SynthesisGate()
        async with gate.slot(0, answer=False):
            pass
        assert not gate._holds
        async with gate.slot(0):
            pass
        assert len(gate._holds) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [ConnectionError, asyncio.CancelledError])
def test_a_request_that_failed_does_not_count_as_an_answer(error: type[BaseException]) -> None:
    """17 instant failures would otherwise bring an estimate of 90 seconds down to 14."""

    async def scenario() -> None:
        gate = SynthesisGate()
        gate._holds.extend([90.0] * 3)
        for _ in range(17):
            with pytest.raises(error):
                async with gate.slot(1):
                    raise error
        assert (gate.retry_after_s(), gate.locked()) == (90, False)

    asyncio.run(scenario())


def test_every_event_loop_gets_its_own_gate_with_the_same_limits() -> None:
    """A semaphore that waited in one loop raises in the next one, but only under contention."""

    async def contend() -> SynthesisGate:
        gate = queue_mod.get_gate()
        assert queue_mod.get_gate() is gate
        order: list[str] = []
        holders = [_Holder(queue_mod.get_gate(), name, order) for name in "abc"]
        await _settle()
        assert order == ["a", "b"]
        for holder in holders:
            holder.leave.set()
            await holder.task
        assert order == ["a", "b", "c"]
        return gate

    queue_mod.configure(2, 4)
    try:
        first, second = asyncio.run(contend()), asyncio.run(contend())
        assert first is not second
        assert (second.limit, second.max_queued) == (2, 4)
        assert queue_mod.get_gate() is second  # Outside a loop: to look at, not a new one.
    finally:
        queue_mod.reset_for_tests()
