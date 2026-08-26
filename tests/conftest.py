"""Shared fixtures for the cross-package suites."""

from __future__ import annotations

import pytest
from continuum.core.spec import API_VERSION, Environment
from continuum.providers.docker import docker_available
from continuum.server.service import ControlPlane

ECHO_SPEC = f"""
apiVersion: {API_VERSION}
kind: Environment
metadata: {{name: testenv}}
spec:
  runtime:
    image: python:3.11-slim
  agent:
    adapter: echo
"""

#: Providers the conformance suite runs against. Docker is included only when a
#: daemon is actually reachable, so the suite stays green on a machine without
#: one instead of being quietly skipped everywhere.
PROVIDERS = ["local"] + (["docker"] if docker_available() else [])


@pytest.fixture()
def env() -> Environment:
    return Environment.from_yaml(ECHO_SPEC)


@pytest.fixture()
def control(tmp_path) -> ControlPlane:
    return ControlPlane(tmp_path)


@pytest.fixture(params=PROVIDERS)
def provider_name(request) -> str:
    """Every provider must pass the same conformance suite."""
    return request.param


async def settle(seconds: float = 0.6) -> None:
    """Give the supervisor subprocess time to emit its opening events."""
    import asyncio

    await asyncio.sleep(seconds)
