"""The session runner: provider channel <-> journal <-> bus <-> model gateway.

One runner owns one live session. It injects the supervisor into the instance,
speaks the stdio protocol to it, turns everything it hears into journal events,
and fans those out to attached devices.

The single rule that keeps the rest of the system honest is here, in
:meth:`SessionRunner._record`: **nothing reaches a client that was not first
appended to the journal.** Sequence numbers come from the append, so a device
that reconnects saying "I have through 412" is asking about the same 412 the
runner published. Publishing anything out of band would break resume in a way
that only shows up on a flaky connection, weeks later.

Quiescing
---------
:meth:`quiesce` asks the supervisor to park at its next event boundary and waits
for it to confirm. Only then is a snapshot consistent: the agent is between
observable actions, so filesystem state plus the journal is the whole of the
session. That is what makes tier-2 migration work without capturing process
memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from continuum.core.bus import EventBus
from continuum.core.events import Actor, Event, EventKind, event
from continuum.core.journal import Journal
from continuum.core.lease import LeaseManager
from continuum.core.secrets import redact
from continuum.core.spec import Environment
from continuum.core.state import SessionStatus, StateStore
from continuum.providers.base import Channel, Handle, Provider

from .gateway import ModelGateway

log = logging.getLogger("continuum.runner")

#: Where the supervisor is dropped inside the instance. Relative, so every
#: provider resolves it against the environment's workdir.
SUPERVISOR_FILENAME = ".continuum-supervisor.py"

QUIESCE_TIMEOUT = 30.0
#: Journal payloads are replayed to phones; keep model prompts to a preview.
PREVIEW_CHARS = 2000


def supervisor_source() -> bytes:
    """The supervisor's own source, for injection into the sandbox."""
    from continuum.agent import supervisor

    return Path(supervisor.__file__).read_bytes()


