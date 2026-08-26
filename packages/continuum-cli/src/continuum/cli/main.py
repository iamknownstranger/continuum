"""``continuum`` -- the command line.

Verbs follow the Terraform shape where the analogy holds (``init``, ``plan``,
``apply``, ``destroy``) and diverge where agent environments genuinely differ
(``run``, ``attach``, ``snapshot``, ``move``). Anything that talks to a session
goes through the control plane, so the same command works against a local
control plane or a shared one via ``--server``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import typer
from continuum.core.lock import LOCK_FILENAME, Lockfile
from continuum.core.spec import API_VERSION, Environment, SpecError, json_schema
from continuum.providers.reconcile import apply as apply_env
from continuum.providers.reconcile import destroy as destroy_env
from continuum.providers.reconcile import plan as plan_env
from continuum.providers.registry import available as available_providers
from continuum.providers.registry import get_provider
from continuum.server.service import ControlPlane, SessionNotFound
from rich.console import Console
from rich.syntax import Syntax
from rich.table import Table

from .attach import AttachClient
from .device import device_identity

app = typer.Typer(
    name="continuum",
    help="Portable, resumable environments for AI agents.",
    no_args_is_help=True,
    add_completion=False,
)
session_app = typer.Typer(help="Work with running sessions.", no_args_is_help=True)
app.add_typer(session_app, name="session")

console = Console()
err = Console(stderr=True)

SPEC_FILENAME = "agentenv.yaml"

TEMPLATE = f"""apiVersion: {API_VERSION}
kind: Environment
metadata:
  name: {{name}}
spec:
  runtime:
    image: python:3.11-slim
    workdir: /work
    resources: {{{{cpu: 2, memory: 2Gi, disk: 10Gi}}}}

  # Default-deny. An agent that can reach anything is a liability.
  # Note: an allowlist needs a filtering proxy, which this build does not
  # ship -- `continuum plan` will tell you if a policy is unenforced.
  network:
    egress: deny

  # Secrets are references, never values, so this file is safe to commit.
  # secrets:
  #   - {{{{name: GH_TOKEN, from: 'env://GH_TOKEN'}}}}

  # Bind logical roles to concrete models. Swapping Claude for a local
  # vLLM is an edit here, not a code change.
  models:
    planner:
      provider: anthropic
      model: claude-opus-5
      api_key: 'env://ANTHROPIC_API_KEY'

  agent:
    # 'echo' needs no model and is good for a first run.
    # 'llm' drives a conversation through the gateway above.
    adapter: echo
