from __future__ import annotations

import asyncio

import pytest

from directory_server import outbox as outbox_module
from directory_server.outbox import BacklogBudget, Outbox


class Recipient:
    """Records messages, and reads nothing until ``reading`` is set."""

    def __init__(self, budget: BacklogBudget | None = None) -> None:
        self.received: list[bytes] = []
        self.errors: list[Exception] = []
        self.reading = asyncio.Event()
        self.failure: Exception | None = None
        self.budget = budget or BacklogBudget()
        self.outbox = Outbox(self._send, self.errors.append, self.budget)

    async def _send(self, data: bytes) -> None:
        await self.reading.wait()
        if self.failure is not None:
            raise self.failure
        self.received.append(data)

    async def read_all(self) -> list[bytes]:
        self.reading.set()
        async with asyncio.timeout(1):
            while self.outbox._writer is not None:
                await asyncio.sleep(0)
        return self.received


def _limit(monkeypatch: pytest.MonkeyPatch, *, backlog: int, turn: int = 1) -> None:
    """Limits in units of one 10-byte message."""
    unit = outbox_module._cost(b"x" * 10)
    monkeypatch.setattr(outbox_module, "_BURST_BACKLOG_BYTES", backlog * unit)
    monkeypatch.setattr(outbox_module, "_TURN_BYTES", turn * unit)


def _message(source: str, index: int) -> bytes:
    return f"{source}{index}".encode().ljust(10)


def _names(messages: list[bytes]) -> list[str]:
    return [message.decode().strip() for message in messages]


@pytest.mark.anyio
async def test_sources_take_turns_and_keep_their_own_order(monkeypatch) -> None:
    _limit(monkeypatch, backlog=100, turn=2)
    recipient = Recipient()
    for source, count in (("a", 5), ("b", 3), ("c", 1)):
        for index in range(count):
            assert recipient.outbox.enqueue(source, _message(source, index)) == 0

    assert _names(await recipient.read_all()) == [
        "a0", "a1", "b0", "b1", "c0", "a2", "a3", "b2", "a4",
    ]  # fmt: skip


@pytest.mark.anyio
async def test_message_larger_than_a_turn_is_sent_alone(monkeypatch) -> None:
    _limit(monkeypatch, backlog=100, turn=2)
    recipient = Recipient()
    large = b"L" * 1000
    recipient.outbox.enqueue("a", large)
    recipient.outbox.enqueue("a", _message("a", 1))
    recipient.outbox.enqueue("b", _message("b", 0))

    assert await recipient.read_all() == [large, _message("b", 0), _message("a", 1)]


@pytest.mark.anyio
async def test_lone_source_loses_only_what_exceeds_the_backlog(monkeypatch) -> None:
    _limit(monkeypatch, backlog=4)
    recipient = Recipient()

    dropped = [recipient.outbox.enqueue("a", _message("a", index)) for index in range(6)]

    assert dropped == [0, 0, 0, 0, 1, 1]
    assert _names(await recipient.read_all()) == ["a0", "a1", "a2", "a3"]


@pytest.mark.anyio
async def test_source_within_its_share_displaces_the_largest_one(monkeypatch) -> None:
    _limit(monkeypatch, backlog=6)
    recipient = Recipient()
    for index in range(5):
        recipient.outbox.enqueue("flood", _message("flood", index))
    recipient.outbox.enqueue("a", _message("a", 0))

    assert recipient.outbox.enqueue("b", _message("b", 0)) == 1
    assert recipient.outbox.enqueue("b", _message("b", 1)) == 1
    assert recipient.outbox.enqueue("b", _message("b", 2)) == 1
    assert recipient.outbox.enqueue("flood", _message("flood", 9)) == 1

    assert sorted(_names(await recipient.read_all())) == [
        "a0", "b0", "b1", "flood0", "flood1", "flood2",
    ]  # fmt: skip


@pytest.mark.anyio
async def test_backlog_stays_bounded_with_many_sources() -> None:
    recipient = Recipient()
    for index in range(20_000):
        recipient.outbox.enqueue(f"source{index % 3000}", b"x" * (index % 500))

    queues = recipient.outbox._queues
    held = sum(outbox_module._cost(m) for queue in queues.values() for m in queue.messages)
    assert held == recipient.budget.used <= outbox_module._BURST_BACKLOG_BYTES
    recipient.outbox.close()
    assert recipient.budget.used == 0


@pytest.mark.anyio
async def test_exhausted_budget_leaves_each_recipient_its_guaranteed_backlog(monkeypatch) -> None:
    _limit(monkeypatch, backlog=10)
    unit = outbox_module._cost(b"x" * 10)
    monkeypatch.setattr(outbox_module, "_SHARED_BACKLOG_BYTES", 8 * unit)
    monkeypatch.setattr(outbox_module, "_GUARANTEED_BACKLOG_BYTES", 4 * unit)
    budget = BacklogBudget()
    flooded, other = Recipient(budget), Recipient(budget)

    assert [flooded.outbox.enqueue("flood", _message("f", i)) for i in range(9)] == [0] * 8 + [1]
    assert [other.outbox.enqueue("a", _message("a", i)) for i in range(5)] == [0] * 4 + [1]
    # A light sender displaces one flood message instead of trimming to the new limit.
    assert flooded.outbox.enqueue("b", _message("b", 0)) == 1
    assert budget.used == 12 * unit

    assert len(await flooded.read_all()) == 8
    assert len(await other.read_all()) == 4
    assert budget.used == 0


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["sent", "failed", "closed"])
async def test_message_being_written_counts_against_the_budget(outcome: str) -> None:
    recipient = Recipient()
    recipient.outbox.enqueue("a", b"x" * 1000)
    held = recipient.budget.used
    await asyncio.sleep(0)
    assert not recipient.outbox._queues
    assert recipient.budget.used == held > 1000

    if outcome == "failed":
        recipient.failure = TimeoutError()
    elif outcome == "closed":
        recipient.outbox.close()
    await recipient.read_all()
    assert recipient.budget.used == 0


@pytest.mark.anyio
async def test_failed_send_is_reported_once_and_discards_the_backlog() -> None:
    recipient = Recipient()
    recipient.failure = TimeoutError()
    recipient.outbox.enqueue("a", b"first")
    recipient.outbox.enqueue("a", b"second")

    assert await recipient.read_all() == []
    assert recipient.errors == [recipient.failure]
    assert recipient.outbox.enqueue("a", b"third") == 0
    assert recipient.outbox._writer is None


@pytest.mark.anyio
async def test_close_stops_writing() -> None:
    recipient = Recipient()
    recipient.outbox.enqueue("a", b"first")
    await asyncio.sleep(0)
    recipient.outbox.enqueue("a", b"second")

    recipient.outbox.close()
    recipient.outbox.enqueue("a", b"third")

    assert await recipient.read_all() == []
    assert recipient.errors == []


@pytest.mark.anyio
async def test_writer_restarts_after_the_backlog_empties() -> None:
    recipient = Recipient()
    recipient.outbox.enqueue("a", b"first")
    await recipient.read_all()
    recipient.outbox.enqueue("a", b"second")

    assert await recipient.read_all() == [b"first", b"second"]


@pytest.mark.anyio
async def test_first_message_goes_ahead_of_other_sources(monkeypatch) -> None:
    _limit(monkeypatch, backlog=100)
    recipient = Recipient()
    for source in ("a", "b"):
        recipient.outbox.enqueue(source, _message(source, 0))
    recipient.outbox.enqueue("probe", _message("probe", 0), first=True)

    assert _names(await recipient.read_all()) == ["probe0", "a0", "b0"]
