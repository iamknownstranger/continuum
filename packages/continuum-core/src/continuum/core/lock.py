"""``continuum.lock`` -- what ``apply`` actually resolved.

The spec says ``python:3.11-slim``; the lockfile says which *digest* that tag
pointed at on the day you ran it. That difference is the whole reason a session
can move between machines and come back the same. A spec alone is a wish; the
spec plus this file is a reproducible environment.

The file is committed to git alongside the spec. Rendering is canonical (sorted
keys, fixed separators) so that re-resolving an unchanged spec produces a
byte-identical file and shows no diff -- a property the tests assert directly,
because a lockfile that churns is a lockfile people delete.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .spec import Environment

LOCK_VERSION = 1
LOCK_FILENAME = "continuum.lock"


class Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResolvedImage(Base):
    #: As written in the spec, e.g. ``python:3.11-slim``.
    ref: str
    #: What it resolved to, e.g. ``sha256:...``. ``None`` for providers with no
    #: image concept (``local``).
    digest: str | None = None


class ResolvedTool(Base):
    name: str
    command: list[str] = Field(default_factory=list)
    url: str | None = None
    version: str | None = None


class ResolvedModel(Base):
    role: str
    provider: str
    model: str
    base_url: str | None = None


class Lockfile(Base):
    """The resolved form of one environment."""

    lock_version: int = LOCK_VERSION
    environment: str
    #: Digest of the spec these resolutions were computed from. If the spec
    #: changes, this stops matching and ``plan`` reports the lock as stale.
    spec_digest: str
    provider: str
    provider_version: str = "0.1.0"
    continuum_version: str = "0.1.0"
    image: ResolvedImage | None = None
    tools: list[ResolvedTool] = Field(default_factory=list)
    models: list[ResolvedModel] = Field(default_factory=list)
    resolved_at: str = ""

    # -- rendering -------------------------------------------------------

    def canonical_json(self) -> str:
        """Stable bytes. ``resolved_at`` is excluded: a timestamp would make
        every re-resolve a diff, which defeats the point of a lockfile."""
        data = self.model_dump(mode="json", exclude_none=True)
        data.pop("resolved_at", None)
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.canonical_json().encode()).hexdigest()

    def render(self) -> str:
        """The on-disk form: pretty JSON with sorted keys, trailing newline."""
        data = self.model_dump(mode="json", exclude_none=True)
        return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"

    def write(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render())
        return path

    @classmethod
    def load(cls, path: str | Path) -> Lockfile:
        return cls.model_validate(json.loads(Path(path).read_text()))

    # -- staleness -------------------------------------------------------

    def matches(self, env: Environment, provider: str) -> bool:
        """Is this lock still the right answer for ``env`` on ``provider``?"""
        return self.spec_digest == env.digest() and self.provider == provider

    def drift(self, env: Environment, provider: str) -> list[str]:
        """Human-readable reasons this lock no longer matches."""
        reasons = []
        if self.environment != env.metadata.name:
            reasons.append(f"environment renamed: {self.environment} -> {env.metadata.name}")
        if self.spec_digest != env.digest():
            reasons.append("spec changed since the lock was written")
        if self.provider != provider:
            reasons.append(f"provider changed: {self.provider} -> {provider}")
        return reasons


def build_lock(
    env: Environment,
    provider: str,
    *,
    image_digest: str | None = None,
    tool_versions: dict[str, str] | None = None,
    provider_version: str = "0.1.0",
) -> Lockfile:
    """Assemble a lockfile from a spec plus whatever the provider resolved."""
    tool_versions = tool_versions or {}
    return Lockfile(
        environment=env.metadata.name,
        spec_digest=env.digest(),
        provider=provider,
        provider_version=provider_version,
        image=ResolvedImage(ref=env.spec.runtime.image, digest=image_digest),
        tools=[
            ResolvedTool(
                name=t.name,
                command=list(t.command),
                url=t.url,
                version=tool_versions.get(t.name),
            )
            for t in env.spec.tools.mcp
        ],
        models=[
            ResolvedModel(
                role=role,
                provider=binding.provider,
                model=binding.model,
                base_url=binding.base_url,
            )
            for role, binding in sorted(env.spec.models.items())
        ],
        resolved_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def summarize(lock: Lockfile) -> dict[str, Any]:
    """A compact dict for ``continuum plan`` output."""
    return {
        "environment": lock.environment,
        "provider": lock.provider,
        "image": (lock.image.digest or lock.image.ref) if lock.image else None,
        "tools": [t.name for t in lock.tools],
        "models": {m.role: f"{m.provider}/{m.model}" for m in lock.models},
    }
