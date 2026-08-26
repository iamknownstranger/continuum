"""Tier-2 continuity: move a session between hosts and providers.

Tier 1 (attach) moves *your attention*. Tier 2 moves *the environment*. This
covers the second: quiesce at an event boundary, bundle spec + lockfile +
journal + filesystem, rebuild elsewhere, carry on.

The property that makes it work is that sequence numbers are preserved. A
client holding ``last_seq=412`` before the move still means 412 after it, so its
next attach asks for the right tail rather than silently skipping or repeating
history.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from continuum.core.events import EventKind
from continuum.server.service import ControlPlane

from .conftest import settle

pytestmark = pytest.mark.slow

LAPTOP = "dev_laptop"


@pytest.fixture()
async def live(control, env):
    runner = await control.create_session(env, task="portable work", provider="local")
    assert await runner.wait_started(timeout=30)
    await settle()
    control.leases.acquire(runner.session_id, LAPTOP)
    await control.submit_input(runner.session_id, "work before the move", device=LAPTOP)
    await settle()
    try:
        yield runner
    finally:
        await control.shutdown()


async def test_snapshot_writes_a_bundle_and_resumes_the_session(control, live, tmp_path):
    """Snapshotting must not end the session it snapshotted."""
    bundle = tmp_path / "s.continuum-bundle"
    manifest = await control.snapshot(live.session_id, bundle)

    assert bundle.exists() and bundle.stat().st_size > 0
    assert manifest["session_id"] == live.session_id
    assert manifest["at_seq"] > 0

    events = control.replay(live.session_id)
    kinds = [e.kind for e in events]
    assert EventKind.SESSION_QUIESCED in kinds
    assert EventKind.SNAPSHOT_CREATED in kinds
    assert EventKind.SESSION_RESUMED in kinds

    # And it is still drivable afterwards.
    await control.submit_input(live.session_id, "after snapshot", device=LAPTOP)
    await settle()
    assert any(
        e.payload.get("text") == "echo: after snapshot" for e in control.replay(live.session_id)
    )


async def test_a_restored_session_keeps_its_identity_and_history(control, live, tmp_path):
    """The core migration property, checked on a separate control plane."""
    (Path(live.handle["workdir"]) / "artifact.txt").write_text("work in progress\n")
    bundle = tmp_path / "s.continuum-bundle"
    await control.snapshot(live.session_id, bundle)
    head_before = control.journal.head(live.session_id)
    await control.stop_session(live.session_id)

    elsewhere = ControlPlane(tmp_path / "host2")
    restored = await elsewhere.restore(bundle)
    try:
        assert await restored.wait_started(timeout=30)
        await settle()

        assert restored.session_id == live.session_id, "a moved session keeps its id"

        events = elsewhere.replay(restored.session_id)
        seqs = [e.seq for e in events]
        assert seqs == sorted(seqs)
        assert seqs[: head_before] == list(range(1, head_before + 1)), "sequences preserved"
        assert any(e.payload.get("text") == "echo: work before the move" for e in events)

        # The filesystem came too.
        assert (
            Path(restored.handle["workdir"]) / "artifact.txt"
        ).read_text().strip() == "work in progress"

        # And the lease, because it folds from the journal that travelled.
        assert elsewhere.leases.current(restored.session_id).holder == LAPTOP
    finally:
        await elsewhere.shutdown()


async def test_a_restored_session_can_be_driven(control, live, tmp_path):
    bundle = tmp_path / "s.continuum-bundle"
    await control.snapshot(live.session_id, bundle)
    await control.stop_session(live.session_id)

    elsewhere = ControlPlane(tmp_path / "host2")
    restored = await elsewhere.restore(bundle)
    try:
        assert await restored.wait_started(timeout=30)
        await settle()

        elsewhere.leases.steal(restored.session_id, "dev_phone", confirm=True)
        await elsewhere.submit_input(
            restored.session_id, "continuing after the move", device="dev_phone"
        )
        await settle()

        events = elsewhere.replay(restored.session_id)
        assert any(
            e.payload.get("text") == "echo: continuing after the move" for e in events
        )
        assert any(e.kind is EventKind.SNAPSHOT_RESTORED for e in events)
    finally:
        await elsewhere.shutdown()


async def test_move_relocates_a_session_onto_another_provider(control, live):
    """`continuum session move` end to end, local -> local.

    Same-provider is still a real relocation: a fresh instance, a restored
    filesystem, and the journal carried across. A second substrate changes the
    provider argument, not the mechanism.
    """
    original_workdir = live.handle["workdir"]
    moved = await control.move(live.session_id, to_provider="local")
    try:
        assert await moved.wait_started(timeout=30)
        await settle()
        assert moved.session_id == live.session_id
        assert moved.handle["workdir"] != original_workdir, "a move builds a new instance"
        assert any(
            e.payload.get("text") == "echo: work before the move"
            for e in control.replay(moved.session_id)
        )
    finally:
        await control.stop_session(moved.session_id)


async def test_restoring_into_a_fresh_host_needs_no_original_checkout(control, live, tmp_path):
    """The bundle carries the spec, so a moved session does not need the repo."""
    import tarfile

    bundle = tmp_path / "s.continuum-bundle"
    await control.snapshot(live.session_id, bundle)

    with tarfile.open(bundle, "r:gz") as tar:
        names = set(tar.getnames())
    assert {"manifest.json", "journal.json", "agentenv.yaml", "filesystem.tar.gz"} <= names


async def test_a_bundle_with_a_traversing_entry_is_refused(control, tmp_path):
    """A bundle may arrive from another machine or another person."""
    import tarfile

    payload = tmp_path / "payload"
    payload.write_text("pwned")
    evil = tmp_path / "evil.continuum-bundle"
    with tarfile.open(evil, "w:gz") as tar:
        tar.add(payload, arcname="../escaped")

    with pytest.raises(ValueError, match="escapes"):
        await control.restore(evil)
