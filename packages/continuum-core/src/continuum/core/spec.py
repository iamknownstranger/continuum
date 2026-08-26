"""The declarative environment spec -- the ``agentenv.yaml`` a user commits.

This is the "Terraform" half of Continuum: a versioned, hashable description of
what an agent needs, deliberately free of anything machine-specific so the same
file materialises the same environment on a laptop, an on-prem box or a cluster.

Two rules keep it honest:

* **Secrets are references, never values.** :class:`SecretRef` refuses anything
  that is not a ``scheme://`` reference, so a spec is always safe to commit.
* **Nothing here names a provider.** Which substrate realises the spec is a
  deployment-time choice (``--provider``), not a property of the environment.
  That is what lets one spec run on Docker here and Kubernetes there.
"""

from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

API_VERSION = "continuum.dev/v1alpha1"

_MEMORY_RE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]i?)?$")
_MEMORY_UNITS = {
    None: 1,
    "K": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_SECRET_REF_RE = re.compile(r"^(env|file|keyring|vault)://.+")


class SpecError(ValueError):
    """A spec failed validation."""


def parse_quantity(value: str | int) -> int:
    """Parse ``4Gi`` / ``512Mi`` / ``2000000`` into a byte count."""
    if isinstance(value, int):
        return value
    match = _MEMORY_RE.match(str(value).strip())
    if not match:
        raise SpecError(f"invalid quantity {value!r}; expected e.g. '512Mi', '4Gi'")
    number, unit = match.groups()
    return int(float(number) * _MEMORY_UNITS[unit])


class Base(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Resources(Base):
    cpu: float = 2.0
    memory: str = "2Gi"
    disk: str = "10Gi"

    @property
    def memory_bytes(self) -> int:
        return parse_quantity(self.memory)

    @property
    def disk_bytes(self) -> int:
        return parse_quantity(self.disk)

    @field_validator("cpu")
    @classmethod
    def _positive_cpu(cls, v: float) -> float:
        if v <= 0:
            raise SpecError("cpu must be > 0")
        return v

    @field_validator("memory", "disk")
    @classmethod
    def _parseable(cls, v: str) -> str:
        parse_quantity(v)
        return v


class Runtime(Base):
    """The base environment the agent runs inside."""

    image: str = "python:3.11-slim"
    #: Optional command override. Providers that have no notion of an image
    #: (the ``local`` provider) ignore ``image`` and use this.
    command: list[str] | None = None
    workdir: str = "/work"
    env: dict[str, str] = Field(default_factory=dict)
    resources: Resources = Field(default_factory=Resources)


class GitSource(Base):
    url: str = "."
    ref: str = "HEAD"
    path: str = "/work"


class PathSource(Base):
    host: str
    path: str
    mode: Literal["ro", "rw"] = "rw"


class WorkspaceItem(Base):
    git: GitSource | None = None
    path: PathSource | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> WorkspaceItem:
        if (self.git is None) == (self.path is None):
            raise SpecError("each workspace item needs exactly one of 'git' or 'path'")
        return self


class EgressPolicy(str, Enum):
    DENY = "deny"
    ALLOW = "allow"


class Network(Base):
    """Default-deny egress. An agent that can reach anything is a liability."""

    egress: EgressPolicy = EgressPolicy.DENY
    allow: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _allow_only_with_deny(self) -> Network:
        if self.egress is EgressPolicy.ALLOW and self.allow:
            raise SpecError("'allow' is meaningless when egress is 'allow'; remove one")
        return self


class SecretRef(Base):
    """A pointer to a secret. Never the secret itself."""

    name: str
    #: ``env://VAR``, ``file:///path``, ``keyring://service/key``, ``vault://path#key``
    from_: str = Field(alias="from")

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @field_validator("from_")
    @classmethod
    def _must_be_a_reference(cls, v: str) -> str:
        if not _SECRET_REF_RE.match(v):
            raise SpecError(
                f"secret source {v!r} is not a reference. A spec is committed to git, "
                "so it must hold a pointer such as 'env://GH_TOKEN', never a value."
            )
        return v


class McpServer(Base):
    """An MCP tool server. Continuum hosts MCP, it does not replace it."""

    name: str
    command: list[str] = Field(default_factory=list)
    url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _command_or_url(self) -> McpServer:
        if bool(self.command) == bool(self.url):
            raise SpecError(f"mcp server {self.name!r} needs exactly one of 'command' or 'url'")
        return self


class Tools(Base):
    mcp: list[McpServer] = Field(default_factory=list)


class ModelBinding(Base):
    """Bind a logical role (``planner``, ``coder``) to a concrete backend.

    Agent code asks for a role. Which model serves it is an environment
    decision, which is the whole of "runs on any LLM".
    """

    provider: str
    model: str
    base_url: str | None = None
    api_key: str | None = Field(default=None, description="A secret *reference*, as in SecretRef")
    max_tokens: int | None = None
    temperature: float | None = None

    @field_validator("api_key")
    @classmethod
    def _key_is_a_reference(cls, v: str | None) -> str | None:
        if v is not None and not _SECRET_REF_RE.match(v):
            raise SpecError(
                f"api_key {v!r} must be a reference such as 'env://OPENAI_API_KEY', not a value"
            )
        return v


class AgentSpec(Base):
    """Which agent implementation to run.

    Continuum is not an agent framework. ``adapter`` names an existing one to
    wrap; ``echo`` is the built-in no-LLM adapter used by tests and demos.
    """

    adapter: str = "echo"
    prompt: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class EnvironmentSpec(Base):
    runtime: Runtime = Field(default_factory=Runtime)
    workspace: list[WorkspaceItem] = Field(default_factory=list)
    network: Network = Field(default_factory=Network)
    secrets: list[SecretRef] = Field(default_factory=list)
    tools: Tools = Field(default_factory=Tools)
    models: dict[str, ModelBinding] = Field(default_factory=dict)
    agent: AgentSpec = Field(default_factory=AgentSpec)


class Metadata(Base):
    name: str
    labels: dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _dns_ish(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise SpecError(
                f"name {v!r} must be lowercase alphanumeric with dashes (DNS-label style)"
            )
        return v


class Environment(Base):
    """A whole ``agentenv.yaml`` document."""

    apiVersion: str = API_VERSION  # noqa: N815 -- matches the on-disk field name
    kind: Literal["Environment"] = "Environment"
    metadata: Metadata
    spec: EnvironmentSpec = Field(default_factory=EnvironmentSpec)

    @field_validator("apiVersion")
    @classmethod
    def _known_version(cls, v: str) -> str:
        if v != API_VERSION:
            raise SpecError(f"unsupported apiVersion {v!r}; this build understands {API_VERSION!r}")
        return v

    # -- serialisation ---------------------------------------------------

    def canonical_json(self) -> str:
        """A stable byte-for-byte rendering, used for hashing and diffing.

        Key order and separators are fixed so that two logically identical
        specs always produce identical bytes -- the property the lockfile's
        determinism guarantee rests on.
        """
        data = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def digest(self) -> str:
        """``sha256:...`` over :meth:`canonical_json`."""
        return "sha256:" + hashlib.sha256(self.canonical_json().encode()).hexdigest()

    def to_yaml(self) -> str:
        data = self.model_dump(mode="json", by_alias=True, exclude_none=True)
        return yaml.safe_dump(data, sort_keys=False, default_flow_style=False)

    # -- loading ---------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Environment:
        try:
            return cls.model_validate(data)
        except SpecError:
            raise
        except Exception as exc:  # pydantic ValidationError
            raise SpecError(str(exc)) from exc

    @classmethod
    def from_yaml(cls, text: str) -> Environment:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise SpecError("spec must be a YAML mapping")
        return cls.from_dict(data)

    @classmethod
    def load(cls, path: str | Path) -> Environment:
        path = Path(path)
        if not path.exists():
            raise SpecError(f"no spec at {path}")
        return cls.from_yaml(path.read_text())


def json_schema() -> dict[str, Any]:
    """The JSON Schema for ``agentenv.yaml``, for editor completion."""
    schema = Environment.model_json_schema(by_alias=True)
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["$id"] = "https://continuum.dev/schema/v1alpha1/agentenv.json"
    schema["title"] = "Continuum Environment"
    return schema
