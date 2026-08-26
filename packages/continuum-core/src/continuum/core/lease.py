"""The driver lease: exactly one attachment may drive an agent at a time.

Without this, a laptop and a phone attached to the same session would both be
typing at the agent, interleaving instructions into one conversation. So a
session has one *driver* and any number of *observers*, and handing off between
devices is a lease transfer.

Lease state is not stored anywhere. It is a **fold over the session's own
journal** -- the ``lease.*`` events are the source of truth. That falls out
nicely: the lease survives a control-plane restart, and it survives a session
being snapshotted and restored on another host, because moving the journal moves
the lease with it.

Every grant carries a **fencing token** (the sequence number of the granting
event, so it is monotonic for free). A driver that was paused mid-request,
revoked, and then tries to submit input is rejected on a stale token rather than
silently acting on a session it no longer holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from .events import Actor, Event, EventKind, event
from .journal import Journal

DEFAULT_TTL = timedelta(minutes=5)


class LeaseOutcome(str, Enum):
    GRANTED = "granted"
    DENIED = "denied"
    #: The request was recorded; the current holder may yield.
    PENDING = "pending"


@dataclass(frozen=True)
class Lease:
    """Who is driving, until when, under which fencing token."""

    session_id: str
    holder: str | None = None
    token: int = 0
    expires_at: datetime | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.holder is None or self.expires_at is None:
            return True
        return (now or _now()) >= self.expires_at

    def is_held_by(self, device: str, now: datetime | None = None) -> bool:
        return self.holder == device and not self.is_expired(now)

    @property
    def free(self) -> bool:
        return self.holder is None or self.is_expired()


@dataclass(frozen=True)
class LeaseDecision:
    outcome: LeaseOutcome
    lease: Lease
    events: list[Event]
    reason: str = ""

    @property
    def granted(self) -> bool:
        return self.outcome is LeaseOutcome.GRANTED


def _now() -> datetime:
    return datetime.now(UTC)


def fold(journal: Journal, session_id: str) -> Lease:
    """Reconstruct the current lease by replaying ``lease.*`` events."""
    lease = Lease(session_id=session_id)
    for ev in journal.replay(session_id, 0, consumer_mode="observe"):
        lease = apply_event(lease, ev)
    return lease


def apply_event(lease: Lease, ev: Event) -> Lease:
    """The transition function. Pure, so it is trivially testable."""
    if ev.kind is EventKind.LEASE_GRANTED:
        expires = ev.payload.get("expires_at")
        return Lease(
            session_id=lease.session_id,
            holder=ev.payload.get("device"),
            token=ev.seq,
            expires_at=datetime.fromisoformat(expires) if expires else None,
        )
    # Only the holder losing the lease clears it; a stale release from a device
    # that was already revoked must not unseat the new driver.
    losing = (EventKind.LEASE_RELEASED, EventKind.LEASE_REVOKED, EventKind.LEASE_EXPIRED)
    if ev.kind in losing and ev.payload.get("device") == lease.holder:
        return Lease(session_id=lease.session_id, holder=None, token=lease.token)
    return lease


class LeaseManager:
    """Lease operations, each of which appends to the journal."""

    def __init__(self, journal: Journal, ttl: timedelta = DEFAULT_TTL) -> None:
        self.journal = journal
        self.ttl = ttl

    def current(self, session_id: str) -> Lease:
        return fold(self.journal, session_id)

    def acquire(
        self, session_id: str, device: str, *, ttl: timedelta | None = None
    ) -> LeaseDecision:
        """Take the lease if it is free, expired, or already ours.

        Held by someone else and still live -> ``DENIED``; the caller's next
        move is :meth:`request` (polite) or :meth:`steal` (with confirmation).
        """
        lease = self.current(session_id)
        now = _now()

        if lease.holder is not None and lease.holder != device and not lease.is_expired(now):
            return LeaseDecision(
                LeaseOutcome.DENIED,
                lease,
                [],
                reason=f"session is being driven by {lease.holder}",
            )

        events: list[Event] = []
        if lease.holder is not None and lease.holder != device and lease.is_expired(now):
            events.append(
                self.journal.append(
                    event(
                        session_id,
                        EventKind.LEASE_EXPIRED,
                        actor=Actor.system(),
                        device=lease.holder,
                    )
                )
            )
        granted = self._grant(session_id, device, ttl or self.ttl)
        events.append(granted)
        return LeaseDecision(LeaseOutcome.GRANTED, self.current(session_id), events)

    def request(self, session_id: str, device: str) -> LeaseDecision:
        """Ask the current driver to hand over.

        Recorded as an event so the holder's UI can prompt. This is the
        courteous path behind "Continue on this device?".
        """
        lease = self.current(session_id)
        if lease.free or lease.holder == device:
            return self.acquire(session_id, device)
        ev = self.journal.append(
            event(
                session_id,
                EventKind.LEASE_REQUESTED,
                actor=Actor.human(device),
                device=device,
                from_device=lease.holder,
            )
        )
        return LeaseDecision(
            LeaseOutcome.PENDING, lease, [ev], reason=f"asked {lease.holder} to yield"
        )

    def release(self, session_id: str, device: str) -> LeaseDecision:
        lease = self.current(session_id)
        if lease.holder != device:
            return LeaseDecision(
                LeaseOutcome.DENIED, lease, [], reason="not the current holder"
            )
        ev = self.journal.append(
            event(
                session_id,
                EventKind.LEASE_RELEASED,
                actor=Actor.human(device),
                device=device,
            )
        )
        return LeaseDecision(LeaseOutcome.GRANTED, self.current(session_id), [ev])

    def steal(
        self, session_id: str, device: str, *, confirm: bool = False, ttl: timedelta | None = None
    ) -> LeaseDecision:
        """Forcibly take the lease from a live holder.

        Requires ``confirm=True``. The unconfirmed call is a deliberate
        speed bump: the holder may be a colleague mid-sentence, and this is the
        one lease operation that can lose someone's work.
        """
        lease = self.current(session_id)
        if lease.free or lease.holder == device:
            return self.acquire(session_id, device, ttl=ttl)
        if not confirm:
            return LeaseDecision(
                LeaseOutcome.DENIED,
                lease,
                [],
                reason=f"{lease.holder} is actively driving; pass confirm=True to take over",
            )
        revoked = self.journal.append(
            event(
                session_id,
                EventKind.LEASE_REVOKED,
                actor=Actor.human(device),
                device=lease.holder,
                by=device,
            )
        )
        granted = self._grant(session_id, device, ttl or self.ttl)
        return LeaseDecision(LeaseOutcome.GRANTED, self.current(session_id), [revoked, granted])

    def renew(self, session_id: str, device: str, *, ttl: timedelta | None = None) -> LeaseDecision:
        """Extend our own lease. A driver heartbeats this while attached."""
        lease = self.current(session_id)
        if not lease.is_held_by(device):
            return LeaseDecision(
                LeaseOutcome.DENIED, lease, [], reason="lease not held or already expired"
            )
        ev = self._grant(session_id, device, ttl or self.ttl)
        return LeaseDecision(LeaseOutcome.GRANTED, self.current(session_id), [ev])

    def check_token(self, session_id: str, device: str, token: int) -> bool:
        """Validate a fencing token before accepting a write from ``device``."""
        lease = self.current(session_id)
        return lease.is_held_by(device) and lease.token == token

    def _grant(self, session_id: str, device: str, ttl: timedelta) -> Event:
        expires = _now() + ttl
        return self.journal.append(
            event(
                session_id,
                EventKind.LEASE_GRANTED,
                actor=Actor.system(),
                device=device,
                expires_at=expires.isoformat(),
                ttl_seconds=int(ttl.total_seconds()),
            )
        )
