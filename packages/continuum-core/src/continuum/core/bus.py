"""In-process fan-out of live events to attached clients.

The journal is the durable record; this is the "and now follow the tail" half of
attaching. Subscribers get a bounded queue per session.

**Slow subscribers are dropped, not buffered.** A phone on a bad train
connection must not grow an unbounded queue in the control plane. When a
subscriber's queue fills, its subscription is marked lagging and closed; the
client notices, reconnects, and replays from the last sequence it actually saw.
The recovery path is the ordinary attach path, so there is no separate
catch-up mechanism to get wrong.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from .events import Event

DEFAULT_QUEUE_SIZE = 512


class Lagged(RuntimeError):
    """A subscriber fell too far behind and was dropped.

    Carries the last sequence the subscriber definitely received, so the client
    can re-attach from exactly there.
    """

    def __init__(self, last_seq: int) -> None:
        super().__init__(
            f"subscriber fell behind after seq={last_seq}; reattach with last_seq={last_seq}"
        )
        self.last_seq = last_seq


# eq=False keeps identity hashing, so a Subscription can live in the bus's set;
# two subscriptions are never "equal" even with identical fields.
@dataclass(eq=False)
class Subscription:
    session_id: str
    queue: asyncio.Queue[Event] = field(default_factory=lambda: asyncio.Queue(DEFAULT_QUEUE_SIZE))
    last_seq: int = 0
    lagging: bool = False
    closed: bool = False

    async def get(self) -> Event:
        """Next event, or :class:`Lagged` once a dropped subscriber runs dry.

        A lagging subscriber still drains what it did receive before raising:
        ``last_seq`` has to be the last sequence actually *delivered*, or the
        client would re-attach from the wrong point and skip events.
        """
        if self.lagging and self.queue.empty():
            raise Lagged(self.last_seq)
        ev = await self.queue.get()
        self.last_seq = max(self.last_seq, ev.seq)
        return ev


class EventBus:
    """Session-scoped publish/subscribe."""

    def __init__(self, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._subs: dict[str, set[Subscription]] = {}
        self._queue_size = queue_size
        self._lock = asyncio.Lock()

    async def publish(self, event: Event) -> None:
        """Fan ``event`` out to everyone watching its session."""
        async with self._lock:
            subs = list(self._subs.get(event.session_id, ()))
        for sub in subs:
            if sub.closed:
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                # See the module docstring: drop, don't buffer.
                sub.lagging = True

    async def publish_many(self, events: list[Event]) -> None:
        for ev in events:
            await self.publish(ev)

    async def subscribe(self, session_id: str, *, from_seq: int = 0) -> Subscription:
        sub = Subscription(
            session_id=session_id,
            queue=asyncio.Queue(self._queue_size),
            last_seq=from_seq,
        )
        async with self._lock:
            self._subs.setdefault(session_id, set()).add(sub)
        return sub

    async def unsubscribe(self, sub: Subscription) -> None:
        sub.closed = True
        async with self._lock:
            group = self._subs.get(sub.session_id)
            if group is not None:
                group.discard(sub)
                if not group:
                    self._subs.pop(sub.session_id, None)

    @contextlib.asynccontextmanager
    async def listen(self, session_id: str, *, from_seq: int = 0) -> AsyncIterator[Subscription]:
        sub = await self.subscribe(session_id, from_seq=from_seq)
        try:
            yield sub
        finally:
            await self.unsubscribe(sub)

    async def stream(self, session_id: str, *, from_seq: int = 0) -> AsyncIterator[Event]:
        """Yield live events until the caller stops iterating or we lag."""
        async with self.listen(session_id, from_seq=from_seq) as sub:
            while True:
                yield await sub.get()

    def subscriber_count(self, session_id: str) -> int:
        return len(self._subs.get(session_id, ()))
