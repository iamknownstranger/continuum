import asyncio

import pytest
from continuum.core.bus import EventBus, Lagged
from continuum.core.events import EventKind, event
from continuum.core.lock import Lockfile, build_lock
from continuum.core.secrets import SecretError, redact, resolve
from continuum.core.spec import API_VERSION, Environment, SecretRef
from continuum.core.state import (
    Instance,
    InstanceStatus,
    Session,
    SessionStatus,
    StateStore,
)

SPEC = f"""
apiVersion: {API_VERSION}
kind: Environment
metadata: {{name: demo}}
spec:
  runtime: {{image: 'python:3.11-slim'}}
  models:
    planner: {{provider: anthropic, model: claude-opus-5}}
"""


# -- lockfile ------------------------------------------------------------


def test_lock_render_is_deterministic():
    """A lockfile that churns is a lockfile people delete."""
    env = Environment.from_yaml(SPEC)
    a = build_lock(env, "docker", image_digest="sha256:abc")
    b = build_lock(env, "docker", image_digest="sha256:abc")
    assert a.canonical_json() == b.canonical_json()
    assert a.digest() == b.digest()


def test_lock_digest_ignores_the_resolution_timestamp():
    env = Environment.from_yaml(SPEC)
    a = build_lock(env, "docker", image_digest="sha256:abc")
    b = a.model_copy(update={"resolved_at": "2999-01-01T00:00:00+00:00"})
    assert a.digest() == b.digest()


def test_lock_round_trips_through_disk(tmp_path):
    env = Environment.from_yaml(SPEC)
    lock = build_lock(env, "docker", image_digest="sha256:abc")
    path = lock.write(tmp_path / "continuum.lock")
    assert Lockfile.load(path).digest() == lock.digest()


def test_lock_detects_a_changed_spec():
    env = Environment.from_yaml(SPEC)
    lock = build_lock(env, "docker")
    assert lock.matches(env, "docker")

    changed = Environment.from_yaml(SPEC.replace("3.11-slim", "3.12-slim"))
    assert not lock.matches(changed, "docker")
    assert "spec changed" in " ".join(lock.drift(changed, "docker"))


def test_lock_detects_a_changed_provider():
    env = Environment.from_yaml(SPEC)
    lock = build_lock(env, "docker")
    assert "provider changed" in " ".join(lock.drift(env, "local"))


def test_lock_records_resolved_models():
    env = Environment.from_yaml(SPEC)
    lock = build_lock(env, "local")
    assert [(m.role, m.model) for m in lock.models] == [("planner", "claude-opus-5")]


# -- state store ---------------------------------------------------------


def test_state_round_trips(tmp_path):
    store = StateStore(tmp_path)
    inst = store.put_instance(
        Instance(id="ins_1", environment="demo", provider="local", spec_digest="sha256:x")
    )
    assert store.get_instance("ins_1") == inst
    store.put_session(Session(id="ses_1", instance_id="ins_1", environment="demo", task="hi"))
    assert [s.id for s in store.list_sessions()] == ["ses_1"]


def test_find_instance_makes_apply_idempotent(tmp_path):
    store = StateStore(tmp_path)
    store.put_instance(
        Instance(
            id="ins_1",
            environment="demo",
            provider="local",
            spec_digest="d",
            status=InstanceStatus.RUNNING,
        )
    )
    found = store.find_instance("demo", "local")
    assert found is not None and found.id == "ins_1"
    assert store.find_instance("demo", "docker") is None


def test_stopped_instances_are_not_adopted(tmp_path):
    store = StateStore(tmp_path)
    store.put_instance(
        Instance(
            id="ins_1",
            environment="demo",
            provider="local",
            spec_digest="d",
            status=InstanceStatus.STOPPED,
        )
    )
    assert store.find_instance("demo", "local") is None


def test_state_write_is_atomic_and_leaves_no_temp_files(tmp_path):
    store = StateStore(tmp_path)
    for i in range(5):
        store.put_instance(
            Instance(id=f"ins_{i}", environment="demo", provider="local", spec_digest="d")
        )
    leftovers = list(store.dir.glob(".state-*"))
    assert leftovers == []
    assert len(store.list_instances()) == 5


def test_set_session_status(tmp_path):
    store = StateStore(tmp_path)
    store.put_session(Session(id="ses_1", instance_id="i", environment="demo"))
    updated = store.set_session_status("ses_1", SessionStatus.RUNNING)
    assert updated is not None and updated.status is SessionStatus.RUNNING
    assert store.set_session_status("nope", SessionStatus.RUNNING) is None


# -- secrets -------------------------------------------------------------


def test_env_secret_resolves(monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "s3cret")
    values = resolve([SecretRef(name="TOK", **{"from": "env://MY_TOKEN"})])
    assert values == {"TOK": "s3cret"}


def test_file_secret_resolves(tmp_path):
    p = tmp_path / "tok"
    p.write_text("  filesecret\n")
    values = resolve([SecretRef(name="TOK", **{"from": f"file://{p}"})])
    assert values == {"TOK": "filesecret"}


def test_all_secret_failures_are_reported_at_once(monkeypatch):
    monkeypatch.delenv("A_MISSING", raising=False)
    monkeypatch.delenv("B_MISSING", raising=False)
    refs = [
        SecretRef(name="A", **{"from": "env://A_MISSING"}),
        SecretRef(name="B", **{"from": "env://B_MISSING"}),
    ]
    with pytest.raises(SecretError) as exc:
        resolve(refs)
    assert "A_MISSING" in str(exc.value) and "B_MISSING" in str(exc.value)


def test_redact_masks_secret_values():
    assert redact("token is s3cret ok", {"TOK": "s3cret"}) == "token is ***TOK*** ok"


def test_resolved_secret_does_not_leak_in_its_repr():
    from continuum.core.secrets import ResolvedSecret

    assert "s3cret" not in repr(ResolvedSecret("TOK", "s3cret"))


# -- event bus -----------------------------------------------------------


async def test_bus_fans_out_to_every_subscriber():
    bus = EventBus()
    async with bus.listen("s1") as a, bus.listen("s1") as b:
        await bus.publish(event("s1", EventKind.LOG, i=1).with_seq(1))
        assert (await a.get()).payload == {"i": 1}
        assert (await b.get()).payload == {"i": 1}


async def test_bus_is_scoped_per_session():
    bus = EventBus()
    async with bus.listen("s1") as a:
        await bus.publish(event("s2", EventKind.LOG).with_seq(1))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(a.get(), timeout=0.05)


async def test_slow_subscriber_is_dropped_with_its_last_good_sequence():
    """A phone on a bad connection must not grow an unbounded server queue."""
    bus = EventBus(queue_size=2)
    async with bus.listen("s1") as sub:
        for i in range(1, 6):
            await bus.publish(event("s1", EventKind.LOG, i=i).with_seq(i))
        assert (await sub.get()).seq == 1
        assert (await sub.get()).seq == 2
        with pytest.raises(Lagged) as exc:
            await sub.get()
    # The client reattaches from here -- the ordinary attach path, not a
    # separate catch-up mechanism.
    assert exc.value.last_seq == 2


async def test_unsubscribe_cleans_up():
    bus = EventBus()
    async with bus.listen("s1"):
        assert bus.subscriber_count("s1") == 1
    assert bus.subscriber_count("s1") == 0
