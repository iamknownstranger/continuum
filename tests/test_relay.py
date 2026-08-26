"""The relay, end to end over real sockets.

The claim under test: a device that has **no route to the control plane** can
still drive a session, because both ends dial out to a relay in the middle.

So the test runs three separate servers on three ports and is careful to make
the "phone" talk only to the relay:

    control plane (:8301)  ◄──outbound── relay host connector
                                              │
                             relay (:8302) ◄──┘
                                    ▲
                                    └── "phone" (talks here and nowhere else)
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
import uvicorn
import websockets
from continuum.server.app import create_app
from continuum.server.relay import RelayHost, create_relay_app
from continuum.server.service import ControlPlane

from .conftest import ECHO_SPEC

pytestmark = pytest.mark.slow

CONTROL_PORT = 8301
RELAY_PORT = 8302
CONTROL_URL = f"http://127.0.0.1:{CONTROL_PORT}"
RELAY_URL = f"http://127.0.0.1:{RELAY_PORT}"
HOST_TOKEN = "test-host-token"


async def serve(app, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    return server, task


@pytest.fixture()
async def relayed(tmp_path):
    """A control plane, a relay, and a live link between them."""
    control = ControlPlane(tmp_path)
    control_server, control_task = await serve(create_app(control), CONTROL_PORT)
    relay_server, relay_task = await serve(
        create_relay_app(host_token=HOST_TOKEN), RELAY_PORT
    )

    codes: list[str] = []
    connector = RelayHost(RELAY_URL, CONTROL_URL, name="test-laptop", token=HOST_TOKEN)
    connector.on_code = lambda code, _ttl: codes.append(code)
    link = asyncio.create_task(connector.run())

    for _ in range(100):
        if codes:
            break
        await asyncio.sleep(0.05)
    assert codes, "the host never received a pairing code"

    try:
        yield control, connector, codes[0]
    finally:
        link.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await link
        await control.shutdown()
        for server, task in ((control_server, control_task), (relay_server, relay_task)):
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, 5)


async def pair(code: str) -> dict:
    async with httpx.AsyncClient(base_url=RELAY_URL, timeout=15) as http:
        response = await http.post("/relay/pair", json={"code": code})
        response.raise_for_status()
        return response.json()


# -- pairing -------------------------------------------------------------


async def test_the_host_registers_and_gets_a_pairing_code(relayed):
    _, connector, code = relayed
    assert connector.space
    assert len(code) == 9 and code[4] == "-", "codes are meant to be read aloud"


async def test_a_code_pairs_a_device(relayed):
    _, _, code = relayed
    paired = await pair(code)
    assert paired["name"] == "test-laptop"
    assert paired["device_token"]


async def test_a_code_is_single_use(relayed):
    """A code someone read over the phone must not stay valid."""
    _, _, code = relayed
    await pair(code)
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await pair(code)
    assert exc.value.response.status_code == 404


async def test_an_unknown_code_is_refused(relayed):
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await pair("ZZZZ-9999")
    assert exc.value.response.status_code == 404


async def test_a_host_without_the_token_is_refused():
    """Otherwise anyone reaching the relay could register a control plane."""
    relay_server, relay_task = await serve(create_relay_app(host_token=HOST_TOKEN), 8303)
    try:
        async with websockets.connect("ws://127.0.0.1:8303/relay/host") as ws:
            await ws.send(json.dumps({"token": "wrong", "name": "impostor"}))
            assert json.loads(await ws.recv())["t"] == "error"
    finally:
        relay_server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(relay_task, 5)


# -- forwarding ----------------------------------------------------------


async def test_rest_calls_reach_the_control_plane_through_the_relay(relayed):
    control, _, code = relayed
    paired = await pair(code)

    # Create a session by talking to the CONTROL PLANE directly...
    async with httpx.AsyncClient(base_url=CONTROL_URL, timeout=60) as direct:
        created = await direct.post(
            "/v1/sessions",
            json={"spec": ECHO_SPEC, "task": "relayed work", "provider": "local"},
        )
        session_id = created.json()["session_id"]

    # ...then find it by talking ONLY to the relay.
    async with httpx.AsyncClient(base_url=RELAY_URL, timeout=30) as via_relay:
        listed = await via_relay.get(
            "/v1/sessions",
            headers={"x-continuum-device-token": paired["device_token"]},
        )
    assert listed.status_code == 200
    assert any(s["session_id"] == session_id for s in listed.json()["sessions"])


async def test_a_device_without_a_token_is_refused(relayed):
    async with httpx.AsyncClient(base_url=RELAY_URL, timeout=15) as via_relay:
        response = await via_relay.get("/v1/sessions")
    assert response.status_code == 401


async def test_a_full_attach_works_through_the_relay(relayed):
    """The headline: replay, take the lease, and drive, over the relay only."""
    control, _, code = relayed
    paired = await pair(code)
    token = paired["device_token"]

    async with httpx.AsyncClient(base_url=CONTROL_URL, timeout=60) as direct:
        created = await direct.post(
            "/v1/sessions",
            json={"spec": ECHO_SPEC, "task": "relayed work", "provider": "local"},
        )
        session_id = created.json()["session_id"]
    await asyncio.sleep(0.8)

    inner = f"/v1/sessions/{session_id}/attach?device=dev_phone&last_seq=0"
    url = (
        f"ws://127.0.0.1:{RELAY_PORT}/relay/attach"
        f"?device_token={token}&path={httpx.URL(inner)}"
    )

    async with websockets.connect(url, max_size=8 * 1024 * 1024) as ws:
        # Replay arrives through the relay.
        events = []
        async with asyncio.timeout(20):
            while True:
                frame = json.loads(await ws.recv())
                if frame.get("t") == "event":
                    events.append(frame["event"])
                if frame.get("t") == "caught_up":
                    break
        assert any(e["payload"].get("text") == "working on: relayed work" for e in events)

        # Take the lease through the relay.
        await ws.send(json.dumps({"t": "lease", "action": "acquire"}))
        async with asyncio.timeout(20):
            while True:
                frame = json.loads(await ws.recv())
                if frame.get("t") == "lease":
                    break
        assert frame["outcome"] == "granted"
        assert frame["holder"] == "dev_phone"

        # Drive through the relay, and see the agent answer through it.
        await ws.send(json.dumps({"t": "input", "text": "hello via relay"}))
        async with asyncio.timeout(20):
            while True:
                frame = json.loads(await ws.recv())
                if (
                    frame.get("t") == "event"
                    and frame["event"]["payload"].get("text") == "echo: hello via relay"
                ):
                    break

    # And the control plane really did record it.
    assert any(
        e.payload.get("text") == "echo: hello via relay"
        for e in control.replay(session_id)
    )
