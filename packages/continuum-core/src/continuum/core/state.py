"""The state store -- Continuum's answer to ``terraform.tfstate``.

It records what has actually been realised: which instances exist on which
provider, and which sessions are bound to them. Without it, ``destroy`` would
have nothing to destroy and ``ls`` nothing to list.

Two deliberate choices:

* **State is machine-local and never committed.** It lives under
  ``.continuum/`` and is gitignored. The *portable* facts live in the spec and
  the lockfile; state holds provider handles (container ids, PIDs) that mean
  nothing on another host.
* **Writes are atomic.** Every save is a write-to-temp-then-``os.replace``, so a
  crash mid-write leaves the previous state intact rather than a truncated file
  that strands running containers.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

STATE_DIR = ".continuum"
STATE_FILE = "state.json"
STATE_VERSION = 1


class InstanceStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    QUIESCED = "quiesced"
    STOPPED = "stopped"
    FAILED = "failed"


class SessionStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    #: Paused at a journal event boundary -- the safe point for a snapshot.
    QUIESCED = "quiesced"
    FINISHED = "finished"
    FAILED = "failed"


class Base(BaseModel):
    model_config = ConfigDict(extra="allow")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Instance(Base):
    """One realised environment on one provider."""

    id: str
    environment: str
    provider: str
    spec_digest: str
    status: InstanceStatus = InstanceStatus.PENDING
    #: Provider-owned opaque data (container id, pid, pod name). Only the
    #: provider that wrote it may interpret it.
    handle: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)


class Session(Base):
    """One agent task bound to an instance."""

    id: str
    instance_id: str
    environment: str
    task: str = ""
    status: SessionStatus = SessionStatus.CREATED
    adapter: str = "echo"
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)


class StateDocument(Base):
    version: int = STATE_VERSION
    instances: dict[str, Instance] = Field(default_factory=dict)
    sessions: dict[str, Session] = Field(default_factory=dict)


class StateStore:
    """Reads and writes ``.continuum/state.json``."""

    def __init__(self, root: str | Path = ".") -> None:
        self.root = Path(root)
        self.dir = self.root / STATE_DIR
        self.path = self.dir / STATE_FILE
        self._lock = threading.RLock()

    # -- io --------------------------------------------------------------

    def load(self) -> StateDocument:
        with self._lock:
            if not self.path.exists():
                return StateDocument()
            try:
                raw = json.loads(self.path.read_text())
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"{self.path} is corrupt ({exc}). Remove it to start fresh; "
                    "running instances will need cleaning up by hand."
                ) from exc
            return StateDocument.model_validate(raw)

    def save(self, doc: StateDocument) -> None:
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                doc.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False
            )
            fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".state-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as fh:
                    fh.write(payload + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise

    # -- instances -------------------------------------------------------

    def put_instance(self, instance: Instance) -> Instance:
        with self._lock:
            doc = self.load()
            instance = instance.model_copy(update={"updated_at": _now()})
            doc.instances[instance.id] = instance
            self.save(doc)
            return instance

    def get_instance(self, instance_id: str) -> Instance | None:
        return self.load().instances.get(instance_id)

    def list_instances(self, environment: str | None = None) -> list[Instance]:
        items = list(self.load().instances.values())
        if environment:
            items = [i for i in items if i.environment == environment]
        return sorted(items, key=lambda i: i.created_at)

    def find_instance(self, environment: str, provider: str) -> Instance | None:
        """The live instance for an environment on a provider, if any.

        ``apply`` uses this to be idempotent: applying twice adopts the existing
        instance rather than leaving an orphan behind.
        """
        for inst in self.list_instances(environment):
            if inst.provider == provider and inst.status in (
                InstanceStatus.RUNNING,
                InstanceStatus.PENDING,
                InstanceStatus.QUIESCED,
            ):
                return inst
        return None

    def delete_instance(self, instance_id: str) -> None:
        with self._lock:
            doc = self.load()
            doc.instances.pop(instance_id, None)
            self.save(doc)

    # -- sessions --------------------------------------------------------

    def put_session(self, session: Session) -> Session:
        with self._lock:
            doc = self.load()
            session = session.model_copy(update={"updated_at": _now()})
            doc.sessions[session.id] = session
            self.save(doc)
            return session

    def get_session(self, session_id: str) -> Session | None:
        return self.load().sessions.get(session_id)

    def list_sessions(self, environment: str | None = None) -> list[Session]:
        items = list(self.load().sessions.values())
        if environment:
            items = [s for s in items if s.environment == environment]
        return sorted(items, key=lambda s: s.created_at, reverse=True)

    def set_session_status(self, session_id: str, status: SessionStatus) -> Session | None:
        with self._lock:
            doc = self.load()
            session = doc.sessions.get(session_id)
            if session is None:
                return None
            updated = session.model_copy(update={"status": status, "updated_at": _now()})
            doc.sessions[session_id] = updated
            self.save(doc)
            return updated

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            doc = self.load()
            doc.sessions.pop(session_id, None)
            self.save(doc)

    # -- misc ------------------------------------------------------------

    @property
    def journal_path(self) -> Path:
        return self.dir / "journal.db"

    def ensure_dir(self) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir
