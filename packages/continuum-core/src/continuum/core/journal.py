"""The append-only session journal.

Storage is SQLite in WAL mode: good enough for a laptop control plane, and
correct across the several processes that legitimately append to one session
(the control plane, the in-sandbox supervisor, the CLI). The same interface is
what a Postgres-backed shared control plane would implement later.

Two properties everything else depends on:

* **``seq`` is monotonic and gap-free per session.** That is what lets a client
  say "I have through 412, send me the rest" and be certain it missed nothing.
  Sequences are assigned inside an ``IMMEDIATE`` transaction so two concurrent
  appenders cannot both claim the same number.
* **Appends are idempotent on ``event.id``.** A supervisor that retries after a
  dropped connection re-sends the same event id and gets the original sequence
  back rather than a duplicate entry.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .events import Actor, ActorKind, Event, EventKind, assert_replay_safe

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    session_id  TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    id          TEXT    NOT NULL UNIQUE,
    ts          TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    actor_kind  TEXT    NOT NULL,
    actor_id    TEXT    NOT NULL,
    payload     TEXT    NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE INDEX IF NOT EXISTS events_by_session ON events (session_id, seq);
CREATE INDEX IF NOT EXISTS events_by_kind ON events (session_id, kind);
"""


class Journal:
    """Durable, append-only event log keyed by session."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False plus an explicit lock: the control plane
        # appends from request handlers on several threads.
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)

    # -- writing ---------------------------------------------------------

    @contextmanager
    def _immediate(self) -> Iterator[sqlite3.Connection]:
        """A write transaction that takes the lock up front.

        ``BEGIN IMMEDIATE`` (rather than SQLite's default deferred begin) is
        what stops two appenders from reading the same ``MAX(seq)`` and then
        both trying to write it.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def append(self, event: Event) -> Event:
        """Append ``event`` and return it with its assigned ``seq``.

        Re-appending an event with an id already on the log is a no-op that
        returns the originally stored event, so a retrying writer is safe.
        """
        with self._immediate() as conn:
            existing = conn.execute(
                "SELECT * FROM events WHERE id = ?", (event.id,)
            ).fetchone()
            if existing is not None:
                return _row_to_event(existing)

            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM events WHERE session_id = ?",
                (event.session_id,),
            ).fetchone()
            seq = int(row["head"]) + 1
            stored = event.with_seq(seq)
            conn.execute(
                "INSERT INTO events (session_id, seq, id, ts, kind, actor_kind, actor_id, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    stored.session_id,
                    stored.seq,
                    stored.id,
                    stored.ts.isoformat(),
                    stored.kind.value,
                    stored.actor.kind.value,
                    stored.actor.id,
                    json.dumps(stored.payload, separators=(",", ":")),
                ),
            )
            return stored

    def append_many(self, events: list[Event]) -> list[Event]:
        return [self.append(e) for e in events]

    # -- reading ---------------------------------------------------------

    def head(self, session_id: str) -> int:
        """Highest assigned sequence for a session; ``0`` if it has no events."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return int(row["head"])

    def replay(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int | None = None,
        *,
        consumer_mode: str = "observe",
    ) -> list[Event]:
        """Return events with ``seq > after_seq``, oldest first.

        ``consumer_mode`` exists to make the replay-safety invariant impossible
        to violate by accident: replayed history may only be handed to an
        observing consumer, never to one that executes. See
        :mod:`continuum.core.events`.
        """
        assert_replay_safe(consumer_mode)  # type: ignore[arg-type]
        sql = "SELECT * FROM events WHERE session_id = ? AND seq > ? ORDER BY seq ASC"
        params: tuple = (session_id, after_seq)
        if limit is not None:
            sql += " LIMIT ?"
            params += (limit,)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]

    def get(self, session_id: str, seq: int) -> Event | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE session_id = ? AND seq = ?", (session_id, seq)
            ).fetchone()
        return _row_to_event(row) if row else None

    def last_of_kind(self, session_id: str, kind: EventKind) -> Event | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE session_id = ? AND kind = ?"
                " ORDER BY seq DESC LIMIT 1",
                (session_id, kind.value),
            ).fetchone()
        return _row_to_event(row) if row else None

    def sessions(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id, MAX(seq) AS head FROM events"
                " GROUP BY session_id ORDER BY session_id DESC"
            ).fetchall()
        return [r["session_id"] for r in rows]

    def count(self, session_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE session_id = ?", (session_id,)
            ).fetchone()
        return int(row["n"])

    # -- portability -----------------------------------------------------

    def export(self, session_id: str) -> list[dict]:
        """Serialise a session's whole log, for a snapshot bundle."""
        return [
            e.model_dump(mode="json")
            for e in self.replay(session_id, 0, consumer_mode="observe")
        ]

    def import_(self, records: list[dict]) -> int:
        """Restore an exported log verbatim, preserving sequence numbers.

        Used when a session bundle lands on a new host. Sequences are kept as-is
        rather than reassigned so that a client holding ``last_seq=412`` from
        before the move still means the same thing after it.
        """
        n = 0
        with self._immediate() as conn:
            for rec in records:
                ev = Event.model_validate(rec)
                conn.execute(
                    "INSERT OR IGNORE INTO events"
                    " (session_id, seq, id, ts, kind, actor_kind, actor_id, payload)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ev.session_id,
                        ev.seq,
                        ev.id,
                        ev.ts.isoformat(),
                        ev.kind.value,
                        ev.actor.kind.value,
                        ev.actor.id,
                        json.dumps(ev.payload, separators=(",", ":")),
                    ),
                )
                n += 1
        return n

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Journal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        seq=int(row["seq"]),
        session_id=row["session_id"],
        ts=datetime.fromisoformat(row["ts"]),
        kind=EventKind(row["kind"]),
        actor=Actor(kind=ActorKind(row["actor_kind"]), id=row["actor_id"]),
        payload=json.loads(row["payload"]),
    )
