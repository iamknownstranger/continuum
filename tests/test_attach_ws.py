"""The attach protocol over real WebSockets.

:mod:`tests.test_continuity` proves the mechanism; this proves the wire, using
FastAPI's TestClient so the transport, JSON framing and handshake ordering are
all exercised for real.

The test that matters most here is
:func:`test_no_event_is_lost_between_replay_and_live`. Subscribing *after*
replaying would drop anything appended in between -- rarely, silently, and only
under load. That is the kind of bug that surfaces as "my phone sometimes misses
a message" and takes a week to find, so it gets a dedicated test.
"""

from __future__ import annotations

import json

import pytest
from continuum.server.app import create_app
from fastapi.testclient import TestClient

from .conftest import ECHO_SPEC

pytestmark = pytest.mark.slow

LAPTOP = "dev_laptop"
PHONE = "dev_phone"


@pytest.fixture()
def client(tmp_path):
    from continuum.server.service import ControlPlane

    control = ControlPlane(tmp_path)
    with TestClient(create_app(control)) as test_client:
        test_client.control = control
        yield test_client


@pytest.fixture()
def session_id(client) -> str:
    response = client.post(
        "/v1/sessions", json={"spec": ECHO_SPEC, "task": "ship it", "provider": "local"}
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def read_until(ws, kind, limit=200):
    """Collect frames until one of type ``kind`` arrives."""
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("t") == kind:
            return frames
    raise AssertionError(f"never saw a {kind!r} frame; got {[f.get('t') for f in frames]}")


def events(frames):
    return [f["event"] for f in frames if f.get("t") == "event"]


# -- handshake -----------------------------------------------------------


def test_attach_replays_then_goes_live(client, session_id):
    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={LAPTOP}&last_seq=0"
    ) as ws:
        frames = read_until(ws, "caught_up")
        assert frames[0]["t"] == "welcome"
        assert frames[0]["session"]["session_id"] == session_id

        replayed = events(frames)
        assert replayed, "a session with history must replay something"
        assert replayed[0]["kind"] == "session.created"
        assert [e["seq"] for e in replayed] == list(range(1, len(replayed) + 1))


def test_attach_from_a_sequence_returns_only_the_tail(client, session_id):
    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={LAPTOP}&last_seq=0"
    ) as ws:
        full = events(read_until(ws, "caught_up"))
    midpoint = full[len(full) // 2]["seq"]

    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={PHONE}&last_seq={midpoint}"
    ) as ws:
        tail = events(read_until(ws, "caught_up"))

    assert all(e["seq"] > midpoint for e in tail)


def test_no_event_is_lost_between_replay_and_live(client, session_id):
    """The handshake race: subscribe first, replay second, dedupe the overlap.

    Input is submitted *while* the handshake is in flight. Every sequence from
    the client's starting point to the head must appear exactly once, with no
    gap -- a gap here is an event a resuming device would never see.
    """
    control = client.control
    control.leases.acquire(session_id, LAPTOP)

    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={LAPTOP}&last_seq=0"
    ) as ws:
        client.post(
            f"/v1/sessions/{session_id}/input",
            json={"text": "typed during the handshake", "device": LAPTOP},
        )
        frames = read_until(ws, "caught_up")
        seen = [e["seq"] for e in events(frames)]

        # Drain whatever the live tail delivers for the same input.
        for _ in range(6):
            frame = ws.receive_json()
            if frame.get("t") == "event":
                seen.append(frame["event"]["seq"])
            if any(
                f.get("t") == "event"
                and f["event"]["payload"].get("text") == "echo: typed during the handshake"
                for f in [frame]
            ):
                break

    assert len(seen) == len(set(seen)), f"an event was delivered twice: {seen}"
    assert seen == list(range(1, max(seen) + 1)), f"a sequence gap appeared: {seen}"


def test_attaching_to_an_unknown_session_is_reported(client):
    with client.websocket_connect("/v1/sessions/ses_nope/attach?device=d") as ws:
        assert ws.receive_json()["t"] == "error"


# -- driving over the socket ---------------------------------------------


