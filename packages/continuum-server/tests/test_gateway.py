"""The model gateway: role routing, credential handling, failure shape."""

from __future__ import annotations

import pytest
from continuum.core.spec import API_VERSION, Environment, ModelBinding
from continuum.server.gateway import (
    AnthropicBackend,
    Completion,
    EchoBackend,
    ModelGateway,
    OpenAICompatibleBackend,
    UnknownRole,
    _resolve_backend_class,
)

SPEC = f"""
apiVersion: {API_VERSION}
kind: Environment
metadata: {{name: gw}}
spec:
  models:
    planner: {{provider: echo, model: test-planner}}
    coder: {{provider: echo, model: test-coder}}
"""


def gateway() -> ModelGateway:
    return ModelGateway.from_environment(Environment.from_yaml(SPEC))


async def test_a_role_routes_to_its_bound_model():
    """The whole of 'runs on any LLM': agents ask for a role, not a vendor."""
    gw = gateway()
    planner = await gw.complete("planner", [{"role": "user", "content": "hi"}])
    coder = await gw.complete("coder", [{"role": "user", "content": "hi"}])
    assert planner.ok and "test-planner" in planner.text
    assert "test-coder" in coder.text


async def test_swapping_the_backend_is_a_spec_edit():
    swapped = SPEC.replace("model: test-planner", "model: something-else")
    gw = ModelGateway.from_environment(Environment.from_yaml(swapped))
    result = await gw.complete("planner", [{"role": "user", "content": "hi"}])
    assert "something-else" in result.text


async def test_an_unbound_role_fails_with_the_roles_that_do_exist():
    result = await gateway().complete("nonexistent", [])
    assert not result.ok
    assert "planner" in result.error and "coder" in result.error


def test_backends_are_cached_per_role():
    gw = gateway()
    assert gw.backend_for("planner") is gw.backend_for("planner")


def test_roles_are_listed():
    assert gateway().roles == ["coder", "planner"]


def test_unknown_provider_names_the_builtins():
    with pytest.raises(UnknownRole, match="built in"):
        _resolve_backend_class("no-such-provider")


def test_builtin_providers_resolve():
    assert _resolve_backend_class("anthropic") is AnthropicBackend
    assert _resolve_backend_class("openai_compatible") is OpenAICompatibleBackend
    assert _resolve_backend_class("echo") is EchoBackend


# -- credentials ---------------------------------------------------------


def test_an_api_key_reference_is_resolved_from_the_environment(monkeypatch):
    monkeypatch.setenv("MY_KEY", "sk-secret")
    gw = ModelGateway(
        {
            "planner": ModelBinding(
                provider="echo", model="m", api_key="env://MY_KEY"
            )
        }
    )
    assert gw.backend_for("planner").api_key == "sk-secret"


def test_a_missing_key_reference_does_not_crash_construction(monkeypatch):
    """A model call should fail with a message, not blow up at wiring time."""
    monkeypatch.delenv("ABSENT_KEY", raising=False)
    gw = ModelGateway(
        {"planner": ModelBinding(provider="echo", model="m", api_key="env://ABSENT_KEY")}
    )
    assert gw.backend_for("planner").api_key is None


def test_the_default_key_comes_from_the_conventional_variable(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-default")
    gw = ModelGateway({"planner": ModelBinding(provider="anthropic", model="claude-opus-5")})
    assert gw.backend_for("planner").api_key == "sk-ant-default"


# -- message shaping -----------------------------------------------------


def test_system_turns_are_split_out():
    """Most APIs want the system prompt separately from the turns."""
    system, turns = AnthropicBackend.split_system(
        [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
    )
    assert system == "be terse"
    assert [m["role"] for m in turns] == ["user", "assistant"]


def test_multiple_system_turns_are_joined():
    system, turns = AnthropicBackend.split_system(
        [
            {"role": "system", "content": "one"},
            {"role": "system", "content": "two"},
            {"role": "user", "content": "hi"},
        ]
    )
    assert system == "one\n\ntwo"
    assert len(turns) == 1


# -- failures ------------------------------------------------------------


async def test_a_backend_failure_is_a_completion_not_an_exception():
    """The supervisor is waiting on a reply; an exception would hang it."""
    binding = ModelBinding(
        provider="openai_compatible", model="m", base_url="http://127.0.0.1:1/v1"
    )
    result = await OpenAICompatibleBackend(binding).complete(
        [{"role": "user", "content": "hi"}]
    )
    assert isinstance(result, Completion)
    assert not result.ok
    assert result.error


def test_completion_payload_is_wire_ready():
    payload = Completion(ok=True, text="hello", model="m", output_tokens=2).to_payload()
    assert payload["ok"] is True
    assert payload["text"] == "hello"
    assert set(payload) == {
        "ok",
        "text",
        "error",
        "model",
        "input_tokens",
        "output_tokens",
        "latency_ms",
    }


async def test_a_refusal_is_reported_as_a_failure_not_as_silence():
    """A refusal is HTTP 200 with no usable text; treating it as success would
    hand the agent an empty string and let it carry on as if answered."""

    class FakeMessages:
        async def create(self, **kwargs):
            class Response:
                stop_reason = "refusal"
                stop_details = type("D", (), {"category": "cyber"})()
                content: list = []
                model = "claude-opus-5"
                usage = None

            return Response()

    class FakeClient:
        messages = FakeMessages()

    backend = AnthropicBackend(ModelBinding(provider="anthropic", model="claude-opus-5"))
    backend._client = FakeClient()

    result = await backend.complete([{"role": "user", "content": "hi"}])
    assert not result.ok
    assert "declined" in result.error and "cyber" in result.error


async def test_anthropic_text_blocks_are_concatenated():
    class Block:
        def __init__(self, text):
            self.type = "text"
            self.text = text

    class FakeMessages:
        async def create(self, **kwargs):
            class Response:
                stop_reason = "end_turn"
                stop_details = None
                content = [Block("part one "), Block("part two")]
                model = "claude-opus-5"
                usage = type("U", (), {"input_tokens": 10, "output_tokens": 4})()

            return Response()

    class FakeClient:
        messages = FakeMessages()

    backend = AnthropicBackend(ModelBinding(provider="anthropic", model="claude-opus-5"))
    backend._client = FakeClient()

    result = await backend.complete([{"role": "user", "content": "hi"}])
    assert result.ok
    assert result.text == "part one part two"
    assert result.input_tokens == 10 and result.output_tokens == 4
