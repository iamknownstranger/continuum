from datetime import timedelta

from continuum.core.events import EventKind
from continuum.core.journal import Journal
from continuum.core.lease import LeaseManager, LeaseOutcome

LAPTOP = "dev_laptop"
PHONE = "dev_phone"


def mgr(tmp_path=None):
    return LeaseManager(Journal())


def test_lease_starts_free():
    m = mgr()
    assert m.current("s1").free


def test_acquire_grants_when_free():
    m = mgr()
    decision = m.acquire("s1", LAPTOP)
    assert decision.granted
    assert m.current("s1").is_held_by(LAPTOP)


def test_second_device_is_denied_while_the_first_drives():
    m = mgr()
    m.acquire("s1", LAPTOP)
    decision = m.acquire("s1", PHONE)
    assert decision.outcome is LeaseOutcome.DENIED
    assert "dev_laptop" in decision.reason
    assert m.current("s1").is_held_by(LAPTOP)


def test_reacquire_by_the_same_device_is_fine():
    m = mgr()
    m.acquire("s1", LAPTOP)
    assert m.acquire("s1", LAPTOP).granted


def test_release_frees_the_lease_for_the_next_device():
    m = mgr()
    m.acquire("s1", LAPTOP)
    m.release("s1", LAPTOP)
    assert m.current("s1").free
    assert m.acquire("s1", PHONE).granted


def test_a_non_holder_cannot_release():
    m = mgr()
    m.acquire("s1", LAPTOP)
    decision = m.release("s1", PHONE)
    assert decision.outcome is LeaseOutcome.DENIED
    assert m.current("s1").is_held_by(LAPTOP)


def test_expired_lease_is_taken_over():
    """The laptop was closed mid-task; the phone should be able to pick it up."""
    m = LeaseManager(Journal(), ttl=timedelta(seconds=-1))  # already expired
    m.acquire("s1", LAPTOP)
    assert m.current("s1").free
    decision = m.acquire("s1", PHONE)
    assert decision.granted
    kinds = [e.kind for e in decision.events]
    assert EventKind.LEASE_EXPIRED in kinds


def test_request_records_a_pending_handoff():
    m = mgr()
    m.acquire("s1", LAPTOP)
    decision = m.request("s1", PHONE)
    assert decision.outcome is LeaseOutcome.PENDING
    assert decision.events[0].kind is EventKind.LEASE_REQUESTED
    assert decision.events[0].payload["from_device"] == LAPTOP
    # The laptop is still driving until it yields.
    assert m.current("s1").is_held_by(LAPTOP)


def test_request_on_a_free_lease_just_takes_it():
    m = mgr()
    assert m.request("s1", PHONE).granted


def test_steal_requires_confirmation():
    m = mgr()
    m.acquire("s1", LAPTOP)
    refused = m.steal("s1", PHONE)
    assert refused.outcome is LeaseOutcome.DENIED
    assert "confirm=True" in refused.reason
    assert m.current("s1").is_held_by(LAPTOP)

    taken = m.steal("s1", PHONE, confirm=True)
    assert taken.granted
    assert m.current("s1").is_held_by(PHONE)
    assert [e.kind for e in taken.events] == [
        EventKind.LEASE_REVOKED,
        EventKind.LEASE_GRANTED,
    ]


def test_fencing_token_advances_on_every_grant():
    m = mgr()
    first = m.acquire("s1", LAPTOP).lease.token
    m.release("s1", LAPTOP)
    second = m.acquire("s1", PHONE).lease.token
    assert second > first


def test_stale_token_is_rejected():
    """A revoked driver must not be able to act on a token it still holds."""
    m = mgr()
    m.acquire("s1", LAPTOP)
    stale = m.current("s1").token
    m.steal("s1", PHONE, confirm=True)

    assert not m.check_token("s1", LAPTOP, stale)
    assert m.check_token("s1", PHONE, m.current("s1").token)


def test_revoked_device_releasing_does_not_unseat_the_new_driver():
    """A late 'release' from the old holder must be ignored."""
    m = mgr()
    m.acquire("s1", LAPTOP)
    m.steal("s1", PHONE, confirm=True)
    m.release("s1", LAPTOP)  # arrives late, from a device that no longer holds
    assert m.current("s1").is_held_by(PHONE)


def test_renew_extends_only_our_own_lease():
    m = mgr()
    m.acquire("s1", LAPTOP)
    assert m.renew("s1", LAPTOP).granted
    assert m.renew("s1", PHONE).outcome is LeaseOutcome.DENIED


def test_lease_survives_a_restart_because_it_folds_from_the_journal():
    """No lease storage: rebuild a manager on the same journal and it knows."""
    journal = Journal()
    LeaseManager(journal).acquire("s1", LAPTOP)
    rebuilt = LeaseManager(journal)
    assert rebuilt.current("s1").is_held_by(LAPTOP)


def test_lease_travels_with_an_exported_journal(tmp_path):
    """Moving a session to another host must move its lease too."""
    src = Journal(tmp_path / "a.db")
    LeaseManager(src).acquire("s1", LAPTOP)
    records = src.export("s1")

    dst = Journal(tmp_path / "b.db")
    dst.import_(records)
    assert LeaseManager(dst).current("s1").is_held_by(LAPTOP)
    src.close()
    dst.close()
