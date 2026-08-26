"""The continuity acceptance test.

This is the test the project exists to pass. If it goes red, the product claim
is false, whatever else is green.

The scenario is the one from the pitch, in order:

1. Start a task on your work machine.
2. Close the laptop. **The agent keeps working.**
3. Open your phone and attach. You see the whole session, replayed.
4. Take over. The laptop stops being the driver.
5. Carry on from the phone; the agent acts on what you send.

It is written against :class:`ControlPlane` rather than HTTP so the failure
points at the mechanism rather than the transport; ``test_attach_ws.py`` covers
the same ground over real WebSockets.
"""

from __future__ import annotations

import pytest
from continuum.core.events import EventKind
from continuum.core.state import SessionStatus

from .conftest import settle

pytestmark = pytest.mark.slow

LAPTOP = "dev_laptop"
PHONE = "dev_phone"


def texts(events) -> list[str]:
    return [e.payload.get("text", "") for e in events if e.kind is EventKind.AGENT_MESSAGE]


@pytest.fixture()
async def session(control, env):
    runner = await control.create_session(env, task="ship the thing", provider="local")
    assert await runner.wait_started(timeout=30)
    await settle()
    try:
        yield runner
    finally:
        await control.shutdown()


# -- the scenario --------------------------------------------------------


async def test_agent_starts_working_immediately(control, session):
    said = texts(control.replay(session.session_id))
    assert "working on: ship the thing" in said
    assert "ready for input" in said


async def test_the_agent_survives_its_driver_disconnecting(control, session):
    """Step 2: close the laptop. This is the whole point of the design.

    The agent runs where it was provisioned; a device is only ever an
    attachment. Nothing about a client going away touches the session.
    """
    control.leases.acquire(session.session_id, LAPTOP)
    await control.submit_input(session.session_id, "from the laptop", device=LAPTOP)
    await settle()

    await control.record_attach(session.session_id, LAPTOP, opened=False)
    await settle(0.2)

    assert session.status is SessionStatus.RUNNING
    await control.submit_input(session.session_id, "still there?", device=LAPTOP)
    await settle()
    assert "echo: still there?" in texts(control.replay(session.session_id))


async def test_a_new_device_replays_the_entire_session(control, session):
    """Step 3: the phone attaches from zero and learns everything that happened."""
    control.leases.acquire(session.session_id, LAPTOP)
    await control.submit_input(session.session_id, "work done on the laptop", device=LAPTOP)
    await settle()

    replayed = control.replay(session.session_id, after_seq=0)
    assert replayed[0].kind is EventKind.SESSION_CREATED
    assert "echo: work done on the laptop" in texts(replayed)
    assert [e.seq for e in replayed] == list(range(1, len(replayed) + 1)), "gapless"


async def test_handoff_transfers_the_driver_lease(control, session):
    """Step 4: taking over demotes the previous driver."""
    control.leases.acquire(session.session_id, LAPTOP)
    assert control.leases.current(session.session_id).is_held_by(LAPTOP)

    decision = await control.lease_action(session.session_id, PHONE, "steal", confirm=True)
    assert decision.granted
    assert control.leases.current(session.session_id).is_held_by(PHONE)
    assert not control.leases.current(session.session_id).is_held_by(LAPTOP)


async def test_the_phone_can_drive_after_taking_over(control, session):
    """Step 5: the agent acts on input from the new device."""
    control.leases.acquire(session.session_id, LAPTOP)
    await control.lease_action(session.session_id, PHONE, "steal", confirm=True)

    await control.submit_input(session.session_id, "continuing on the phone", device=PHONE)
    await settle()
    assert "echo: continuing on the phone" in texts(control.replay(session.session_id))


async def test_the_demoted_device_can_no_longer_drive(control, session):
    """The laptop waking up must not interleave into the phone's conversation."""
    control.leases.acquire(session.session_id, LAPTOP)
    await control.lease_action(session.session_id, PHONE, "steal", confirm=True)

    with pytest.raises(PermissionError, match="does not hold the driver lease"):
        await control.submit_input(session.session_id, "laptop barging in", device=LAPTOP)


async def test_a_stale_fencing_token_is_refused(control, session):
    """A driver paused mid-request, revoked, then resuming must not land input."""
    control.leases.acquire(session.session_id, LAPTOP)
    stale = control.leases.current(session.session_id).token
    await control.lease_action(session.session_id, PHONE, "steal", confirm=True)
    await control.lease_action(session.session_id, LAPTOP, "steal", confirm=True)

    with pytest.raises(PermissionError, match="stale fencing token"):
        await control.submit_input(
            session.session_id, "using an old token", device=LAPTOP, token=stale
        )


# -- properties the scenario depends on ----------------------------------


async def drain(sub, *, quiet_for: float = 0.5, limit: int = 50) -> list:
    """Collect published events until the stream goes quiet.

    Waiting for a fixed count would hang the moment the agent emitted one
    event fewer than expected, so read until nothing more arrives.
    """
    import asyncio

    seen = []
    while len(seen) < limit:
        try:
            seen.append(await asyncio.wait_for(sub.get(), timeout=quiet_for))
        except TimeoutError:
            break
    return seen


async def test_live_subscribers_see_events_as_they_happen(control, session):
    """An attached device gets the tail without polling."""
    control.leases.acquire(session.session_id, LAPTOP)
    async with control.bus.listen(session.session_id) as sub:
        await control.submit_input(session.session_id, "live", device=LAPTOP)
        seen = await drain(sub)

    assert any(e.kind is EventKind.INPUT_SUBMITTED for e in seen)
    assert any(
        e.kind is EventKind.AGENT_MESSAGE and e.payload.get("text") == "echo: live"
        for e in seen
    )


async def test_every_published_event_was_journaled_first(control, session):
    """The invariant resume depends on: no event reaches a client out of band.

    If anything were published without being appended, its sequence number
    would be meaningless and a reconnecting client would silently skip it.
    """
    control.leases.acquire(session.session_id, LAPTOP)
    async with control.bus.listen(session.session_id) as sub:
        await control.submit_input(session.session_id, "check", device=LAPTOP)
        published = await drain(sub)

    assert published, "nothing was published at all"
    journal = {e.seq: e.id for e in control.replay(session.session_id)}
    for stored in published:
        assert stored.seq in journal, f"seq {stored.seq} was published but never journaled"
        assert journal[stored.seq] == stored.id


async def test_replay_never_reaches_an_executing_consumer(control, session):
    """Replay reconstructs observation; it must never re-run a tool call."""
    from continuum.core.events import ReplaySafetyError

    with pytest.raises(ReplaySafetyError):
        control.journal.replay(session.session_id, 0, consumer_mode="execute")


async def test_lease_survives_a_control_plane_restart(control, session, tmp_path):
    """Lease state is folded from the journal, so it is not lost on restart."""
    from continuum.server.service import ControlPlane

    control.leases.acquire(session.session_id, LAPTOP)
    reborn = ControlPlane(tmp_path)
    assert reborn.leases.current(session.session_id).is_held_by(LAPTOP)


async def test_session_appears_in_listings_with_its_driver(control, session):
    control.leases.acquire(session.session_id, LAPTOP)
    row = next(s for s in control.list_sessions() if s["session_id"] == session.session_id)
    assert row["driver"] == LAPTOP
    assert row["live"] is True
    assert row["head"] > 0
