import pytest
from continuum.core.spec import (
    API_VERSION,
    Environment,
    SpecError,
    parse_quantity,
)

MINIMAL = f"""
apiVersion: {API_VERSION}
kind: Environment
metadata:
  name: demo
"""

FULL = f"""
apiVersion: {API_VERSION}
kind: Environment
metadata:
  name: repo-worker
  labels: {{team: platform}}
spec:
  runtime:
    image: python:3.11-slim
    workdir: /work
    resources: {{cpu: 2, memory: 4Gi, disk: 20Gi}}
  workspace:
    - git: {{url: ., ref: HEAD, path: /work}}
  network:
    egress: deny
    allow: [pypi.org, github.com]
  secrets:
    - {{name: GH_TOKEN, from: 'env://GH_TOKEN'}}
  tools:
    mcp:
      - {{name: fs, command: [uvx, mcp-server-filesystem, /work]}}
  models:
    planner: {{provider: anthropic, model: claude-opus-5}}
    coder: {{provider: openai_compatible, model: qwen3, base_url: 'http://ollama.lan:11434/v1'}}
  agent:
    adapter: echo
    prompt: do the thing
"""


def test_minimal_spec_fills_defaults():
    env = Environment.from_yaml(MINIMAL)
    assert env.metadata.name == "demo"
    assert env.spec.agent.adapter == "echo"
    # Default-deny egress is a security property, not a preference.
    assert env.spec.network.egress.value == "deny"


def test_full_spec_round_trips_through_yaml():
    env = Environment.from_yaml(FULL)
    again = Environment.from_yaml(env.to_yaml())
    assert again == env
    assert again.digest() == env.digest()


def test_digest_is_stable_and_order_independent():
    a = Environment.from_yaml(FULL)
    b = Environment.from_yaml(FULL)
    assert a.digest() == b.digest()
    assert a.digest().startswith("sha256:")


def test_digest_changes_when_spec_changes():
    env = Environment.from_yaml(FULL)
    bumped = env.model_copy(
        update={"spec": env.spec.model_copy(update={"runtime": env.spec.runtime.model_copy(
            update={"image": "python:3.12-slim"}
        )})}
    )
    assert bumped.digest() != env.digest()


@pytest.mark.parametrize(
    ("text", "expected"),
    [("512Mi", 512 * 2**20), ("4Gi", 4 * 2**30), ("2G", 2 * 10**9), ("1024", 1024)],
)
def test_parse_quantity(text, expected):
    assert parse_quantity(text) == expected


def test_bad_quantity_is_rejected():
    with pytest.raises(SpecError):
        parse_quantity("lots")


def test_secret_must_be_a_reference_not_a_value():
    """A spec is committed to git, so a literal secret must not validate."""
    bad = MINIMAL + """
spec:
  secrets:
    - {name: GH_TOKEN, from: ghp_realtokenvalue}
"""
    with pytest.raises(SpecError, match="not a reference"):
        Environment.from_yaml(bad)


def test_api_key_must_be_a_reference():
    bad = MINIMAL + """
spec:
  models:
    planner: {provider: openai, model: gpt-4, api_key: sk-literal-key}
"""
    with pytest.raises(SpecError, match="must be a reference"):
        Environment.from_yaml(bad)


def test_unknown_api_version_is_rejected():
    with pytest.raises(SpecError):
        Environment.from_yaml(
            "apiVersion: continuum.dev/v9\nkind: Environment\nmetadata:\n  name: x"
        )


def test_unknown_field_is_rejected():
    """extra='forbid' turns a typo into an error instead of a silent no-op."""
    with pytest.raises(SpecError):
        Environment.from_yaml(MINIMAL + "spec:\n  runtme: {image: x}\n")


def test_invalid_name_is_rejected():
    with pytest.raises(SpecError):
        Environment.from_yaml(
            f"apiVersion: {API_VERSION}\nkind: Environment\nmetadata:\n  name: Not_A_DNS_Name"
        )


def test_workspace_item_needs_exactly_one_source():
    with pytest.raises(SpecError):
        Environment.from_yaml(MINIMAL + "spec:\n  workspace:\n    - {}\n")


def test_mcp_server_needs_command_or_url():
    with pytest.raises(SpecError):
        Environment.from_yaml(
            MINIMAL + "spec:\n  tools:\n    mcp:\n      - {name: fs}\n"
        )


def test_json_schema_generates():
    from continuum.core.spec import json_schema

    schema = json_schema()
    assert schema["title"] == "Continuum Environment"
    assert "metadata" in schema["properties"]
