"""The relay: reaching a control plane that is behind NAT.

The problem it solves is mundane and fatal. Your phone is on cellular, your work
machine is behind a router and a corporate firewall, and no amount of good
protocol design lets the phone open a socket to it.

So neither side accepts connections. **Both dial out** to a relay, which pastes
the two halves together:

    laptop  ──outbound──►  relay  ◄──outbound──  phone

The host end (:class:`RelayHost`) runs alongside a control plane, holds one
long-lived WebSocket to the relay, and multiplexes everything back onto loopback
requests to its own control plane. So the relay needs no knowledge of Continuum's
API: it forwards opaque frames, and the control plane it reaches is the same one
you would have reached directly.

What the relay can see
----------------------
**Everything.** This is a forwarding proxy, not an end-to-end encrypted channel.
The relay operator can read session transcripts and driver input. Run your own,
or put one on a host you already trust. Real end-to-end encryption between device
and control plane is not implemented, and nothing here should be read as
implying it.

Pairing
-------
A device-code flow, because typing a URL and a token into a phone is how people
end up pasting credentials into the wrong window:

1. The host asks the relay for a code and shows it to you (``QWER-4821``).
2. You enter it on the phone.
3. The relay hands the phone a device token bound to that host's space.

Codes are short, single-use and short-lived, which is what makes them safe to
read aloud.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

log = logging.getLogger("continuum.relay")

PAIRING_TTL = 300  # seconds
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no look-alikes: read it aloud
HTTP_TIMEOUT = 30.0


def _code() -> str:
    body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{body[:4]}-{body[4:]}"


# --------------------------------------------------------------------------
# Relay server
# --------------------------------------------------------------------------


@dataclass
class Space:
    """One host's presence on the relay, plus the devices paired to it."""

    id: str
    name: str
    socket: WebSocket
    device_tokens: set[str] = field(default_factory=set)
    #: channel id -> queue of frames destined for the device on that channel
    channels: dict[str, asyncio.Queue] = field(default_factory=dict)
    #: request id -> future resolved with the host's HTTP response
    pending_http: dict[str, asyncio.Future] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, frame: dict[str, Any]) -> None:
        async with self.lock:
            await self.socket.send_text(json.dumps(frame))


@dataclass
class Pairing:
    code: str
    space_id: str
    created_at: float

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > PAIRING_TTL


class PairRequest(BaseModel):
    code: str


class RelayState:
    def __init__(self) -> None:
        self.spaces: dict[str, Space] = {}
        self.pairings: dict[str, Pairing] = {}

    def space_for_token(self, token: str) -> Space | None:
        for space in self.spaces.values():
            if token in space.device_tokens:
                return space
        return None

    def sweep(self) -> None:
        for code in [c for c, p in self.pairings.items() if p.expired]:
            self.pairings.pop(code, None)