"""


def _load_spec(path: Path) -> Environment:
    try:
        return Environment.load(path)
    except SpecError as exc:
        err.print(f"[bold red]spec error[/bold red] in {path}:\n  {exc}")
        raise typer.Exit(2) from exc


def _spec_path(file: Path | None) -> Path:
    path = file or Path(SPEC_FILENAME)
    if not path.exists():
        err.print(
            f"[bold red]no {path}[/bold red]\nRun [bold]continuum init[/bold] to create one."
        )
        raise typer.Exit(2)
    return path


# --------------------------------------------------------------------------
# Environment lifecycle
# --------------------------------------------------------------------------


@app.command()
def init(
    name: str = typer.Option("my-agent", "--name", "-n", help="Environment name."),
    file: Path = typer.Option(Path(SPEC_FILENAME), "--file", "-f"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing spec."),
) -> None:
    """Write a starter ``agentenv.yaml``."""
    if file.exists() and not force:
        err.print(f"[yellow]{file} already exists; pass --force to overwrite.[/yellow]")
        raise typer.Exit(1)
    file.write_text(TEMPLATE.format(name=name))
    console.print(f"[green]wrote {file}[/green]")
    console.print("Next: [bold]continuum plan[/bold], then [bold]continuum run[/bold].")


@app.command()
def validate(file: Path = typer.Option(None, "--file", "-f")) -> None:
    """Check a spec and print its digest."""
    path = _spec_path(file)
    env = _load_spec(path)
    console.print(f"[green]{path} is valid[/green]")
    console.print(f"  environment: {env.metadata.name}")
    console.print(f"  digest:      {env.digest()}")
    console.print(f"  adapter:     {env.spec.agent.adapter}")
    for role, binding in env.spec.models.items():
        # Square brackets are rich markup; a role name inside them would be
        # parsed as a style tag and silently dropped.
        console.print(f"  model {role}: {binding.provider}/{binding.model}")


@app.command()
def plan(
    file: Path = typer.Option(None, "--file", "-f"),
    provider: str = typer.Option("local", "--provider", "-p"),
) -> None:
    """Show what ``apply`` would do, and what the provider cannot enforce."""
    env = _load_spec(_spec_path(file))
    pending = plan_env(env, provider=provider)

    colour = {"create": "green", "replace": "yellow", "noop": "dim", "destroy": "red"}[
        pending.action.value
    ]
    console.print(
        f"[{colour}]{pending.action.value}[/{colour}] "
        f"{pending.environment} on [bold]{provider}[/bold]"
    )
    for reason in pending.reasons:
        console.print(f"  [dim]-[/dim] {reason}")

    impl = get_provider(provider)
    console.print(f"\n[dim]isolation: {impl.capabilities.isolation_note}[/dim]")

    if pending.warnings:
        console.print("\n[bold yellow]warnings[/bold yellow]")
        for warning in pending.warnings:
            console.print(f"  [yellow]![/yellow] {warning}")

    console.print("\n[bold]would lock[/bold]")
    for key, value in _summarize_lock(pending.lock).items():
        console.print(f"  {key}: {value}")


def _summarize_lock(lock: Lockfile) -> dict[str, Any]:
    return {
        "image": (lock.image.digest or lock.image.ref) if lock.image else "-",
        "models": ", ".join(f"{m.role}={m.provider}/{m.model}" for m in lock.models) or "-",
        "tools": ", ".join(t.name for t in lock.tools) or "-",
    }


@app.command()
def apply(
    file: Path = typer.Option(None, "--file", "-f"),
    provider: str = typer.Option("local", "--provider", "-p"),
) -> None:
    """Realise the environment and write ``continuum.lock``."""
    env = _load_spec(_spec_path(file))
    instance = asyncio.run(apply_env(env, provider=provider))
    console.print(f"[green]instance {instance.id}[/green] ({instance.status.value})")
    console.print(f"[dim]wrote {LOCK_FILENAME}[/dim]")


@app.command()
def destroy(
    file: Path = typer.Option(None, "--file", "-f"),
    provider: str = typer.Option("local", "--provider", "-p"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation."),
) -> None:
    """Tear down every instance of this environment on a provider."""
    env = _load_spec(_spec_path(file))
    if not yes:
        typer.confirm(
            f"Destroy all {env.metadata.name} instances on {provider}?", abort=True
        )
    destroyed = asyncio.run(destroy_env(env.metadata.name, provider=provider))
    if destroyed:
        console.print(f"[green]destroyed {len(destroyed)}[/green]: {', '.join(destroyed)}")
    else:
        console.print("[dim]nothing to destroy[/dim]")


@app.command()
def providers() -> None:
    """List installed providers and what each one actually enforces."""
    table = Table("provider", "version", "snapshot", "net iso", "isolation")
    for name in available_providers():
        impl = get_provider(name)
        caps = impl.capabilities
        table.add_row(
            name,
            impl.version,
            "yes" if caps.snapshot else "no",
            "yes" if caps.network_isolation else "no",
            caps.isolation_note,
        )
    console.print(table)


@app.command()
def schema(output: Path = typer.Option(None, "--output", "-o")) -> None:
    """Emit the JSON Schema for ``agentenv.yaml``."""
    text = json.dumps(json_schema(), indent=2)
    if output:
        output.write_text(text + "\n")
        console.print(f"[green]wrote {output}[/green]")
    else:
        console.print(Syntax(text, "json", theme="ansi_dark"))


# --------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------


@app.command()
def run(
    task: str = typer.Argument("", help="What the agent should work on."),
    file: Path = typer.Option(None, "--file", "-f"),
    provider: str = typer.Option("local", "--provider", "-p"),
    server: str = typer.Option(
        None,
        "--server",
        "-s",
        help="Control plane URL. Required for a session that outlives this command.",
    ),
    detach: bool = typer.Option(
        False, "--detach", "-d", help="Start the session and return (needs --server)."
    ),
    token: str = typer.Option(
        None,
        "--token",
        envvar="CONTINUUM_TOKEN",
        help="Bearer token, if the control plane requires one.",
    ),
) -> None:
    """Start an agent session in this environment.

    A session lives inside a control plane process. With ``--server`` the
    session is created there and survives this command exiting -- which is what
    makes it attachable from another device later. Without ``--server`` an
    embedded control plane runs in the foreground and the session ends with it.
    """
    env = _load_spec(_spec_path(file))
    device, _ = device_identity()

    if server:
        _run_on_server(
            env, task=task, provider=provider, server=server, detach=detach, token=token
        )
        return

    if detach:
        # Detaching from an embedded control plane would kill the session the
        # moment this command returned. Say so rather than appearing to work.
        err.print(
            "[bold red]--detach needs --server[/bold red]\n"
            "A session runs inside a control plane process, so detaching from an "
            "embedded one would end it immediately.\n\n"
            "  Terminal 1:  [bold]continuum serve[/bold]\n"
            "  Terminal 2:  [bold]continuum run 'task' --server http://127.0.0.1:8080 -d[/bold]"
        )
        raise typer.Exit(2)

    async def go() -> None:
        from .attach import render

        control = ControlPlane(".")
        runner = await control.create_session(env, task=task, provider=provider)
        await runner.wait_started(timeout=30)
        control.leases.acquire(runner.session_id, device)
        console.print(f"[bold green]session {runner.session_id}[/bold green]")
        console.print("[dim]Ctrl-C ends this session (it is not detachable).[/dim]\n")

        try:
            async with control.bus.listen(runner.session_id) as sub:
                for stored in control.replay(runner.session_id):
                    render(stored.model_dump(mode="json"), console=console, replayed=True)
                while True:
                    stored = await sub.get()
                    render(stored.model_dump(mode="json"), console=console)
        finally:
            await control.shutdown()

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        console.print("\n[yellow]session ended[/yellow]")


def _run_on_server(
    env: Environment,
    *,
    task: str,
    provider: str,
    server: str,
    detach: bool,
    token: str | None = None,
) -> None:
    """Create the session on a control plane, then optionally attach to it."""
    import httpx

    base = server.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.post(
            f"{base}/v1/sessions",
            json={"spec": env.to_yaml(), "task": task, "provider": provider},
            headers=headers,
            timeout=60,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        err.print(f"[bold red]{exc.response.status_code}[/bold red] {exc.response.text}")
        raise typer.Exit(2) from exc
    except httpx.HTTPError as exc:
        err.print(
            f"[bold red]cannot reach {base}[/bold red]: {exc}\n"
            "Is [bold]continuum serve[/bold] running?"
        )
        raise typer.Exit(2) from exc

    info = response.json()
    session_id = info["session_id"]
    console.print(f"[bold green]session {session_id}[/bold green]")

    if detach:
        console.print(
            "[dim]running on the control plane. Pick it up anywhere with:[/dim]\n"
            f"  continuum attach {session_id} --server {base}"
        )
        return

    attach(session_id=session_id, server=base, from_seq=0, observe=False, token=token)


@app.command("ls")
def list_sessions(
    server: str = typer.Option(None, "--server", "-s", help="Control plane URL."),
    token: str = typer.Option(
        None,
        "--token",
        envvar="CONTINUUM_TOKEN",
        help="Bearer token, if the control plane requires one.",
    ),
) -> None:
    """List sessions."""
    rows = _fetch_sessions(server, token)
    if not rows:
        console.print("[dim]no sessions yet[/dim]")
        return
    table = Table("session", "environment", "status", "head", "driver", "task")
    for row in rows:
        table.add_row(
            row["session_id"],
            row["environment"],
            row["status"],
            str(row["head"]),
            row.get("driver") or "-",
            (row.get("task") or "")[:40],
        )
    console.print(table)


def _fetch_sessions(server: str | None, token: str | None = None) -> list[dict[str, Any]]:
    if server:
        import httpx

        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = httpx.get(f"{server.rstrip('/')}/v1/sessions", headers=headers, timeout=10)
        response.raise_for_status()
        return response.json()["sessions"]
    return ControlPlane(".").list_sessions()


@app.command()
def attach(
    session_id: str = typer.Argument(..., help="Session to attach to."),
    server: str = typer.Option(
        "http://127.0.0.1:8080", "--server", "-s", help="Control plane URL."
    ),
    from_seq: int = typer.Option(
        0, "--from", help="Replay from this sequence (0 = the whole session)."
    ),
    observe: bool = typer.Option(
        False, "--observe", help="Attach read-only; do not request the driver lease."
    ),
    token: str = typer.Option(
        None,
        "--token",
        envvar="CONTINUUM_TOKEN",
        help="Bearer token, if the control plane requires one.",
    ),
) -> None:
    """Attach to a running session from this device.

    This is the continuity command: the agent keeps running where it was
    started, and this connects to it. Attaching from a second device and taking
    the lease is a handoff.
    """
    device, label = device_identity()
    client = AttachClient(
        server,
        session_id,
        device,
        last_seq=from_seq,
        console=console,
        drive=not observe,
        token=token,
    )
    console.print(f"[dim]attaching as {label} ({device})[/dim]")
    try:
        asyncio.run(client.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]detached[/yellow] -- the agent is still running.")


@session_app.command("info")
def session_info(session_id: str) -> None:
    """Show one session's state."""
    try:
        info = ControlPlane(".").describe(session_id)
    except SessionNotFound as exc:
        err.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(2) from exc
    for key, value in info.items():
        console.print(f"  {key}: {value}")


