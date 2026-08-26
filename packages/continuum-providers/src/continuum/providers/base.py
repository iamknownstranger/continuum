"""The provider contract -- what "runs on any infrastructure" actually means.

A provider knows how to turn an :class:`~continuum.core.spec.Environment` into
something running, and how to open a duplex byte channel to the supervisor
inside it. Nothing above this layer knows whether that is a subprocess, a
container, a pod or a microVM.

Why a channel rather than a callback URL
----------------------------------------
The supervisor talks to the control plane over a **duplex line-oriented
channel** that the *provider* supplies (subprocess pipes, ``docker exec -i``, a
Kubernetes exec stream). That choice matters: it means a sandbox never needs an
inbound route or a reachable address. It dials nothing and listens on nothing,
which is exactly what makes the same design work for a container on this laptop
and a pod on a cluster behind three firewalls.

Capabilities, not silent downgrades
-----------------------------------
Providers differ in what they can actually enforce. A subprocess cannot give you
network isolation. Rather than pretend, each provider declares
:class:`Capabilities`, and the reconciler surfaces the gap as a visible warning
on ``plan``. A security control that quietly does nothing is worse than one you
know you do not have.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from continuum.core.spec import Environment
from continuum.core.state import InstanceStatus


class ProviderError(RuntimeError):
    """A provider could not carry out an operation."""


class ProviderNotFound(ProviderError):
    """No provider is registered under that name."""


#: Opaque provider-owned data (container id, pid, pod name). Only the provider
#: that wrote a handle may interpret it.
Handle = dict[str, Any]


@dataclass(frozen=True)
class Capabilities:
    """What a provider can actually enforce or do."""

    #: Can isolate the sandbox's network per the spec's egress policy.
    network_isolation: bool = False
    #: Can enforce cpu/memory/disk limits.
    resource_limits: bool = False
    #: Implements :class:`SnapshotCapable`.
    snapshot: bool = False
    #: Filesystem is isolated from the host's.
    filesystem_isolation: bool = False
    #: Human-readable note about the isolation boundary, shown by ``plan``.
    isolation_note: str = ""


@dataclass(frozen=True)
class Resolution:
    """What a provider resolved a spec to, for the lockfile.

    ``image_digest`` is the point of the exercise: the spec says
    ``python:3.11-slim``, this says which digest that tag meant today.
    """

    image_digest: str | None = None
    tool_versions: dict[str, str] = field(default_factory=dict)
    provider_version: str = "0.1.0"
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@runtime_checkable
class Channel(Protocol):
    """A duplex, line-oriented pipe to the supervisor inside a sandbox."""

    async def send(self, line: str) -> None: ...

    async def recv(self) -> str | None:
        """Next line, or ``None`` at end of stream."""
        ...

    async def close(self) -> None: ...


class Provider(abc.ABC):
    """Base class for every substrate Continuum can run an environment on."""

    #: Registry name, matching the entry point.
    name: str = "base"
    version: str = "0.1.0"
    capabilities: Capabilities = Capabilities()

    # -- planning --------------------------------------------------------

    @abc.abstractmethod
    def resolve(self, env: Environment) -> Resolution:
        """Pin everything the spec left loose. Called by ``plan``/``apply``."""

    def preflight(self, env: Environment) -> list[str]:
        """Warnings about what this provider cannot enforce for ``env``.

        Surfaced by ``plan`` so a spec that asks for network isolation on a
        provider that has none says so out loud.
        """
        warnings: list[str] = []
        spec = env.spec
        if spec.network.egress.value == "deny" and not self.capabilities.network_isolation:
            warnings.append(
                f"provider {self.name!r} cannot enforce egress: deny -- "
                "the agent will have whatever network access this host has"
            )
        if not self.capabilities.resource_limits and (
            spec.runtime.resources.cpu or spec.runtime.resources.memory
        ):
            warnings.append(
                f"provider {self.name!r} does not enforce cpu/memory limits"
            )
        if not self.capabilities.filesystem_isolation:
            warnings.append(
                f"provider {self.name!r} does not isolate the filesystem from the host"
            )
        return warnings

    # -- lifecycle -------------------------------------------------------

    @abc.abstractmethod
    async def create(
        self,
        env: Environment,
        *,
        instance_id: str,
        secrets: dict[str, str] | None = None,
        root: Path | None = None,
    ) -> Handle:
        """Materialise the environment. Returns an opaque handle."""

    @abc.abstractmethod
    async def start(self, handle: Handle) -> None: ...

    @abc.abstractmethod
    async def stop(self, handle: Handle) -> None: ...

    @abc.abstractmethod
    async def destroy(self, handle: Handle) -> None:
        """Tear down. Must be idempotent: destroying twice is not an error."""

    @abc.abstractmethod
    async def status(self, handle: Handle) -> InstanceStatus: ...

    # -- interaction -----------------------------------------------------

    @abc.abstractmethod
    async def open_channel(self, handle: Handle, argv: list[str]) -> Channel:
        """Run ``argv`` inside the instance, wired to a duplex line channel."""

    @abc.abstractmethod
    async def exec(self, handle: Handle, argv: list[str]) -> ExecResult:
        """Run ``argv`` to completion and collect its output."""

    @abc.abstractmethod
    async def put_file(self, handle: Handle, path: str, data: bytes) -> None: ...

    @abc.abstractmethod
    async def get_file(self, handle: Handle, path: str) -> bytes: ...

    def __repr__(self) -> str:
        return f"<Provider {self.name} v{self.version}>"


@runtime_checkable
class SnapshotCapable(Protocol):
    """Tier-2 continuity: move an environment between hosts or providers.

    Deliberately shaped around an artifact on disk rather than a live stream, so
    that a future CRIU or Firecracker memory snapshot slots in behind the same
    two calls without changing anything above.
    """

    async def snapshot(self, handle: Handle, dest: Path) -> dict[str, Any]:
        """Write a restorable artifact to ``dest``; return its metadata."""
        ...

    async def restore(
        self, artifact: Path, *, instance_id: str, meta: dict[str, Any]
    ) -> Handle:
        """Rebuild an instance from an artifact written by :meth:`snapshot`."""
        ...
