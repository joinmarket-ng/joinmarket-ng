"""
Per-recipient queue that keeps a slow reader from delaying anyone else.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

# Enough for hundreds of makers answering one orderbook request at once.
_BURST_BACKLOG_BYTES = 1024 * 1024
# Once all backlogs together exceed the shared budget, each recipient is held to the
# guaranteed size, so filling every slot with stalled peers cannot exhaust memory.
_SHARED_BACKLOG_BYTES = 512 * 1024 * 1024
_GUARANTEED_BACKLOG_BYTES = 128 * 1024
# Charged on top of each message so tiny ones cannot hold far more memory than counted.
_MESSAGE_OVERHEAD_BYTES = 128
# A source sends up to this much per turn, or one message if that is larger, so
# small messages are not held back one by one behind another source's large ones.
_TURN_BYTES = 16 * 1024


def _cost(data: bytes) -> int:
    return len(data) + _MESSAGE_OVERHEAD_BYTES


@dataclass(slots=True)
class _SourceQueue:
    messages: list[bytes] = field(default_factory=list)
    cost: int = 0


@dataclass(slots=True)
class BacklogBudget:
    """Total held by all outboxes that share it, including turns being written."""

    used: int = 0

    @property
    def outbox_limit(self) -> int:
        if self.used < _SHARED_BACKLOG_BYTES:
            return _BURST_BACKLOG_BYTES
        return _GUARANTEED_BACKLOG_BYTES


class Outbox:
    """Messages waiting for one connection, queued by the peer they come from.

    Sources take turns and each keeps its own order. When the backlog is full, only
    sources holding more than an equal share of it lose messages, so a flooder cannot
    crowd out the others.
    """

    def __init__(
        self,
        send: Callable[[bytes], Awaitable[None]],
        on_failed: Callable[[Exception], None],
        budget: BacklogBudget,
    ) -> None:
        self._send = send
        self._on_failed = on_failed
        self._budget = budget
        self._queues: OrderedDict[str, _SourceQueue] = OrderedDict()
        self._cost = 0
        self._writer: asyncio.Task[None] | None = None
        self._closed = False

    def enqueue(self, source: str, data: bytes, *, first: bool = False) -> int:
        """Queue a message without waiting and return how many had to be dropped for it.

        The dropped message may be this one or messages of a source using more room.
        ``first`` gives the source the next turn.
        """
        if self._closed:
            return 0
        cost = _cost(data)
        queue = self._queues.get(source)
        dropped = 0
        limit = self._budget.outbox_limit
        if self._cost + cost > limit:
            sources = len(self._queues) + (queue is None)
            source_cost = cost + (queue.cost if queue else 0)
            if source_cost > limit // sources:
                return 1
            # This source is within its share, so another one must be above it. If the
            # limit just shrank, only make room for this message; the rest drains.
            allowed = max(limit, self._cost)
            while self._cost + cost > allowed:
                self._drop_newest_of_largest_source()
                dropped += 1

        if queue is None:
            queue = self._queues[source] = _SourceQueue()
        queue.messages.append(data)
        self._charge(queue, cost)
        if first:
            self._queues.move_to_end(source, last=False)
        if self._writer is None:
            self._writer = asyncio.create_task(self._write())
        return dropped

    def close(self) -> None:
        """Discard the backlog and stop writing."""
        self._closed = True
        self._queues.clear()
        self._budget.used -= self._cost
        self._cost = 0
        if self._writer is not None:
            self._writer.cancel()

    def _charge(self, queue: _SourceQueue, cost: int) -> None:
        queue.cost += cost
        self._cost += cost
        self._budget.used += cost

    def _drop_newest_of_largest_source(self) -> None:
        source, queue = max(self._queues.items(), key=lambda item: item[1].cost)
        self._charge(queue, -_cost(queue.messages.pop()))
        if not queue.messages:
            del self._queues[source]

    def _take_turn(self) -> tuple[list[bytes], int]:
        """Remove the next turn, leaving its cost charged to the budget until written."""
        source, queue = self._queues.popitem(last=False)
        count = 0
        cost = 0
        for data in queue.messages:
            if count and cost + _cost(data) > _TURN_BYTES:
                break
            count += 1
            cost += _cost(data)
        turn = queue.messages[:count]
        del queue.messages[:count]
        queue.cost -= cost
        self._cost -= cost
        if queue.messages:
            self._queues[source] = queue
        return turn, cost

    async def _write(self) -> None:
        try:
            while self._queues:
                turn, cost = self._take_turn()
                try:
                    for data in turn:
                        await self._send(data)
                finally:
                    self._budget.used -= cost
        except Exception as e:
            self._writer = None
            self.close()
            self._on_failed(e)
        finally:
            self._writer = None