@session_app.command("events")
def session_events(
    session_id: str,
    after: int = typer.Option(0, "--after"),
    limit: int = typer.Option(200, "--limit"),
) -> None:
    """Print a session's journal."""
    from .attach import render

    control = ControlPlane(".")
    for stored in control.replay(session_id, after, limit):
        render(stored.model_dump(mode="json"), console=console)


@session_app.command("snapshot")
def session_snapshot(
    session_id: str,
    output: Path = typer.Option(None, "--output", "-o", help="Bundle path."),
) -> None:
    """Quiesce the session and write a portable bundle."""
    dest = output or Path(f"{session_id}.continuum-bundle")
    err.print(
        "[yellow]note:[/yellow] snapshot needs the session running on this "
        "control plane process; see docs/continuity.md"
    )
    control = ControlPlane(".")
    try:
        manifest = asyncio.run(control.snapshot(session_id, dest))
    except (SessionNotFound, NotImplementedError, TimeoutError) as exc:
        err.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(2) from exc
    console.print(f"[green]wrote {dest}[/green] at seq {manifest['at_seq']}")


@session_app.command("restore")
def session_restore(
    bundle: Path = typer.Argument(..., help="Bundle written by `session snapshot`."),
    provider: str = typer.Option(None, "--provider", "-p", help="Restore onto this provider."),
) -> None:
    """Rebuild a session from a bundle on this machine."""
    control = ControlPlane(".")
    runner = asyncio.run(control.restore(bundle, provider=provider))
    console.print(f"[green]restored {runner.session_id}[/green] at seq {runner.head}")