class SessionRunner:
    """Drives one agent session."""

    def __init__(
        self,
        *,
        session_id: str,
        env: Environment,
        provider: Provider,
        handle: Handle,
        journal: Journal,
        bus: EventBus,
        gateway: ModelGateway,
        store: StateStore | None = None,
        secrets: dict[str, str] | None = None,
        task: str = "",
    ) -> None:
        self.session_id = session_id
        self.env = env
        self.provider = provider
        self.handle = handle
        self.journal = journal
        self.bus = bus
        self.gateway = gateway
        self.store = store
        self.secrets = secrets or {}
        self.task = task

        self.leases = LeaseManager(journal)
        self._channel: Channel | None = None
        self._pump: asyncio.Task | None = None
        self._pending_models: set[asyncio.Task] = set()
        self._quiesced = asyncio.Event()
        self._finished = asyncio.Event()
        self._started = asyncio.Event()
        self.status = SessionStatus.CREATED

    # -- journal ---------------------------------------------------------

    async def _record(
        self, kind: EventKind, *, actor: Actor | None = None, **payload: Any
    ) -> Event:
        """Append, then publish. Never one without the other, never reordered."""
        stored = self.journal.append(
            event(self.session_id, kind, actor=actor, **payload)
        )
        await self.bus.publish(stored)
        return stored

    def _clean(self, text: str) -> str:
        """Mask any secret before it reaches the journal.

        Agents echo their environment back at you more often than you would
        like, and the journal is replayed to devices.
        """
        return redact(text, self.secrets)

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Inject the supervisor, open the channel, begin pumping."""
        await self._record(
            EventKind.SESSION_CREATED,
            environment=self.env.metadata.name,
            provider=self.provider.name,
            adapter=self.env.spec.agent.adapter,
            task=self.task,
        )

        await self.provider.put_file(self.handle, SUPERVISOR_FILENAME, supervisor_source())

        argv = [
            "python3",
            SUPERVISOR_FILENAME,
            "--adapter",
            self.env.spec.agent.adapter,
            "--task",
            self.task or (self.env.spec.agent.prompt or ""),
            "--options",
            json.dumps(self.env.spec.agent.options or {}),
        ]
        self._channel = await self.provider.open_channel(self.handle, argv)
        self._pump = asyncio.create_task(self._pump_loop(), name=f"pump-{self.session_id}")
        self.status = SessionStatus.RUNNING
        self._set_status(SessionStatus.RUNNING)

    async def wait_started(self, timeout: float = 30.0) -> bool:
        """Wait for the supervisor's ``ready`` frame."""
        try:
            await asyncio.wait_for(self._started.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def wait_finished(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._finished.wait(), timeout)
            return True
        except TimeoutError:
            return False

    def _set_status(self, status: SessionStatus) -> None:
        self.status = status
        if self.store is not None:
            self.store.set_session_status(self.session_id, status)

    # -- the pump --------------------------------------------------------

    async def _pump_loop(self) -> None:
        assert self._channel is not None
        try:
            while True:
                line = await self._channel.recv()
                if line is None:
                    break
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    # Not fatal: the sandbox may print to stdout for its own
                    # reasons. Record it as a log line and keep going.
                    await self._record(EventKind.LOG, stream="stdout", message=line[:1000])
                    continue
                await self._handle_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("session %s pump failed", self.session_id)
            await self._record(EventKind.SESSION_FAILED, error=str(exc))
            self._set_status(SessionStatus.FAILED)
        finally:
            self._finished.set()

    async def _handle_frame(self, frame: dict[str, Any]) -> None:
        kind = frame.get("t")

        if kind == "ready":
            self._started.set()
            await self._record(
                EventKind.SESSION_STARTED,
                actor=Actor.agent(frame.get("adapter", "agent")),
                adapter=frame.get("adapter"),
                protocol=frame.get("protocol"),
                python=frame.get("python"),
            )

        elif kind == "event":
            payload = dict(frame.get("payload") or {})
            for field in ("text", "message"):
                if isinstance(payload.get(field), str):
                    payload[field] = self._clean(payload[field])
            try:
                event_kind = EventKind(frame.get("kind", "log"))
            except ValueError:
                event_kind = EventKind.LOG
                payload["unknown_kind"] = frame.get("kind")
            await self._record(
                event_kind,
                actor=Actor.agent(self.env.spec.agent.adapter),
                **payload,
            )
            if event_kind is EventKind.SESSION_FAILED:
                self._set_status(SessionStatus.FAILED)

        elif kind == "model":
            # Handled off the pump so a slow model does not stall the session's
            # other traffic (output, lease changes, quiesce).
            task = asyncio.create_task(self._handle_model_call(frame))
            self._pending_models.add(task)
            task.add_done_callback(self._pending_models.discard)

        elif kind == "quiesced":
            self._quiesced.set()
            await self._record(
                EventKind.SESSION_QUIESCED, at_seq=self.journal.head(self.session_id)
            )
            self._set_status(SessionStatus.QUIESCED)

        elif kind == "done":
            ok = bool(frame.get("ok", True))
            await self._record(
                EventKind.SESSION_FINISHED if ok else EventKind.SESSION_FAILED,
                actor=Actor.agent(self.env.spec.agent.adapter),
                ok=ok,
                error=frame.get("error"),
            )
            self._set_status(SessionStatus.FINISHED if ok else SessionStatus.FAILED)

        elif kind == "malformed":
            await self._record(EventKind.LOG, message="malformed frame", raw=frame.get("raw"))

    # -- model calls -----------------------------------------------------

    async def _handle_model_call(self, frame: dict[str, Any]) -> None:
        role = frame.get("role", "planner")
        messages = frame.get("messages") or []
        call_id = frame.get("id")

        last_user = next(
            (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), ""
        )
        await self._record(
            EventKind.MODEL_REQUEST,
            actor=Actor.agent(self.env.spec.agent.adapter),
            role=role,
            messages=len(messages),
            preview=self._clean(str(last_user))[:PREVIEW_CHARS],
        )

        completion = await self.gateway.complete(role, messages)

        await self._record(
            EventKind.MODEL_RESPONSE,
            role=role,
            ok=completion.ok,
            model=completion.model,
            error=completion.error,
            input_tokens=completion.input_tokens,
            output_tokens=completion.output_tokens,
            latency_ms=completion.latency_ms,
            preview=self._clean(completion.text)[:PREVIEW_CHARS],
        )

        if self._channel is not None:
            reply = {"t": "model", "id": call_id}
            reply.update(completion.to_payload())
            with contextlib.suppress(Exception):
                await self._channel.send(json.dumps(reply))

    # -- driving ---------------------------------------------------------

    async def submit_input(
        self, text: str, *, device: str, token: int | None = None
    ) -> Event:
        """Send driver input to the agent.

        Refuses unless ``device`` holds the lease. If a fencing token is given
        it must be the current one -- that is what stops a driver who was
        revoked while typing from landing input on a session someone else now
        holds.
        """
        lease = self.leases.current(self.session_id)
        if not lease.is_held_by(device):
            raise PermissionError(
                f"device {device} does not hold the driver lease"
                + (f" (held by {lease.holder})" if lease.holder else "")
            )
        if token is not None and token != lease.token:
            raise PermissionError(
                f"stale fencing token {token}; the current lease is {lease.token}"
            )

        stored = await self._record(
            EventKind.INPUT_SUBMITTED,
            actor=Actor.human(device),
            text=self._clean(text),
        )
        if self._channel is not None:
            await self._channel.send(json.dumps({"t": "input", "text": text, "device": device}))
        return stored

    # -- tier-2 continuity ------------------------------------------------

    async def quiesce(self, timeout: float = QUIESCE_TIMEOUT) -> int:
        """Park the agent at an event boundary. Returns the journal head there.

        A snapshot taken after this returns is consistent: the agent is between
        observable actions, so filesystem plus journal is the entire session.
        """
        if self._channel is None:
            return self.journal.head(self.session_id)
        self._quiesced.clear()
        await self._channel.send(json.dumps({"t": "quiesce"}))
        try:
            await asyncio.wait_for(self._quiesced.wait(), timeout)
        except TimeoutError as exc:
            raise TimeoutError(
                f"session {self.session_id} did not quiesce within {timeout}s; "
                "snapshotting now would capture a torn state"
            ) from exc
        return self.journal.head(self.session_id)

    async def resume(self) -> None:
        if self._channel is not None:
            await self._channel.send(json.dumps({"t": "resume"}))
        await self._record(EventKind.SESSION_RESUMED)
        self._set_status(SessionStatus.RUNNING)

    async def stop(self) -> None:
        """Shut the supervisor down and stop pumping. Safe to call twice."""
        if self._channel is not None:
            with contextlib.suppress(Exception):
                await self._channel.send(json.dumps({"t": "shutdown"}))
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._finished.wait(), timeout=5)
            with contextlib.suppress(Exception):
                await self._channel.close()
            self._channel = None
        if self._pump is not None:
            self._pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump
            self._pump = None
        for task in list(self._pending_models):
            task.cancel()
        self._finished.set()

    # -- introspection ---------------------------------------------------

    @property
    def head(self) -> int:
        return self.journal.head(self.session_id)

    def describe(self) -> dict[str, Any]:
        lease = self.leases.current(self.session_id)
        return {
            "session_id": self.session_id,
            "environment": self.env.metadata.name,
            "provider": self.provider.name,
            "adapter": self.env.spec.agent.adapter,
            "task": self.task,
            "status": self.status.value,
            "head": self.head,
            "driver": lease.holder if not lease.is_expired() else None,
            "lease_token": lease.token,
        }