def create_relay_app(*, host_token: str | None = None) -> FastAPI:
    """The public-facing relay.

    ``host_token`` gates which control planes may register. Without one, anyone
    who can reach the relay can register a space, so it is required in anything
    but a closed network.
    """
    state = RelayState()
    app = FastAPI(title="Continuum relay", version="0.1.0")
    app.state.relay = state

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "spaces": len(state.spaces)}

    # -- host side -------------------------------------------------------

    @app.websocket("/relay/host")
    async def host_socket(websocket: WebSocket) -> None:
        await websocket.accept()
        hello = json.loads(await websocket.receive_text())

        if host_token and not secrets.compare_digest(hello.get("token", ""), host_token):
            await websocket.send_json({"t": "error", "error": "bad host token"})
            await websocket.close(code=4401)
            return

        space = Space(
            id=hello.get("space") or secrets.token_urlsafe(8),
            name=hello.get("name", "host"),
            socket=websocket,
        )
        state.spaces[space.id] = space
        await websocket.send_json({"t": "registered", "space": space.id, "name": space.name})
        log.info("space %s (%s) registered", space.id, space.name)

        try:
            while True:
                frame = json.loads(await websocket.receive_text())
                kind = frame.get("t")

                if kind == "pair":
                    state.sweep()
                    pairing = Pairing(_code(), space.id, time.time())
                    state.pairings[pairing.code] = pairing
                    await websocket.send_json(
                        {"t": "pair", "code": pairing.code, "expires_in": PAIRING_TTL}
                    )

                elif kind == "data":
                    queue = space.channels.get(frame.get("channel", ""))
                    if queue is not None:
                        queue.put_nowait(frame)

                elif kind == "close":
                    queue = space.channels.get(frame.get("channel", ""))
                    if queue is not None:
                        queue.put_nowait({"t": "close"})

                elif kind == "http":
                    future = space.pending_http.pop(frame.get("id", ""), None)
                    if future is not None and not future.done():
                        future.set_result(frame)

        except WebSocketDisconnect:
            log.info("space %s disconnected", space.id)
        except (asyncio.CancelledError, json.JSONDecodeError):
            pass
        finally:
            state.spaces.pop(space.id, None)
            for queue in space.channels.values():
                queue.put_nowait({"t": "close"})

    # -- pairing ---------------------------------------------------------

    @app.post("/relay/pair")
    async def pair(body: PairRequest) -> dict[str, Any]:
        state.sweep()
        # Codes are single-use: popping is the point, not an optimisation.
        pairing = state.pairings.pop(body.code.strip().upper(), None)
        if pairing is None or pairing.expired:
            raise HTTPException(404, "unknown or expired pairing code")
        space = state.spaces.get(pairing.space_id)
        if space is None:
            raise HTTPException(410, "that host is no longer connected")

        token = secrets.token_urlsafe(24)
        space.device_tokens.add(token)
        return {"space": space.id, "name": space.name, "device_token": token}

    # -- device side -----------------------------------------------------

    def _authorize(token: str | None) -> Space:
        if not token:
            raise HTTPException(401, "missing device token")
        space = state.space_for_token(token)
        if space is None:
            raise HTTPException(401, "unknown device token; pair again")
        return space

    @app.api_route(
        "/v1/{path:path}", methods=["GET", "POST", "DELETE", "PUT", "PATCH"]
    )
    async def forward_http(path: str, request: Request) -> JSONResponse:
        """Forward a REST call to the paired control plane."""
        token = request.headers.get("x-continuum-device-token") or request.query_params.get(
            "device_token"
        )
        space = _authorize(token)

        request_id = secrets.token_urlsafe(8)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        space.pending_http[request_id] = future

        body = (await request.body()).decode() or None
        await space.send(
            {
                "t": "http",
                "id": request_id,
                "method": request.method,
                "path": f"/v1/{path}",
                "query": str(request.url.query or ""),
                "body": body,
            }
        )
        try:
            reply = await asyncio.wait_for(future, timeout=HTTP_TIMEOUT)
        except TimeoutError as exc:
            space.pending_http.pop(request_id, None)
            raise HTTPException(504, "the paired host did not respond") from exc

        return JSONResponse(
            content=json.loads(reply.get("body") or "null"),
            status_code=reply.get("status", 200),
        )

    @app.websocket("/relay/attach")
    async def device_socket(websocket: WebSocket) -> None:
        """Bridge a device WebSocket to the paired control plane."""
        await websocket.accept()
        token = websocket.query_params.get("device_token")
        space = state.space_for_token(token or "")
        if space is None:
            await websocket.send_json({"t": "error", "error": "unknown device token"})
            await websocket.close(code=4401)
            return

        path = websocket.query_params.get("path", "/")
        channel = secrets.token_urlsafe(8)
        queue: asyncio.Queue = asyncio.Queue(1024)
        space.channels[channel] = queue

        await space.send({"t": "open", "channel": channel, "path": path})

        async def to_device() -> None:
            while True:
                frame = await queue.get()
                if frame.get("t") == "close":
                    with contextlib.suppress(Exception):
                        await websocket.close()
                    return
                await websocket.send_text(frame.get("payload", ""))

        async def to_host() -> None:
            while True:
                text = await websocket.receive_text()
                await space.send({"t": "data", "channel": channel, "payload": text})

        pump = asyncio.gather(to_device(), to_host())
        try:
            await pump
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
            pass
        finally:
            pump.cancel()
            space.channels.pop(channel, None)
            with contextlib.suppress(Exception):
                await space.send({"t": "close", "channel": channel})

    # -- the phone client ------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        page = Path(__file__).resolve().parents[4] / "clients" / "web" / "index.html"
        if not page.exists():  # pragma: no cover
            return HTMLResponse("<h1>Continuum relay</h1>")
        return HTMLResponse(page.read_text())

    return app


# --------------------------------------------------------------------------
# Host connector
# --------------------------------------------------------------------------


