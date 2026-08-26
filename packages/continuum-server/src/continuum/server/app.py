"""HTTP and WebSocket surface over :class:`~continuum.server.service.ControlPlane`.

The interesting endpoint is ``/v1/sessions/{id}/attach``. Everything else is
plumbing.

The attach handshake, and why its order matters
-----------------------------------------------
The obvious implementation -- replay history, then subscribe to live events --
has a race: anything appended between the last replayed event and the
subscription is lost forever, silently, and only on a busy session. So the order
here is deliberately inverted:

1. **Subscribe first.** The bus starts buffering immediately.
2. **Then replay** from the client's ``last_seq``.
3. **Then drain the subscription**, skipping any sequence already covered by the
   replay.

The overlap is handled by discarding duplicates, which is safe because sequence
numbers are monotonic and gap-free. A gap is not.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from continuum.core.bus import Lagged
from continuum.core.spec import Environment, SpecError
from continuum.providers.registry import available as available_providers
from continuum.providers.registry import get_provider
from fastapi import (
    Body,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .service import ControlPlane, SessionNotFound

log = logging.getLogger("continuum.app")

def _find_web_root() -> Path | None:
    """Locate the bundled phone client.

    Found by searching upward for ``clients/web/index.html`` rather than by
    counting parent directories. The distance from this file to the repo root
    differs between a source checkout, an editable install and a wheel, and an
    off-by-one fails *silently*: the server just serves a placeholder and the
    phone client quietly stops existing. Searching cannot be off by one.
    """
    override = os.environ.get("CONTINUUM_WEB_ROOT")
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "clients" / "web"
        if (candidate / "index.html").is_file():
            return candidate
    return None


WEB_ROOT = _find_web_root()


class CreateSession(BaseModel):
    spec: str = Field(description="The agentenv.yaml document, as text")
    task: str = ""
    provider: str = "local"


class SubmitInput(BaseModel):
    text: str
    device: str
    token: int | None = None


class LeaseAction(BaseModel):
    device: str
    action: str = "acquire"
    confirm: bool = False
    ttl_seconds: int | None = None


def _bearer_token(header: str | None) -> str | None:
    """Pull the token out of ``Authorization: Bearer <token>``, or nothing."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    return value if scheme.lower() == "bearer" and value else None