def test_lease_and_input_over_the_socket(client, session_id):
    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={LAPTOP}&last_seq=0"
    ) as ws:
        read_until(ws, "caught_up")
        ws.send_text(json.dumps({"t": "lease", "action": "acquire"}))
        lease = read_until(ws, "lease")[-1]
        assert lease["outcome"] == "granted"
        assert lease["holder"] == LAPTOP

        ws.send_text(json.dumps({"t": "input", "text": "hello", "token": lease["token"]}))
        frames = []
        for _ in range(12):
            frames.append(ws.receive_json())
            if any(
                f.get("t") == "event" and f["event"]["payload"].get("text") == "echo: hello"
                for f in frames
            ):
                break
        assert any(
            f.get("t") == "event" and f["event"]["payload"].get("text") == "echo: hello"
            for f in frames
        )


def test_a_non_driver_is_told_it_cannot_drive(client, session_id):
    client.control.leases.acquire(session_id, LAPTOP)
    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={PHONE}&last_seq=0"
    ) as ws:
        read_until(ws, "caught_up")
        ws.send_text(json.dumps({"t": "input", "text": "not mine to send"}))
        assert read_until(ws, "denied")[-1]["t"] == "denied"


def test_two_devices_both_see_the_same_events(client, session_id):
    """Multi-device read-along falls out of the same mechanism."""
    control = client.control
    control.leases.acquire(session_id, LAPTOP)

    with client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={LAPTOP}&last_seq=0"
    ) as a, client.websocket_connect(
        f"/v1/sessions/{session_id}/attach?device={PHONE}&last_seq=0"
    ) as b:
        read_until(a, "caught_up")
        read_until(b, "caught_up")
        client.post(
            f"/v1/sessions/{session_id}/input",
            json={"text": "seen by both", "device": LAPTOP},
        )
        for ws in (a, b):
            found = False
            for _ in range(8):
                frame = ws.receive_json()
                if (
                    frame.get("t") == "event"
                    and frame["event"]["payload"].get("text") == "seen by both"
                ):
                    found = True
                    break
            assert found


# -- REST ----------------------------------------------------------------


def test_health_and_providers(client):
    assert client.get("/health").json()["ok"] is True
    names = {p["name"] for p in client.get("/v1/providers").json()["providers"]}
    assert "local" in names


def test_sessions_listing(client, session_id):
    rows = client.get("/v1/sessions").json()["sessions"]
    assert any(r["session_id"] == session_id for r in rows)


def test_events_endpoint_paginates(client, session_id):
    body = client.get(f"/v1/sessions/{session_id}/events?after=2&limit=3").json()
    assert len(body["events"]) <= 3
    assert all(e["seq"] > 2 for e in body["events"])


def test_input_without_the_lease_is_409_not_403(client, session_id):
    """The caller is known, just not the driver -- a conflict, not a forbid."""
    response = client.post(
        f"/v1/sessions/{session_id}/input", json={"text": "hi", "device": PHONE}
    )
    assert response.status_code == 409


def test_invalid_spec_is_rejected_with_a_reason(client):
    response = client.post(
        "/v1/sessions", json={"spec": "not: a valid spec", "provider": "local"}
    )
    assert response.status_code == 422
    assert "invalid spec" in response.json()["detail"]


def test_a_committed_secret_is_refused_at_the_api(client):
    """The spec validator's rule holds over HTTP too."""
    bad = ECHO_SPEC + "\n  secrets:\n    - {name: TOK, from: ghp_literalsecret}\n"
    response = client.post("/v1/sessions", json={"spec": bad, "provider": "local"})
    assert response.status_code == 422
    assert "not a reference" in response.json()["detail"]


def test_the_phone_client_is_served(client):
    """Assert on something only the REAL page has.

    The previous version checked for "Continuum", which the not-bundled
    placeholder also contains -- so it passed for months while the server
    served a stub and the phone client was unreachable.
    """
    page = client.get("/")
    assert page.status_code == 200
    assert "Web client not bundled" not in page.text
    assert 'id="pairing"' in page.text, "the real PWA markup should be served"
    assert "continuum.deviceToken" in page.text
    assert client.get("/manifest.webmanifest").status_code == 200
