"""The session event schema.

Everything observable about a session is an event on an append-only, per-session
journal: model calls, tool calls, human input, lease changes, lifecycle
transitions. Attaching a device is nothing more than replaying this log from a
sequence number and then following the tail, which is why resume-on-another-
device, reconnect-after-a-dropped-connection and multi-device read-along all
come from one mechanism.

The load-bearing invariant
--------------------------
**Replay reconstructs observation. It never re-executes.**

A ``tool.requested`` event is a *record that the agent asked for a tool*, not an
instruction to run one; a ``tool.result`` is a record of what came back. When a
phone attaches to a two-hour-old session and replays five hundred events, none
of them may cause a ``git push`` to happen a second time. :data:`EFFECTFUL`
names the kinds that describe side effects that already happened, and
:func:`assert_replay_safe` is the guard that the replay path runs over every
batch it emits. Adding a new effectful kind without adding it to that set is the
easiest way to break this, so the set is checked exhaustively in the tests.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .ids import event_id


class EventKind(str, Enum):
    """Every kind of thing that can appear on a session journal."""

    # Session lifecycle.
    SESSION_CREATED = "session.created"
    SESSION_STARTED = "session.started"
    SESSION_QUIESCED = "session.quiesced"
    SESSION_RESUMED = "session.resumed"
    SESSION_FINISHED = "session.finished"
    SESSION_FAILED = "session.failed"

    # Driver lease. Exactly one attachment may drive the agent at a time.
    LEASE_REQUESTED = "lease.requested"
    LEASE_GRANTED = "lease.granted"
    LEASE_RELEASED = "lease.released"
    LEASE_REVOKED = "lease.revoked"
    LEASE_EXPIRED = "lease.expired"

    # Attachments coming and going.
    ATTACH_OPENED = "attach.opened"
    ATTACH_CLOSED = "attach.closed"

    # Human -> agent.
    INPUT_SUBMITTED = "input.submitted"

    # Agent -> human.
    AGENT_MESSAGE = "agent.message"
    AGENT_THINKING = "agent.thinking"

    # Model gateway.
    MODEL_REQUEST = "model.request"
    MODEL_RESPONSE = "model.response"

    # Tools.
    TOOL_REQUESTED = "tool.requested"
    TOOL_APPROVED = "tool.approved"
    TOOL_DENIED = "tool.denied"
    TOOL_RESULT = "tool.result"

    # Portability.
    SNAPSHOT_CREATED = "snapshot.created"
    SNAPSHOT_RESTORED = "snapshot.restored"

    LOG = "log"


#: Kinds that record a side effect which has *already happened* outside the
#: journal. Replaying one must never cause the effect again. See the module
#: docstring.
EFFECTFUL: frozenset[EventKind] = frozenset(
    {
        EventKind.MODEL_REQUEST,
        EventKind.MODEL_RESPONSE,
        EventKind.TOOL_REQUESTED,
        EventKind.TOOL_APPROVED,
        EventKind.TOOL_DENIED,
        EventKind.TOOL_RESULT,
        EventKind.SNAPSHOT_CREATED,
        EventKind.SNAPSHOT_RESTORED,
    }
)


class ActorKind(str, Enum):
    AGENT = "agent"
    HUMAN = "human"
    SYSTEM = "system"


class Actor(BaseModel):
    """Who caused an event."""

    model_config = ConfigDict(frozen=True)

    kind: ActorKind
    #: Device id for ``HUMAN``, adapter name for ``AGENT``, component name for
    #: ``SYSTEM``.
    id: str = "-"

    @classmethod
    def system(cls, component: str = "control-plane") -> Actor:
        return cls(kind=ActorKind.SYSTEM, id=component)

    @classmethod
    def agent(cls, adapter: str = "agent") -> Actor:
        return cls(kind=ActorKind.AGENT, id=adapter)

    @classmethod
    def human(cls, device: str) -> Actor:
        return cls(kind=ActorKind.HUMAN, id=device)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Event(BaseModel):
    """One entry on a session journal.

    ``seq`` is assigned by the journal on append and is ``0`` on an event that
    has not been appended yet. It is monotonic and gap-free within a session,
    which is what lets a client say "I have up to 412, send me the rest".
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=event_id)
    seq: int = 0
    session_id: str
    ts: datetime = Field(default_factory=_utcnow)
    kind: EventKind
    actor: Actor = Field(default_factory=Actor.system)
    payload: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_effectful(self) -> bool:
        return self.kind in EFFECTFUL

    def with_seq(self, seq: int) -> Event:
        return self.model_copy(update={"seq": seq})


class ReplaySafetyError(RuntimeError):
    """Raised when something tries to execute replayed history."""


def assert_replay_safe(consumer_mode: Literal["observe", "execute"]) -> None:
    """Guard the replay path.

    Replay emits history to observers only. If a caller ever wires replayed
    events into an executing consumer -- a supervisor's dispatch loop, a tool
    runner -- this raises rather than letting the session re-run its own past.
    """
    if consumer_mode != "observe":
        raise ReplaySafetyError(
            "replayed events may only be delivered to an observing consumer; "
            f"got consumer_mode={consumer_mode!r}. Replay reconstructs "
            "observation, it never re-executes side effects."
        )


def event(
    session_id: str,
    kind: EventKind,
    *,
    actor: Actor | None = None,
    **payload: Any,
) -> Event:
    """Convenience constructor: ``event(sid, EventKind.LOG, message="hi")``."""
    return Event(
        session_id=session_id,
        kind=kind,
        actor=actor or Actor.system(),
        payload=payload,
    )