def _token_matches(supplied: str | None, expected: str) -> bool:
    """Constant-time token comparison that cannot be made to raise.

    ``secrets.compare_digest`` rejects str arguments containing non-ASCII with
    a TypeError, so comparing raw header text would let an unauthenticated
    caller turn a bad token into a 500. Comparing UTF-8 bytes keeps the
    constant-time guarantee and always answers the question asked.
    """
    if not supplied:
        return False
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def create_app(
    control: ControlPlane | None = None,
    *,
    root: str | Path = ".",
    auth_token: str | None = None,
) -> FastAPI:
    control = control or ControlPlane(root)

    if auth_token:
        log.info("bearer-token auth is enabled; /v1/* requires it")
    else:
        # Not an error -- this is the default for local dev -- but it is the
        # one line most likely to matter if this process ends up reachable
        # from somewhere it shouldn't.
        log.warning(
            "no auth token configured (CONTINUUM_AUTH_TOKEN); /v1/* accepts "
            "requests from anyone who can reach this process"
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        # Stop every supervisor subprocess on the way out; otherwise a restart
        # leaves orphaned agents holding their sandboxes open.
        await control.shutdown()

    app = FastAPI(
        title="Continuum control plane",
        version="0.1.0",
        summary="Portable, resumable environments for AI agents",
        lifespan=lifespan,
    )
    app.state.control = control

    @app.middleware("http")
    async def _require_bearer_token(request: Request, call_next: Any) -> Any:
        # /health is deliberately exempt -- load balancers and `docker
        # healthcheck` hit it, and it has nothing worth protecting. Everything
        # else under /v1/ (including the phone client's own API calls) is in
        # scope. The attach WebSocket is a different ASGI scope type and never
        # passes through HTTP middleware, so it is checked separately below.
        if auth_token and request.url.path.startswith("/v1/"):
            supplied = _bearer_token(request.headers.get("authorization"))
            if not _token_matches(supplied, auth_token):
                return JSONResponse({"detail": "missing or invalid bearer token"}, status_code=401)
        return await call_next(request)

    # -- meta ------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "sessions": len(control.list_sessions())}

    @app.get("/v1/providers")
    async def providers() -> dict[str, Any]:
        out = []
        for name in available_providers():
            impl = get_provider(name)
            out.append(
                {
                    "name": name,
                    "version": impl.version,
                    "isolation": impl.capabilities.isolation_note,
                    "snapshot": impl.capabilities.snapshot,
                    "network_isolation": impl.capabilities.network_isolation,
                }
            )
        return {"providers": out}

    # -- sessions --------------------------------------------------------

    @app.get("/v1/sessions")
    async def list_sessions() -> dict[str, Any]:
        return {"sessions": control.list_sessions()}

    @app.post("/v1/sessions", status_code=201)
    async def create_session(body: CreateSession) -> dict[str, Any]:
        try:
            env = Environment.from_yaml(body.spec)
        except SpecError as exc:
            raise HTTPException(422, f"invalid spec: {exc}") from exc
        runner = await control.create_session(
            env, task=body.task, provider=body.provider
        )
        await runner.wait_started(timeout=30)
        return runner.describe()

    @app.get("/v1/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        try:
            return control.describe(session_id)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/v1/sessions/{session_id}/events")
    async def get_events(
        session_id: str,
        after: int = Query(0, ge=0),
        limit: int = Query(500, ge=1, le=5000),
    ) -> dict[str, Any]:
        events = control.replay(session_id, after, limit)
        return {
            "events": [e.model_dump(mode="json") for e in events],
            "head": control.journal.head(session_id),
        }

    @app.post("/v1/sessions/{session_id}/input")
    async def submit_input(session_id: str, body: SubmitInput) -> dict[str, Any]:
        try:
            stored = await control.submit_input(
                session_id, body.text, device=body.device, token=body.token
            )
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            # 409, not 403: the caller is authenticated, just not the driver.
            raise HTTPException(409, str(exc)) from exc
        return {"seq": stored.seq, "id": stored.id}

    @app.post("/v1/sessions/{session_id}/lease")
    async def lease(session_id: str, body: LeaseAction) -> dict[str, Any]:
        try:
            decision = await control.lease_action(
                session_id,
                body.device,
                body.action,
                confirm=body.confirm,
                ttl_seconds=body.ttl_seconds,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "outcome": decision.outcome.value,
            "reason": decision.reason,
            "holder": decision.lease.holder,
            "token": decision.lease.token,
            "expires_at": (
                decision.lease.expires_at.isoformat() if decision.lease.expires_at else None
            ),
        }

    @app.post("/v1/sessions/{session_id}/snapshot")
    async def snapshot(session_id: str, dest: str = Body(..., embed=True)) -> dict[str, Any]:
        try:
            return await control.snapshot(session_id, dest)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(501, str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(504, str(exc)) from exc

    @app.post("/v1/sessions/{session_id}/move")
    async def move(session_id: str, to_provider: str = Body(..., embed=True)) -> dict[str, Any]:
        try:
            runner = await control.move(session_id, to_provider=to_provider)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(501, str(exc)) from exc
        return runner.describe()

    @app.delete("/v1/sessions/{session_id}")
    async def stop_session(session_id: str) -> dict[str, Any]:
        await control.stop_session(session_id)
        return {"stopped": session_id}

    # -- attach ----------------------------------------------------------

    @app.websocket("/v1/sessions/{session_id}/attach")
    async def attach(websocket: WebSocket, session_id: str) -> None:
        await websocket.accept()

        if auth_token:
            # Browsers cannot set headers on a WebSocket handshake, so the
            # query string is the only way a browser client can present a
            # token; non-browser clients (the CLI, tests) may use either.
            supplied = websocket.query_params.get("token") or _bearer_token(
                websocket.headers.get("authorization")
            )
            if not _token_matches(supplied, auth_token):
                await websocket.send_json({"t": "error", "error": "missing or invalid token"})
                await websocket.close(code=4401)
                return

        device = websocket.query_params.get("device", "dev_anonymous")
        try:
            last_seq = int(websocket.query_params.get("last_seq", "0"))
        except ValueError:
            last_seq = 0

        try:
            control.describe(session_id)
        except SessionNotFound:
            await websocket.send_json({"t": "error", "error": f"no session {session_id}"})
            await websocket.close(code=4404)
            return

        # 1. Subscribe BEFORE replaying -- see the module docstring.
        sub = await control.bus.subscribe(session_id, from_seq=last_seq)
        await control.record_attach(session_id, device, opened=True)

        try:
            await websocket.send_json(
                {
                    "t": "welcome",
                    "session": control.describe(session_id),
                    "device": device,
                    "from_seq": last_seq,
                }
            )

            # 2. Replay history.
            sent_through = last_seq
            for stored in control.replay(session_id, last_seq):
                await websocket.send_json({"t": "event", "event": stored.model_dump(mode="json")})
                sent_through = max(sent_through, stored.seq)

            await websocket.send_json({"t": "caught_up", "seq": sent_through})

            # 3. Drain live events, discarding the replay overlap.
            reader = _reader_task(websocket, control, session_id, device)
            try:
                while True:
                    stored = await sub.get()
                    if stored.seq <= sent_through:
                        continue
                    sent_through = stored.seq
                    await websocket.send_json(
                        {"t": "event", "event": stored.model_dump(mode="json")}
                    )
            finally:
                reader.cancel()
                with contextlib.suppress(Exception):
                    await reader

        except Lagged as exc:
            # The client reconnects from here; the ordinary attach path is the
            # recovery path.
            with contextlib.suppress(Exception):
                await websocket.send_json({"t": "lagged", "last_seq": exc.last_seq})
                await websocket.close(code=4429)
        except (WebSocketDisconnect, asyncio.CancelledError):
            # A client hanging up, or the server shutting down, is ordinary.
            pass
        except Exception:  # pragma: no cover - defensive
            log.exception("attach failed for %s", session_id)
        finally:
            await control.bus.unsubscribe(sub)
            with contextlib.suppress(Exception):
                await control.record_attach(session_id, device, opened=False)

    # -- the phone client ------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if WEB_ROOT is None:  # pragma: no cover - packaging fallback
            return HTMLResponse(
                "<h1>Continuum</h1><p>Web client not bundled. Set CONTINUUM_WEB_ROOT.</p>"
            )
        return HTMLResponse((WEB_ROOT / "index.html").read_text())

    @app.get("/manifest.webmanifest")
    async def manifest() -> JSONResponse:
        return JSONResponse(
            {
                "name": "Continuum",
                "short_name": "Continuum",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0b0f14",
                "theme_color": "#0b0f14",
                "icons": [],
            }
        )

    return app


def _reader_task(
    websocket: WebSocket, control: ControlPlane, session_id: str, device: str
) -> Any:
    """Handle client->server frames concurrently with the event stream."""

    async def run() -> None:
        while True:
            try:
                raw = await websocket.receive_text()
            except (WebSocketDisconnect, RuntimeError):
                return
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue

            kind = frame.get("t")
            try:
                if kind == "input":
                    await control.submit_input(
                        session_id,
                        frame.get("text", ""),
                        device=device,
                        token=frame.get("token"),
                    )
                elif kind == "lease":
                    decision = await control.lease_action(
                        session_id,
                        device,
                        frame.get("action", "acquire"),
                        confirm=bool(frame.get("confirm")),
                    )
                    await websocket.send_json(
                        {
                            "t": "lease",
                            "outcome": decision.outcome.value,
                            "reason": decision.reason,
                            "holder": decision.lease.holder,
                            "token": decision.lease.token,
                        }
                    )
                elif kind == "ping":
                    await websocket.send_json({"t": "pong"})
            except PermissionError as exc:
                with contextlib.suppress(Exception):
                    await websocket.send_json({"t": "denied", "reason": str(exc)})
            except SessionNotFound as exc:
                with contextlib.suppress(Exception):
                    await websocket.send_json({"t": "error", "error": str(exc)})

    return asyncio.create_task(run())


app = None  # populated by `continuum serve`
