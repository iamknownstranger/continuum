"""The model gateway -- the "runs on any LLM" half.

Agent code asks for a *role* (``planner``, ``coder``). The environment spec binds
that role to a concrete backend. Nothing in the agent knows which model answered,
so swapping Claude for a local vLLM is a spec edit, not a code change.

Two consequences worth stating, because they are the reason this component
exists rather than each agent calling an SDK directly:

* **Credentials stay out of the sandbox.** The agent asks the control plane over
  its stdio channel; the control plane holds the keys and makes the call. A
  sandbox created with ``--network none`` can still use a hosted model.
* **Every call is journaled.** ``model.request`` and ``model.response`` are
  ordinary events, so the transcript a phone replays includes what the model was
  asked and what it said.

Backends are registered under the ``continuum.models`` entry point group, the
same plugin mechanism providers use, so a new one is a pip package.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any

from continuum.core.spec import ModelBinding

DEFAULT_MAX_TOKENS = 16000


@dataclass
class Completion:
    """A normalised reply. Backends translate their own shape into this."""

    ok: bool
    text: str = ""
    error: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "error": self.error,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "latency_ms": self.latency_ms,
        }


class Backend(abc.ABC):
    """One model provider."""

    name = "base"

    def __init__(self, binding: ModelBinding, api_key: str | None = None) -> None:
        self.binding = binding
        self.api_key = api_key

    @abc.abstractmethod
    async def complete(self, messages: list[dict[str, Any]]) -> Completion: ...

    @staticmethod
    def split_system(messages: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
        """Peel leading system turns off, which most APIs want separately."""
        system_parts = [m["content"] for m in messages if m.get("role") == "system"]
        rest = [m for m in messages if m.get("role") != "system"]
        return ("\n\n".join(system_parts) if system_parts else None), rest


class AnthropicBackend(Backend):
    """Claude, through the official ``anthropic`` SDK.

    Note what is *not* set here: ``thinking``. On Claude Opus 5 adaptive
    thinking is already on by default, so omitting the parameter is both correct
    and forward-compatible. A binding may still pass ``options`` through if a
    particular environment wants something else.
    """

    name = "anthropic"

    def __init__(self, binding: ModelBinding, api_key: str | None = None) -> None:
        super().__init__(binding, api_key)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on install
                raise RuntimeError(
                    "the 'anthropic' package is required for the anthropic backend; "
                    "install continuum-server[anthropic]"
                ) from exc
            kwargs: dict[str, Any] = {}
            if self.api_key:
                kwargs["api_key"] = self.api_key
            if self.binding.base_url:
                kwargs["base_url"] = self.binding.base_url
            self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    async def complete(self, messages: list[dict[str, Any]]) -> Completion:
        client = self._get_client()
        system, turns = self.split_system(messages)
        started = time.monotonic()

        kwargs: dict[str, Any] = {
            "model": self.binding.model,
            "max_tokens": self.binding.max_tokens or DEFAULT_MAX_TOKENS,
            "messages": turns,
        }
        if system:
            kwargs["system"] = system
        if self.binding.temperature is not None:
            kwargs["temperature"] = self.binding.temperature

        try:
            response = await client.messages.create(**kwargs)
        except Exception as exc:
            return Completion(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                model=self.binding.model,
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        # A refusal is a successful HTTP call with no usable text; surface it
        # as an error so the agent does not treat silence as an answer.
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            return Completion(
                ok=False,
                error=f"model declined to answer (category: {category or 'unspecified'})",
                model=getattr(response, "model", self.binding.model),
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        text = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        )
        usage = getattr(response, "usage", None)
        return Completion(
            ok=True,
            text=text,
            model=getattr(response, "model", self.binding.model),
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            latency_ms=int((time.monotonic() - started) * 1000),
        )


class OpenAICompatibleBackend(Backend):
    """Anything speaking the OpenAI chat-completions shape.

    One backend covers Ollama, vLLM, llama.cpp, LM Studio, vendor gateways and
    OpenAI itself -- which is what makes "bring your own on-prem model" a
    ``base_url`` in the spec rather than a new plugin.
    """

    name = "openai_compatible"

    async def complete(self, messages: list[dict[str, Any]]) -> Completion:
        import httpx

        base = (self.binding.base_url or "https://api.openai.com/v1").rstrip("/")
        payload: dict[str, Any] = {
            "model": self.binding.model,
            "messages": messages,
            "max_tokens": self.binding.max_tokens or DEFAULT_MAX_TOKENS,
        }
        if self.binding.temperature is not None:
            payload["temperature"] = self.binding.temperature

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=300) as client:
                response = await client.post(
                    f"{base}/chat/completions", json=payload, headers=headers
                )
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            return Completion(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                model=self.binding.model,
                latency_ms=int((time.monotonic() - started) * 1000),
            )

        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            return Completion(
                ok=False,
                error=f"unexpected response shape: {str(data)[:200]}",
                model=self.binding.model,
            )
        usage = data.get("usage") or {}
        return Completion(
            ok=True,
            text=text,
            model=data.get("model", self.binding.model),
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            latency_ms=int((time.monotonic() - started) * 1000),
        )


class EchoBackend(Backend):
    """A deterministic backend for tests and offline demos.

    Real enough to exercise the whole path -- role resolution, journaling,
    the supervisor round trip -- without a network or a key.
    """

    name = "echo"

    async def complete(self, messages: list[dict[str, Any]]) -> Completion:
        last = next(
            (m for m in reversed(messages) if m.get("role") == "user"),
            {"content": ""},
        )
        return Completion(
            ok=True,
            text=f"[echo:{self.binding.model}] {last.get('content', '')}",
            model=self.binding.model,
            output_tokens=len(str(last.get("content", "")).split()),
        )


BUILTIN_BACKENDS: dict[str, type[Backend]] = {
    b.name: b for b in (AnthropicBackend, OpenAICompatibleBackend, EchoBackend)
}


class UnknownRole(KeyError):
    """The spec binds no backend for the role the agent asked for."""


class ModelGateway:
    """Routes a role to a backend, per the environment's ``models:`` block."""

    def __init__(
        self,
        bindings: dict[str, ModelBinding],
        secrets: dict[str, str] | None = None,
    ) -> None:
        self.bindings = bindings
        self.secrets = secrets or {}
        self._backends: dict[str, Backend] = {}

    @classmethod
    def from_environment(
        cls, env: Any, secrets: dict[str, str] | None = None
    ) -> ModelGateway:
        return cls(env.spec.models, secrets)

    def _api_key_for(self, binding: ModelBinding) -> str | None:
        """Resolve the binding's ``api_key`` reference to a value.

        The spec only ever holds a reference; the value comes from the resolved
        secret map or, failing that, the process environment.
        """
        if binding.api_key:
            from continuum.core.secrets import SecretError, SecretRef, resolve_one

            try:
                return resolve_one(SecretRef(name="api_key", **{"from": binding.api_key})).value
            except SecretError:
                return None
        import os

        return {
            "anthropic": os.environ.get("ANTHROPIC_API_KEY"),
            "openai_compatible": os.environ.get("OPENAI_API_KEY"),
        }.get(binding.provider)

    def backend_for(self, role: str) -> Backend:
        if role in self._backends:
            return self._backends[role]

        binding = self.bindings.get(role)
        if binding is None:
            known = ", ".join(sorted(self.bindings)) or "none"
            raise UnknownRole(
                f"no model bound to role {role!r}; the spec binds: {known}"
            )

        cls = _resolve_backend_class(binding.provider)
        backend = cls(binding, api_key=self._api_key_for(binding))
        self._backends[role] = backend
        return backend

    async def complete(self, role: str, messages: list[dict[str, Any]]) -> Completion:
        try:
            backend = self.backend_for(role)
        except UnknownRole as exc:
            return Completion(ok=False, error=str(exc))
        return await backend.complete(messages)

    @property
    def roles(self) -> list[str]:
        return sorted(self.bindings)


def _resolve_backend_class(provider: str) -> type[Backend]:
    if provider in BUILTIN_BACKENDS:
        return BUILTIN_BACKENDS[provider]

    from importlib.metadata import entry_points

    for ep in entry_points(group="continuum.models"):
        if ep.name == provider:
            loaded = ep.load()
            if not (isinstance(loaded, type) and issubclass(loaded, Backend)):
                raise TypeError(f"model backend {provider!r} is not a Backend subclass")
            return loaded

    known = ", ".join(sorted(BUILTIN_BACKENDS))
    raise UnknownRole(f"unknown model provider {provider!r}; built in: {known}")
