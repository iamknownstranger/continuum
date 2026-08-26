"""The provider conformance suite.

One suite, parametrized over every installed provider. This is what keeps the
abstraction honest: a provider that passes here can host a session, and the
control plane above it needs no per-provider special cases.

It is written now, with only ``local`` and ``docker`` to run against, precisely
because that is when it is cheap. The first Kubernetes or Firecracker provider
should have to pass this on day one rather than discovering three months in that
the interface was shaped around subprocesses.
"""

from __future__ import annotations

import pytest
from continuum.core.state import InstanceStatus
from continuum.providers.base import Provider, SnapshotCapable
from continuum.providers.registry import get_provider

pytestmark = pytest.mark.slow


@pytest.fixture()
async def instance(provider_name, env, tmp_path):
    """A started instance on the provider under test, torn down afterwards."""
    impl = get_provider(provider_name)
    handle = await impl.create(env, instance_id="ins_conformance", root=tmp_path)
    await impl.start(handle)
    try:
        yield impl, handle
    finally:
        await impl.destroy(handle)


async def test_provider_is_registered_and_describes_itself(provider_name):
    impl = get_provider(provider_name)
    assert isinstance(impl, Provider)
    assert impl.name == provider_name
    # Capabilities must be stated, not implied: 'plan' shows these to users.
    assert impl.capabilities.isolation_note, "a provider must describe its isolation boundary"


async def test_resolve_produces_lockable_output(provider_name, env):
    resolution = get_provider(provider_name).resolve(env)
    assert resolution.provider_version
    assert isinstance(resolution.warnings, list)


async def test_create_start_status_destroy(instance):
    impl, handle = instance
    assert await impl.status(handle) is InstanceStatus.RUNNING


async def test_destroy_is_idempotent(provider_name, env, tmp_path):
    """Destroying twice must not raise; cleanup paths run after failures."""
    impl = get_provider(provider_name)
    handle = await impl.create(env, instance_id="ins_twice", root=tmp_path)
    await impl.start(handle)
    await impl.destroy(handle)
    await impl.destroy(handle)


async def test_exec_runs_a_command(instance):
    impl, handle = instance
    result = await impl.exec(handle, ["python3", "-c", "print('hello')"])
    assert result.ok, result.stderr
    assert "hello" in result.stdout


async def test_put_and_get_file_round_trip(instance):
    impl, handle = instance
    await impl.put_file(handle, "probe.txt", b"round trip\n")
    assert (await impl.get_file(handle, "probe.txt")).strip() == b"round trip"


async def test_relative_paths_resolve_against_the_workdir(instance):
    """One call site must work on every provider, so relative paths are the contract."""
    impl, handle = instance
    await impl.put_file(handle, "nested.txt", b"x")
    result = await impl.exec(handle, ["cat", "nested.txt"])
    assert result.ok, result.stderr


async def test_open_channel_speaks_line_json_both_ways(instance):
    """The supervisor protocol: send a line, get lines back."""
    impl, handle = instance
    script = (
        "import sys,json\n"
        "sys.stdout.write(json.dumps({'t':'ready'})+'\\n'); sys.stdout.flush()\n"
        "line=sys.stdin.readline()\n"
        "sys.stdout.write(json.dumps({'t':'echo','got':line.strip()})+'\\n')\n"
        "sys.stdout.flush()\n"
    )
    await impl.put_file(handle, "chan.py", script.encode())
    channel = await impl.open_channel(handle, ["python3", "chan.py"])
    try:
        assert '"ready"' in (await channel.recv() or "")
        await channel.send('{"t":"ping"}')
        reply = await channel.recv() or ""
        assert "ping" in reply
    finally:
        await channel.close()


async def test_snapshot_round_trip_if_supported(provider_name, env, tmp_path):
    impl = get_provider(provider_name)
    if not isinstance(impl, SnapshotCapable):
        pytest.skip(f"{provider_name} does not implement SnapshotCapable")

    handle = await impl.create(env, instance_id="ins_snap", root=tmp_path)
    await impl.start(handle)
    await impl.put_file(handle, "keep.txt", b"survives the move\n")

    artifact = tmp_path / "snap.tar.gz"
    meta = await impl.snapshot(handle, artifact)
    assert artifact.exists() and artifact.stat().st_size > 0
    await impl.destroy(handle)

    restored = await impl.restore(artifact, instance_id="ins_snap_restored", meta=meta)
    try:
        await impl.start(restored)
        assert (await impl.get_file(restored, "keep.txt")).strip() == b"survives the move"
    finally:
        await impl.destroy(restored)


async def test_workdir_escape_is_refused(provider_name, env, tmp_path):
    """A spec can come from a repo someone else wrote."""
    if provider_name != "local":
        pytest.skip("path containment is the local provider's responsibility")
    from continuum.providers.base import ProviderError

    impl = get_provider(provider_name)
    handle = await impl.create(env, instance_id="ins_escape", root=tmp_path)
    try:
        with pytest.raises(ProviderError, match="escapes"):
            await impl.put_file(handle, "../../escaped.txt", b"nope")
    finally:
        await impl.destroy(handle)


async def test_snapshot_with_a_traversing_entry_is_refused(provider_name, tmp_path):
    """A bundle may arrive from another machine, so it is untrusted input."""
    if provider_name != "local":
        pytest.skip("archive validation is exercised on the local provider")
    import tarfile

    from continuum.providers.base import ProviderError

    evil = tmp_path / "evil.tar.gz"
    victim = tmp_path / "payload"
    victim.write_text("pwned")
    with tarfile.open(evil, "w:gz") as tar:
        tar.add(victim, arcname="../../escaped")

    impl = get_provider("local")
    with pytest.raises(ProviderError):
        await impl.restore(evil, instance_id="ins_evil", meta={})