class RelayHost:
    """Runs beside a control plane and keeps one outbound link to a relay.

    Everything the relay asks for is re-issued as a loopback request to the
    local control plane, so the relay drives the real API rather than a
    reimplementation of it.
    """

    def __init__(
        self,
        relay_url: str,
        local_url: str = "http://127.0.0.1:8080",
        *,
        name: str = "host",
        token: str = "",
        space: str | None = None,
    ) -> None:
        self.relay_url = relay_url.rstrip("/")
        self.local_url = local_url.rstrip("/")
        self.name = name
        self.token = token
        self.space = space
        self.socket: Any = None
        self._channels: dict[str, asyncio.Task] = {}
        #: channel id -> inbound frames for that channel's bridge
        self._queues: dict[str, asyncio.Queue] = {}
        self.on_code: Any = None

    @property
    def ws_url(self) -> str:
        scheme = "wss" if self.relay_url.startswith("https") else "ws"
        return f"{scheme}://{self.relay_url.split('://', 1)[-1]}/relay/host"

    @property
    def local_ws(self) -> str:
        scheme = "wss" if self.local_url.startswith("https") else "ws"
        return f"{scheme}://{self.local_url.split('://', 1)[-1]}"

    async def run(self, *, request_code: bool = True) -> None:
        """Connect and serve, reconnecting for as long as we are running."""
        import websockets

        backoff = 1.0
        while True:
            try:
                async with websockets.connect(self.ws_url, max_size=8 * 1024 * 1024) as ws:
                    self.socket = ws
                    backoff = 1.0
                    await ws.send(
                        json.dumps(
                            {"token": self.token, "name": self.name, "space": self.space}
                        )
                    )
                    registered = json.loads(await ws.recv())
                    if registered.get("t") == "error":
                        raise RuntimeError(registered.get("error", "relay refused the host"))
                    self.space = registered["space"]
                    log.info("relayed as space %s", self.space)

                    if request_code:
                        await ws.send(json.dumps({"t": "pair"}))

                    await self._serve(ws)
            except (OSError, RuntimeError, websockets.exceptions.WebSocketException) as exc:
                log.warning("relay link lost (%s); retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def _serve(self, ws: Any) -> None:
        async for raw in ws:
            frame = json.loads(raw)
            kind = frame.get("t")

            if kind == "pair" and self.on_code:
                self.on_code(frame["code"], frame.get("expires_in", PAIRING_TTL))
            elif kind == "open":
                channel = frame["channel"]
                self._channels[channel] = asyncio.create_task(
                    self._bridge(ws, channel, frame["path"])
                )
            elif kind == "data":
                # Delivered into the bridge through its own queue.
                bridge_queue = self._queues.get(frame.get("channel", ""))
                if bridge_queue is not None:
                    bridge_queue.put_nowait(frame.get("payload", ""))
            elif kind == "close":
                task = self._channels.pop(frame.get("channel", ""), None)
                if task is not None:
                    task.cancel()
            elif kind == "http":
                asyncio.create_task(self._forward_http(ws, frame))

    async def _bridge(self, relay_ws: Any, channel: str, path: str) -> None:
        """Pipe one relayed WebSocket to the local control plane."""
        import websockets

        queue: asyncio.Queue = asyncio.Queue(1024)
        self._queues[channel] = queue
        try:
            async with websockets.connect(
                f"{self.local_ws}{path}", max_size=8 * 1024 * 1024
            ) as local:

                async def upstream() -> None:
                    while True:
                        await local.send(await queue.get())

                async def downstream() -> None:
                    async for message in local:
                        await relay_ws.send(
                            json.dumps({"t": "data", "channel": channel, "payload": message})
                        )

                await asyncio.gather(upstream(), downstream())
        except (OSError, asyncio.CancelledError, websockets.exceptions.WebSocketException):
            pass
        finally:
            self._queues.pop(channel, None)
            with contextlib.suppress(Exception):
                await relay_ws.send(json.dumps({"t": "close", "channel": channel}))

    async def _forward_http(self, relay_ws: Any, frame: dict[str, Any]) -> None:
        import httpx

        url = f"{self.local_url}{frame['path']}"
        if frame.get("query"):
            url += f"?{frame['query']}"
        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                response = await client.request(
                    frame.get("method", "GET"),
                    url,
                    content=frame.get("body"),
                    headers={"content-type": "application/json"},
                )
            payload = {"status": response.status_code, "body": response.text}
        except Exception as exc:
            payload = {"status": 502, "body": json.dumps({"detail": str(exc)})}

        with contextlib.suppress(Exception):
            await relay_ws.send(json.dumps({"t": "http", "id": frame["id"], **payload}))

    async def request_code(self) -> None:
        if self.socket is not None:
            await self.socket.send(json.dumps({"t": "pair"}))