# --------------------------------------------------------------------------
# Serving
# --------------------------------------------------------------------------


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8080, "--port"),
    root: Path = typer.Option(Path("."), "--root", help="State and journal directory."),
    auth_token: str = typer.Option(
        None,
        "--auth-token",
        envvar="CONTINUUM_AUTH_TOKEN",
        help="Bearer token required on every /v1/* request. Unset trusts whoever can reach it.",
    ),
) -> None:
    """Run the control plane, so other devices can attach.

    Bind to 127.0.0.1, or set --auth-token, unless you have put authentication
    in front of this yourself; without one, the control plane trusts whoever
    can reach it.
    """
    import uvicorn
    from continuum.server.app import create_app

    if host not in ("127.0.0.1", "localhost", "::1") and not auth_token:
        err.print(
            f"[bold yellow]warning:[/bold yellow] binding to {host} exposes this control "
            "plane to your network with no authentication. Set --auth-token or "
            "CONTINUUM_AUTH_TOKEN, or put a trusted proxy in front of it."
        )

    console.print(f"[green]control plane on http://{host}:{port}[/green]")
    console.print(f"[dim]phone client: http://{host}:{port}/[/dim]")
    uvicorn.run(
        create_app(root=root, auth_token=auth_token), host=host, port=port, log_level="info"
    )


