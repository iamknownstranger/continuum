"""The control plane: owns journals, sessions, leases and snapshots.

Deliberately separate from the HTTP layer in :mod:`continuum.server.app`. The
CLI drives this class directly for a single-machine workflow, and the HTTP app
is a thin shell over the same methods -- so "run it all locally" and "run a
shared control plane" are the same code, not two implementations that drift.
"""

from __future__ import annotations

import json
import logging
import tarfile
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from continuum.core.bus import EventBus
from continuum.core.events import Actor, Event, EventKind, event
from continuum.core.ids import session_id as new_session_id
from continuum.core.ids import snapshot_id as new_snapshot_id
from continuum.core.journal import Journal
from continuum.core.lease import LeaseDecision, LeaseManager
from continuum.core.lock import LOCK_FILENAME, Lockfile
from continuum.core.secrets import resolve as resolve_secrets
from continuum.core.spec import Environment
from continuum.core.state import Session, SessionStatus, StateStore
from continuum.providers.base import SnapshotCapable
from continuum.providers.reconcile import apply as apply_env
from continuum.providers.registry import get_provider

from .gateway import ModelGateway
from .runner import SessionRunner

log = logging.getLogger("continuum.service")

BUNDLE_MANIFEST = "manifest.json"
BUNDLE_JOURNAL = "journal.json"
BUNDLE_SPEC = "agentenv.yaml"
BUNDLE_LOCK = LOCK_FILENAME
BUNDLE_FS = "filesystem.tar.gz"


class SessionNotFound(KeyError):
    pass


