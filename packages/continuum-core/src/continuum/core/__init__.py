"""Continuum core: the spec, the journal, the lease, and the state store.

Everything in this package is pure logic plus SQLite. No HTTP, no Docker, no
provider knowledge -- which is what makes it the piece a Kubernetes provider or
a Postgres control plane can be built against later without rework.
"""

from .bus import EventBus, Lagged, Subscription
from .events import (
    EFFECTFUL,
    Actor,
    ActorKind,
    Event,
    EventKind,
    ReplaySafetyError,
    assert_replay_safe,
    event,
)
from .ids import device_id, event_id, instance_id, session_id, snapshot_id
from .journal import Journal
from .lease import Lease, LeaseDecision, LeaseManager, LeaseOutcome
from .lock import Lockfile, build_lock, summarize
from .secrets import SecretError, redact, resolve
from .spec import (
    API_VERSION,
    AgentSpec,
    Environment,
    EnvironmentSpec,
    Metadata,
    ModelBinding,
    Runtime,
    SpecError,
    json_schema,
)
from .state import (
    Instance,
    InstanceStatus,
    Session,
    SessionStatus,
    StateStore,
)

__version__ = "0.1.0"

__all__ = [
    "API_VERSION",
    "EFFECTFUL",
    "Actor",
    "ActorKind",
    "AgentSpec",
    "Environment",
    "EnvironmentSpec",
    "Event",
    "EventBus",
    "EventKind",
    "Instance",
    "InstanceStatus",
    "Journal",
    "Lagged",
    "Lease",
    "LeaseDecision",
    "LeaseManager",
    "LeaseOutcome",
    "Lockfile",
    "Metadata",
    "ModelBinding",
    "ReplaySafetyError",
    "Runtime",
    "SecretError",
    "Session",
    "SessionStatus",
    "SpecError",
    "StateStore",
    "Subscription",
    "__version__",
    "assert_replay_safe",
    "build_lock",
    "device_id",
    "event",
    "event_id",
    "instance_id",
    "json_schema",
    "redact",
    "resolve",
    "session_id",
    "snapshot_id",
    "summarize",
]