relay_app = typer.Typer(help="Reach a control plane that is behind NAT.", no_args_is_help=True)
app.add_typer(relay_app, name="relay")


@relay_app.command("serve")
def relay_serve(
    host: str = typer.Option("0.0.0.0", "--host"),  # noqa: S104 - a relay is meant to be public
    port: int = typer.Option(8090, "--port"),
    token: str = typer.Option(
        None,
        "--host-token",
        envvar="CONTINUUM_RELAY_TOKEN",
        help="Shared secret control planes must present to register.",
    ),
) -> None:
    """Run a relay. Put this somewhere both your machine and your phone reach.

    The relay forwards traffic in clear; it is not end-to-end encrypted, so its
    operator can read session transcripts. Run your own.
    """
    import uvicorn
    from continuum.server.relay import create_relay_app

    if not token:
        err.print(
            "[bold yellow]warning:[/bold yellow] no --host-token, so anyone who can reach "
            "this relay can register a control plane on it."
        )
    console.print(f"[green]relay on http://{host}:{port}[/green]")
    uvicorn.run(create_relay_app(host_token=token), host=host, port=port, log_level="info")


@relay_app.command("connect")
def relay_connect(
    relay: str = typer.Argument(..., help="Relay URL, e.g. https://relay.example.com"),
    local: str = typer.Option("http://127.0.0.1:8080", "--local", help="Your control plane."),
    name: str = typer.Option(None, "--name", help="How this host appears when pairing."),
    token: str = typer.Option(None, "--host-token", envvar="CONTINUUM_RELAY_TOKEN"),
) -> None:
    """Link this machine's control plane to a relay and print a pairing code."""
    from continuum.server.relay import RelayHost

    _, label = device_identity()
    connector = RelayHost(relay, local, name=name or label, token=token or "")

    def show(code: str, expires_in: int) -> None:
        console.print(f"\n  pairing code:  [bold green]{code}[/bold green]")
        console.print(f"  [dim]valid for {expires_in // 60} minutes, single use[/dim]")
        console.print(f"  [dim]open {relay} on your phone and enter it[/dim]\n")

    connector.on_code = show
    console.print(f"[green]linking {local} to {relay}[/green]")
    console.print("[dim]Ctrl-C to unlink. Sessions keep running either way.[/dim]")
    try:
        asyncio.run(connector.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]unlinked[/yellow]")


@relay_app.command("pair")
def relay_pair(
    relay: str = typer.Argument(..., help="Relay URL."),
    code: str = typer.Argument(..., help="The pairing code shown by `relay connect`."),
) -> None:
    """Redeem a pairing code and print the device token (for CLI use)."""
    import httpx

    try:
        response = httpx.post(f"{relay.rstrip('/')}/relay/pair", json={"code": code}, timeout=15)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        err.print(f"[bold red]pairing failed:[/bold red] {exc.response.text}")
        raise typer.Exit(2) from exc

    data = response.json()
    console.print(f"[green]paired with {data['name']}[/green]")
    console.print(f"  space:        {data['space']}")
    console.print(f"  device token: {data['device_token']}")


@app.command()
def version() -> None:
    """Print versions."""
    from continuum.core import __version__

    console.print(f"continuum {__version__}")
    console.print(f"python {sys.version.split()[0]}")
    console.print(f"providers: {', '.join(available_providers())}")


if __name__ == "__main__":  # pragma: no cover
    app()