class ControlPlane:
    """Everything a Continuum deployment does, minus transport."""

    def __init__(self, root: str | Path = ".", *, journal: Journal | None = None) -> None:
        self.root = Path(root)
        self.store = StateStore(self.root)
        self.store.ensure_dir()
        self.journal = journal or Journal(self.store.journal_path)
        self.bus = EventBus()
        self.leases = LeaseManager(self.journal)
        self._runners: dict[str, SessionRunner] = {}

    # -- sessions --------------------------------------------------------

    async def create_session(
        self,
        env: Environment,
        *,
        task: str = "",
        provider: str = "local",
        session_id: str | None = None,
        start: bool = True,
    ) -> SessionRunner:
        """Realise the environment if needed, then run an agent in it."""
        instance = await apply_env(env, provider=provider, store=self.store, root=self.root)
        impl = get_provider(provider)
        secrets = resolve_secrets(env.spec.secrets, root=self.root)

        sid = session_id or new_session_id()
        self.store.put_session(
            Session(
                id=sid,
                instance_id=instance.id,
                environment=env.metadata.name,
                task=task,
                adapter=env.spec.agent.adapter,
                status=SessionStatus.CREATED,
                # Kept with the session so it can be restored on another host
                # without the original repo checkout.
                spec=env.to_yaml(),
                provider=provider,
            )
        )

        runner = SessionRunner(
            session_id=sid,
            env=env,
            provider=impl,
            handle=instance.handle,
            journal=self.journal,
            bus=self.bus,
            gateway=ModelGateway.from_environment(env, secrets),
            store=self.store,
            secrets=secrets,
            task=task,
        )
        self._runners[sid] = runner
        if start:
            await runner.start()
        return runner

    def runner(self, session_id: str) -> SessionRunner:
        runner = self._runners.get(session_id)
        if runner is None:
            raise SessionNotFound(f"session {session_id} is not running on this control plane")
        return runner

    def has_runner(self, session_id: str) -> bool:
        return session_id in self._runners

    def list_sessions(self) -> list[dict[str, Any]]:
        out = []
        for session in self.store.list_sessions():
            lease = self.leases.current(session.id)
            out.append(
                {
                    "session_id": session.id,
                    "environment": session.environment,
                    "task": session.task,
                    "adapter": session.adapter,
                    "status": session.status.value,
                    "head": self.journal.head(session.id),
                    "driver": lease.holder if not lease.is_expired() else None,
                    "live": session.id in self._runners,
                    "created_at": session.created_at,
                }
            )
        return out

    def describe(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if session is None:
            raise SessionNotFound(f"no session {session_id}")
        lease = self.leases.current(session_id)
        return {
            "session_id": session.id,
            "environment": session.environment,
            "task": session.task,
            "adapter": session.adapter,
            "status": session.status.value,
            "head": self.journal.head(session_id),
            "driver": lease.holder if not lease.is_expired() else None,
            "lease_token": lease.token,
            "live": session_id in self._runners,
        }

    async def stop_session(self, session_id: str) -> None:
        runner = self._runners.pop(session_id, None)
        if runner is not None:
            await runner.stop()

    async def shutdown(self) -> None:
        for sid in list(self._runners):
            await self.stop_session(sid)

    # -- attach ----------------------------------------------------------

    def replay(self, session_id: str, after_seq: int = 0, limit: int | None = None) -> list[Event]:
        """History for an attaching client. Observe-only, by construction."""
        return self.journal.replay(session_id, after_seq, limit, consumer_mode="observe")

    async def record_attach(self, session_id: str, device: str, *, opened: bool) -> Event:
        stored = self.journal.append(
            event(
                session_id,
                EventKind.ATTACH_OPENED if opened else EventKind.ATTACH_CLOSED,
                actor=Actor.human(device),
                device=device,
            )
        )
        await self.bus.publish(stored)
        return stored

    # -- lease -----------------------------------------------------------

    async def lease_action(
        self,
        session_id: str,
        device: str,
        action: str,
        *,
        confirm: bool = False,
        ttl_seconds: int | None = None,
    ) -> LeaseDecision:
        ttl = timedelta(seconds=ttl_seconds) if ttl_seconds else None
        if action == "acquire":
            decision = self.leases.acquire(session_id, device, ttl=ttl)
        elif action == "request":
            decision = self.leases.request(session_id, device)
        elif action == "release":
            decision = self.leases.release(session_id, device)
        elif action == "steal":
            decision = self.leases.steal(session_id, device, confirm=confirm, ttl=ttl)
        elif action == "renew":
            decision = self.leases.renew(session_id, device, ttl=ttl)
        else:
            raise ValueError(f"unknown lease action {action!r}")

        # Lease changes are journal events, so every attached device sees the
        # handoff happen rather than discovering it on its next write.
        await self.bus.publish_many(decision.events)
        return decision

    async def submit_input(
        self, session_id: str, text: str, *, device: str, token: int | None = None
    ) -> Event:
        return await self.runner(session_id).submit_input(text, device=device, token=token)

    # -- tier-2 continuity ------------------------------------------------

    async def snapshot(self, session_id: str, dest: str | Path) -> dict[str, Any]:
        """Quiesce, then write a portable session bundle.

        The bundle is the whole session: spec, lockfile, journal (with sequence
        numbers preserved) and the provider's filesystem artifact. Restoring it
        elsewhere gives a session a client can attach to at the same sequence it
        left off.
        """
        runner = self.runner(session_id)
        provider = runner.provider
        if not isinstance(provider, SnapshotCapable):
            raise NotImplementedError(
                f"provider {provider.name!r} cannot snapshot; tier-1 attach still works"
            )

        at_seq = await runner.quiesce()
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        snap_id = new_snapshot_id()

        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            fs_meta = await provider.snapshot(runner.handle, staging / BUNDLE_FS)

            (staging / BUNDLE_JOURNAL).write_text(
                json.dumps(self.journal.export(session_id), indent=0)
            )
            (staging / BUNDLE_SPEC).write_text(runner.env.to_yaml())
            lock_path = self.root / LOCK_FILENAME
            if lock_path.exists():
                (staging / BUNDLE_LOCK).write_text(lock_path.read_text())

            manifest = {
                "snapshot_id": snap_id,
                "session_id": session_id,
                "environment": runner.env.metadata.name,
                "provider": provider.name,
                "adapter": runner.env.spec.agent.adapter,
                "task": runner.task,
                "at_seq": at_seq,
                "spec_digest": runner.env.digest(),
                "filesystem": fs_meta,
            }
            (staging / BUNDLE_MANIFEST).write_text(json.dumps(manifest, indent=2))

            with tarfile.open(dest, "w:gz") as tar:
                for item in sorted(staging.iterdir()):
                    tar.add(item, arcname=item.name)

        await runner._record(
            EventKind.SNAPSHOT_CREATED,
            snapshot_id=snap_id,
            at_seq=at_seq,
            path=str(dest),
            bytes=dest.stat().st_size,
        )
        await runner.resume()
        return manifest

    async def restore(
        self, bundle: str | Path, *, provider: str | None = None, start: bool = True
    ) -> SessionRunner:
        """Rebuild a session from a bundle written by :meth:`snapshot`.

        Sequence numbers are imported unchanged, so a client that was at 412
        before the move is still at 412 after it and its next attach asks for
        the right tail.
        """
        bundle = Path(bundle)
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            with tarfile.open(bundle, "r:gz") as tar:
                _safe_extract_bundle(tar, staging)

            manifest = json.loads((staging / BUNDLE_MANIFEST).read_text())
            env = Environment.from_yaml((staging / BUNDLE_SPEC).read_text())
            target = provider or manifest["provider"]
            impl = get_provider(target)
            if not isinstance(impl, SnapshotCapable):
                raise NotImplementedError(f"provider {target!r} cannot restore snapshots")

            self.journal.import_(json.loads((staging / BUNDLE_JOURNAL).read_text()))

            from continuum.core.ids import instance_id as new_instance_id

            iid = new_instance_id()
            handle = await impl.restore(
                staging / BUNDLE_FS, instance_id=iid, meta=manifest.get("filesystem", {})
            )
            await impl.start(handle)

        from continuum.core.state import Instance, InstanceStatus

        self.store.put_instance(
            Instance(
                id=iid,
                environment=env.metadata.name,
                provider=target,
                spec_digest=manifest["spec_digest"],
                status=InstanceStatus.RUNNING,
                handle=handle,
            )
        )

        sid = manifest["session_id"]
        self.store.put_session(
            Session(
                id=sid,
                instance_id=iid,
                environment=env.metadata.name,
                task=manifest.get("task", ""),
                adapter=manifest.get("adapter", env.spec.agent.adapter),
                status=SessionStatus.CREATED,
                spec=env.to_yaml(),
                provider=target,
            )
        )

        secrets = resolve_secrets(env.spec.secrets, root=self.root)
        runner = SessionRunner(
            session_id=sid,
            env=env,
            provider=impl,
            handle=handle,
            journal=self.journal,
            bus=self.bus,
            gateway=ModelGateway.from_environment(env, secrets),
            store=self.store,
            secrets=secrets,
            task=manifest.get("task", ""),
        )
        self._runners[sid] = runner
        if start:
            await runner.start()
        await runner._record(
            EventKind.SNAPSHOT_RESTORED,
            snapshot_id=manifest["snapshot_id"],
            from_provider=manifest["provider"],
            to_provider=target,
            at_seq=manifest["at_seq"],
        )
        return runner

    async def move(self, session_id: str, *, to_provider: str) -> SessionRunner:
        """Snapshot a live session and bring it up on another provider."""
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / f"{session_id}.continuum-bundle"
            await self.snapshot(session_id, bundle)
            await self.stop_session(session_id)
            return await self.restore(bundle, provider=to_provider)

    # -- misc ------------------------------------------------------------

    def lockfile(self) -> Lockfile | None:
        path = self.root / LOCK_FILENAME
        return Lockfile.load(path) if path.exists() else None


def _safe_extract_bundle(tar: tarfile.TarFile, dest: Path) -> None:
    """Extract a bundle, refusing anything that escapes ``dest``.

    A bundle may have arrived from another machine or another person, so it is
    untrusted input.
    """
    dest = dest.resolve()
    for member in tar.getmembers():
        if member.issym() or member.islnk():
            raise ValueError(f"bundle contains a link entry {member.name!r}")
        target = (dest / member.name).resolve()
        if target != dest and dest not in target.parents:
            raise ValueError(f"bundle entry {member.name!r} escapes the destination")
    tar.extractall(dest)  # noqa: S202 - every member validated above
