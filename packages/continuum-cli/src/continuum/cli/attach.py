"""The attach client: replay history, follow the tail, drive if you hold the lease.

This is the terminal half of the continuity story, and its job is mostly to
demonstrate that the *protocol* does the work. Attaching is:

    connect -> send last_seq -> receive history -> receive live events

and nothing else. There is no "resume" code path distinct from "connect", which
is why reconnecting after a dropped connection and picking a session up on a new
machine behave identically.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from typing import Any
from urllib.parse import quote

from rich.console import Console
from rich.text import Text

STYLES = {
    "agent.message": "bold cyan",
    "agent.thinking": "dim italic",
    "input.submitted": "bold green",
    "session.started": "yellow",
    "session.finished": "yellow",
    "session.failed": "bold red",
    "session.quiesced": "magenta",
    "session.resumed": "magenta",
    "lease.granted": "bold magenta",
    "lease.revoked": "bold red",
    "lease.requested": "magenta",
    "model.response": "dim blue",
    "snapshot.created": "bold blue",
    "snapshot.restored": "bold blue",
}


def render(ev: dict[str, Any], *, console: Console, replayed: bool = False) -> None:
    """Print one event. Replayed history is dimmed so 'where am I' is obvious."""
    kind = ev.get("kind", "log")
    payload = ev.get("payload") or {}
    seq = ev.get("seq", 0)

    body = (
        payload.get("text")
        or payload.get("message")
        or payload.get("preview")
        or _summarize(kind, payload)
    )
    style = STYLES.get(kind, "white")
    if replayed:
        style = f"dim {style}" if not style.startswith("dim") else style

    line = Text()
    line.append(f"{seq:>5} ", style="dim")
    line.append(f"{kind:<18} ", style=style)
    line.append(str(body), style=style)
    console.print(line)


def _summarize(kind: str, payload: dict[str, Any]) -> str:
    """A readable one-liner for events that carry no display text."""
    if kind.startswith("lease."):
        who = payload.get("device", "?")
        extra = f" (by {payload['by']})" if payload.get("by") else ""
        return f"{who}{extra}"
    if kind == "attach.opened":
        return f"{payload.get('device')} attached"
    if kind == "attach.closed":
        return f"{payload.get('device')} detached"
    if kind == "session.created":
        return f"{payload.get('environment')} on {payload.get('provider')}"
    if kind == "session.started":
        return f"agent started ({payload.get('adapter')})"
    if kind == "session.finished":
        return "agent finished"
    if kind == "session.failed":
        return f"agent failed: {payload.get('error', 'unknown')}"
    if kind in ("session.quiesced", "session.resumed"):
        at = payload.get("at_seq")
        return f"at seq {at}" if at else ""
    if kind == "model.request":
        return f"role={payload.get('role')} messages={payload.get('messages')}"
    if kind == "snapshot.created":
        return f"at seq {payload.get('at_seq')} -> {payload.get('path')}"
    if kind == "snapshot.restored":
        return f"from {payload.get('from_provider')} to {payload.get('to_provider')}"
    return json.dumps(payload)[:120] if payload else ""


class AttachClient:
    """Talks the attach protocol to a control plane over WebSocket."""

    def __init__(
        self,
        url: str,
        session_id: str,
        device: str,
        *,
        last_seq: int = 0,
        console: Console | None = None,
        drive: bool = True,
        token: str | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.session_id = session_id
        self.device = device
        self.last_seq = last_seq
        self.console = console or Console()
        self.drive = drive
        self.token = token
        self.lease_token: int | None = None
        self.holder: str | None = None

    @property
    def ws_url(self) -> str:
        scheme = "wss" if self.url.startswith("https") else "ws"
        host = self.url.split("://", 1)[-1]
        url = (
            f"{scheme}://{host}/v1/sessions/{self.session_id}/attach"
            f"?device={self.device}&last_seq={self.last_seq}"
        )
        if self.token:
            # A WebSocket handshake has no body and browsers cannot set
            # headers on it, so the token travels in the query string here too
            # -- matching how the control plane accepts it.
            url += f"&token={quote(self.token)}"
        return url

    async def run(self, *, follow_input: bool = True) -> None:
        """Attach, with automatic reconnect from the last sequence seen.

        Reconnect is not special-cased: it re-runs the same handshake with an
        updated ``last_seq``, which is the whole point of the design.
        """
        import websockets

        backoff = 1.0
        while True:
            try:
                async with websockets.connect(self.ws_url, max_size=8 * 1024 * 1024) as ws:
                    backoff = 1.0
                    await self._session(ws, follow_input=follow_input)
                    return
            except (OSError, websockets.exceptions.WebSocketException) as exc:
                self.console.print(
                    f"[yellow]connection lost ({exc}); reattaching from seq "
                    f"{self.last_seq} in {backoff:.0f}s[/yellow]"
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def _session(self, ws: Any, *, follow_input: bool) -> None:
        replaying = True
        reader = (
            asyncio.create_task(self._input_loop(ws)) if follow_input else None
        )
        try:
            async for raw in ws:
                frame = json.loads(raw)
                kind = frame.get("t")

                if kind == "welcome":
                    session = frame["session"]
                    self.holder = session.get("driver")
                    self.console.print(
                        f"[bold]attached[/bold] to {session['session_id']} "
                        f"({session['environment']}, {session['status']}) "
                        f"as {self.device}"
                    )
                    if self.holder and self.holder != self.device:
                        self.console.print(
                            f"[yellow]{self.holder} is driving. "
                            "/take to request the lease, /steal to force it.[/yellow]"
                        )

                elif kind == "event":
                    ev = frame["event"]
                    self.last_seq = max(self.last_seq, ev.get("seq", 0))
                    render(ev, console=self.console, replayed=replaying)
                    self._track_lease(ev)

                elif kind == "caught_up":
                    replaying = False
                    self.console.rule(f"[dim]live from seq {frame.get('seq')}[/dim]")
                    if self.drive:
                        await ws.send(json.dumps({"t": "lease", "action": "acquire"}))

                elif kind == "lease":
                    self._report_lease(frame)

                elif kind == "denied":
                    self.console.print(f"[red]{frame.get('reason')}[/red]")

                elif kind == "lagged":
                    # Fall back into the ordinary reconnect path.
                    self.last_seq = frame.get("last_seq", self.last_seq)
                    raise ConnectionResetError("fell behind; reattaching")

                elif kind == "error":
                    self.console.print(f"[bold red]{frame.get('error')}[/bold red]")
                    return
        finally:
            if reader is not None:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader

    def _track_lease(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind", "")
        payload = ev.get("payload") or {}
        if kind == "lease.granted":
            self.holder = payload.get("device")
            if self.holder == self.device:
                self.lease_token = ev.get("seq")
        elif kind in ("lease.released", "lease.revoked", "lease.expired"):
            if payload.get("device") == self.device:
                self.lease_token = None
            if payload.get("device") == self.holder:
                self.holder = None

    def _report_lease(self, frame: dict[str, Any]) -> None:
        outcome = frame.get("outcome")
        if outcome == "granted":
            self.lease_token = frame.get("token")
            self.holder = frame.get("holder")
            self.console.print("[bold magenta]you are driving this session[/bold magenta]")
        else:
            self.console.print(f"[yellow]lease {outcome}: {frame.get('reason')}[/yellow]")

    async def _input_loop(self, ws: Any) -> None:
        """Read the terminal without blocking the event stream."""
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                return
            text = line.rstrip("\n")
            if not text:
                continue

            if text == "/take":
                await ws.send(json.dumps({"t": "lease", "action": "request"}))
            elif text == "/steal":
                await ws.send(json.dumps({"t": "lease", "action": "steal", "confirm": True}))
            elif text == "/release":
                await ws.send(json.dumps({"t": "lease", "action": "release"}))
            elif text in ("/quit", "/detach"):
                await ws.close()
                return
            elif text == "/help":
                self.console.print(
                    "[dim]/take request the lease  /steal force it  "
                    "/release give it up  /detach leave (the agent keeps running)[/dim]"
                )
            else:
                await ws.send(
                    json.dumps({"t": "input", "text": text, "token": self.lease_token})
                )
