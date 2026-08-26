import threading

import pytest
from continuum.core.events import (
    EFFECTFUL,
    Actor,
    Event,
    EventKind,
    ReplaySafetyError,
    event,
)
from continuum.core.journal import Journal


@pytest.fixture()
def journal(tmp_path):
    with Journal(tmp_path / "journal.db") as j:
        yield j


def test_sequences_are_monotonic_and_gap_free(journal):
    for i in range(20):
        journal.append(event("s1", EventKind.LOG, message=str(i)))
    seqs = [e.seq for e in journal.replay("s1")]
    assert seqs == list(range(1, 21))


def test_sequences_are_per_session(journal):
    journal.append(event("s1", EventKind.LOG))
    journal.append(event("s2", EventKind.LOG))
    journal.append(event("s1", EventKind.LOG))
    assert [e.seq for e in journal.replay("s1")] == [1, 2]
    assert [e.seq for e in journal.replay("s2")] == [1]


def test_append_is_idempotent_on_event_id(journal):
    """A supervisor retrying after a dropped connection must not duplicate."""
    ev = event("s1", EventKind.AGENT_MESSAGE, text="hello")
    first = journal.append(ev)
    second = journal.append(ev)
    assert first.seq == second.seq == 1
    assert journal.count("s1") == 1


def test_replay_from_a_sequence_returns_only_the_tail(journal):
    for i in range(10):
        journal.append(event("s1", EventKind.LOG, i=i))
    tail = journal.replay("s1", after_seq=7)
    assert [e.seq for e in tail] == [8, 9, 10]


def test_replay_refuses_an_executing_consumer():
    """The load-bearing invariant: replay reconstructs, it never re-executes."""
    j = Journal()
    j.append(event("s1", EventKind.TOOL_REQUESTED, tool="bash", args="git push"))
    with pytest.raises(ReplaySafetyError, match="never re-execute"):
        j.replay("s1", consumer_mode="execute")


def test_every_effectful_kind_is_declared():
    """Guards against adding a side-effecting kind and forgetting EFFECTFUL.

    If this fails, decide deliberately whether the new kind records a side
    effect that already happened -- and if it does, add it to EFFECTFUL.
    """
    expected = {
        EventKind.MODEL_REQUEST,
        EventKind.MODEL_RESPONSE,
        EventKind.TOOL_REQUESTED,
        EventKind.TOOL_APPROVED,
        EventKind.TOOL_DENIED,
        EventKind.TOOL_RESULT,
        EventKind.SNAPSHOT_CREATED,
        EventKind.SNAPSHOT_RESTORED,
    }
    assert expected == EFFECTFUL
    for kind in EFFECTFUL:
        assert Event(session_id="s", kind=kind).is_effectful


def test_head_and_count(journal):
    assert journal.head("nope") == 0
    journal.append(event("s1", EventKind.LOG))
    journal.append(event("s1", EventKind.LOG))
    assert journal.head("s1") == 2
    assert journal.count("s1") == 2


def test_concurrent_appends_do_not_collide(tmp_path):
    """BEGIN IMMEDIATE is what stops two writers claiming the same seq."""
    j = Journal(tmp_path / "j.db")
    errors: list[BaseException] = []

    def writer(n: int) -> None:
        try:
            for i in range(25):
                j.append(event("s1", EventKind.LOG, writer=n, i=i))
        except BaseException as exc:  # pragma: no cover - only on failure
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    seqs = [e.seq for e in j.replay("s1")]
    assert seqs == list(range(1, 101)), "sequences must be unique, ordered and gap-free"
    j.close()


def test_payload_and_actor_survive_a_round_trip(journal):
    stored = journal.append(
        event(
            "s1",
            EventKind.INPUT_SUBMITTED,
            actor=Actor.human("dev_phone"),
            text="carry on",
            nested={"a": [1, 2, {"b": None}]},
        )
    )
    loaded = journal.get("s1", stored.seq)
    assert loaded is not None
    assert loaded.actor == Actor.human("dev_phone")
    assert loaded.payload == {"text": "carry on", "nested": {"a": [1, 2, {"b": None}]}}
    assert loaded.kind is EventKind.INPUT_SUBMITTED


def test_export_import_preserves_sequence_numbers(tmp_path):
    """A client holding last_seq=412 must still mean 412 after a move."""
    src = Journal(tmp_path / "a.db")
    for i in range(5):
        src.append(event("s1", EventKind.LOG, i=i))
    records = src.export("s1")

    dst = Journal(tmp_path / "b.db")
    dst.import_(records)

    assert [e.seq for e in dst.replay("s1")] == [1, 2, 3, 4, 5]
    assert dst.replay("s1") == src.replay("s1")
    src.close()
    dst.close()


def test_import_is_idempotent(tmp_path):
    src = Journal(tmp_path / "a.db")
    src.append(event("s1", EventKind.LOG))
    records = src.export("s1")
    dst = Journal(tmp_path / "b.db")
    dst.import_(records)
    dst.import_(records)
    assert dst.count("s1") == 1


def test_last_of_kind(journal):
    journal.append(event("s1", EventKind.LOG))
    journal.append(event("s1", EventKind.AGENT_MESSAGE, text="one"))
    journal.append(event("s1", EventKind.LOG))
    journal.append(event("s1", EventKind.AGENT_MESSAGE, text="two"))
    last = journal.last_of_kind("s1", EventKind.AGENT_MESSAGE)
    assert last is not None and last.payload["text"] == "two"
