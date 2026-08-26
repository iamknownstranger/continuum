"""``plan`` / ``apply`` / ``destroy`` -- the Terraform loop for agent environments.

The shape is borrowed on purpose: compute a plan, show it, then converge to it.
The differences are where agent environments genuinely differ from cloud
resources:

* **Apply adopts, it does not duplicate.** Applying an unchanged spec twice
  leaves one instance, because an agent environment is expensive to rebuild and
  usually has a session attached to it.
* **A plan reports what the provider *cannot* do.** Provider capabilities vary
  far more than cloud APIs do -- one substrate enforces network isolation and
  the next cannot -- so warnings are part of the plan output, not a footnote.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from continuum.core.ids import instance_id as new_instance_id
from continuum.core.lock import LOCK_FILENAME, Lockfile, build_lock
from continuum.core.secrets import resolve as resolve_secrets
from continuum.core.spec import Environment
from continuum.core.state import Instance, InstanceStatus, StateStore

from .base import Provider
from .registry import get_provider


class Action(str, Enum):
    CREATE = "create"
    #: Spec unchanged and the instance is live -- nothing to do.
    NOOP = "noop"
    #: Spec changed under a running instance; it must be rebuilt.
    REPLACE = "replace"
    DESTROY = "destroy"


@dataclass
class Plan:
    action: Action
    environment: str
    provider: str
    lock: Lockfile
    instance: Instance | None = None
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def changes(self) -> bool:
        return self.action is not Action.NOOP

    def summary(self) -> str:
        head = f"{self.action.value}: {self.environment} on {self.provider}"
        lines = [head]
        lines += [f"  reason: {r}" for r in self.reasons]
        lines += [f"  warning: {w}" for w in self.warnings]
        return "\n".join(lines)


def plan(
    env: Environment,
    *,
    provider: str = "local",
    store: StateStore | None = None,
    root: Path | None = None,
) -> Plan:
    """Work out what applying ``env`` on ``provider`` would do."""
    root = Path(root or ".")
    store = store or StateStore(root)
    impl = get_provider(provider)

    resolution = impl.resolve(env)
    lock = build_lock(
        env,
        provider,
        image_digest=resolution.image_digest,
        tool_versions=resolution.tool_versions,
        provider_version=resolution.provider_version,
    )

    existing = store.find_instance(env.metadata.name, provider)
    reasons: list[str] = []

    if existing is None:
        action = Action.CREATE
        reasons.append("no instance exists for this environment on this provider")
    elif existing.spec_digest != env.digest():
        action = Action.REPLACE
        reasons.append("the spec changed since this instance was created")
    else:
        action = Action.NOOP
        reasons.append(f"instance {existing.id} already matches the spec")

    lock_path = root / LOCK_FILENAME
    if lock_path.exists():
        previous = Lockfile.load(lock_path)
        reasons.extend(previous.drift(env, provider))

    return Plan(
        action=action,
        environment=env.metadata.name,
        provider=provider,
        lock=lock,
        instance=existing,
        reasons=reasons,
        warnings=list(resolution.warnings),
    )


async def apply(
    env: Environment,
    *,
    provider: str = "local",
    store: StateStore | None = None,
    root: Path | None = None,
    write_lock: bool = True,
) -> Instance:
    """Converge to the spec and return the live instance.

    Idempotent: a ``NOOP`` plan returns the existing instance untouched.
    """
    root = Path(root or ".")
    store = store or StateStore(root)
    impl = get_provider(provider)
    pending = plan(env, provider=provider, store=store, root=root)

    if pending.action is Action.NOOP and pending.instance is not None:
        if write_lock:
            pending.lock.write(root / LOCK_FILENAME)
        return pending.instance

    if pending.action is Action.REPLACE and pending.instance is not None:
        await _destroy_instance(impl, store, pending.instance)

    # Secrets are resolved here, as late as possible, and handed straight to the
    # provider. They are not in the spec, not in the lock and never journaled.
    secrets = resolve_secrets(env.spec.secrets, root=root)

    iid = new_instance_id()
    handle = await impl.create(env, instance_id=iid, secrets=secrets, root=root / ".continuum")
    await impl.start(handle)

    instance = store.put_instance(
        Instance(
            id=iid,
            environment=env.metadata.name,
            provider=provider,
            spec_digest=env.digest(),
            status=InstanceStatus.RUNNING,
            handle=handle,
        )
    )
    if write_lock:
        pending.lock.write(root / LOCK_FILENAME)
    return instance


async def destroy(
    env_name: str,
    *,
    provider: str = "local",
    store: StateStore | None = None,
    root: Path | None = None,
) -> list[str]:
    """Tear down every instance of ``env_name`` on ``provider``."""
    root = Path(root or ".")
    store = store or StateStore(root)
    impl = get_provider(provider)

    destroyed: list[str] = []
    for instance in store.list_instances(env_name):
        if instance.provider != provider:
            continue
        await _destroy_instance(impl, store, instance)
        destroyed.append(instance.id)
    return destroyed


async def _destroy_instance(impl: Provider, store: StateStore, instance: Instance) -> None:
    """Always drop the state entry, even if the provider call fails.

    A provider erroring on an already-deleted container must not strand the
    record forever -- that would make ``destroy`` permanently un-runnable.
    """
    try:
        await impl.destroy(instance.handle)
    finally:
        store.delete_instance(instance.id)
