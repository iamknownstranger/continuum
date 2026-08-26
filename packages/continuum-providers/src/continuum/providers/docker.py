"""The ``docker`` provider: run the agent in a container.

Driven through the ``docker`` CLI rather than a Python SDK, deliberately. It
keeps the dependency footprint at zero, it works unchanged against Podman via
``CONTINUUM_DOCKER_BIN=podman``, and it means the commands in a bug report are
the commands you can paste into a terminal.

Isolation is a shared kernel -- better than ``local``, and not a substitute for
a microVM when running genuinely untrusted code. :attr:`DockerProvider.
capabilities` states that plainly rather than implying more.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from continuum.core.spec import Environment
from continuum.core.state import InstanceStatus

from .base import (
    Capabilities,
    Channel,
    ExecResult,
    Handle,
    Provider,
    ProviderError,
    Resolution,
)
from .local import PipeChannel

DOCKER_BIN = os.environ.get("CONTINUUM_DOCKER_BIN", "docker")
LABEL = "dev.continuum.instance"


def _container_name(instance_id: str) -> str:
    return f"continuum-{instance_id}"


async def _run(*args: str, check: bool = True, stdin: bytes | None = None) -> ExecResult:
    proc = await asyncio.create_subprocess_exec(
        DOCKER_BIN,
        *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(stdin)
    result = ExecResult(
        exit_code=proc.returncode or 0,
        stdout=out.decode(errors="replace"),
        stderr=err.decode(errors="replace"),
    )
    if check and not result.ok:
        cmd = " ".join(shlex.quote(a) for a in (DOCKER_BIN, *args))
        raise ProviderError(f"{cmd} failed ({result.exit_code}): {result.stderr.strip()}")
    return result


class DockerProvider(Provider):
    name = "docker"
    version = "0.1.0"
    capabilities = Capabilities(
        network_isolation=True,
        resource_limits=True,
        snapshot=True,
        filesystem_isolation=True,
        isolation_note=(
            "container: shared host kernel. Stronger than 'local', weaker than a "
            "microVM. For untrusted code prefer a hardware-virtualised provider."
        ),
    )

    # -- planning --------------------------------------------------------

    def resolve(self, env: Environment) -> Resolution:
        """Pin the image tag to a digest -- the reason the lockfile exists."""
        digest = _resolve_digest_sync(env.spec.runtime.image)
        return Resolution(
            image_digest=digest,
            tool_versions={t.name: "unresolved" for t in env.spec.tools.mcp},
            provider_version=self.version,
            warnings=self.preflight(env),
        )

    def preflight(self, env: Environment) -> list[str]:
        warnings = super().preflight(env)
        net = env.spec.network
        if net.egress.value == "deny" and net.allow:
            # Be explicit rather than silently granting full network access.
            warnings.append(
                "egress allowlists need a filtering proxy, which this build does not "
                f"ship: {', '.join(net.allow)} will NOT be enforced. The container "
                "gets normal bridged networking. Use an empty 'allow' for true "
                "isolation (--network none)."
            )
        return warnings

    # -- lifecycle -------------------------------------------------------

    async def create(
        self,
        env: Environment,
        *,
        instance_id: str,
        secrets: dict[str, str] | None = None,
        root: Path | None = None,
    ) -> Handle:
        spec = env.spec
        image = spec.runtime.image
        await _run("pull", "--quiet", image, check=False)

        # Instance ids are reused across test runs and across a crashed run's
        # leftovers (destroy() may never have gotten to run). --name conflicts
        # are otherwise fatal, so clear the name the way destroy() would.
        name = _container_name(instance_id)
        await _run("rm", "--force", "--volumes", name, check=False)

        args = [
            "create",
            "--label",
            f"{LABEL}={instance_id}",
            "--name",
            name,
            "--workdir",
            spec.runtime.workdir,
            "--memory",
            str(spec.runtime.resources.memory_bytes),
            "--cpus",
            str(spec.runtime.resources.cpu),
            "--interactive",
        ]

        # Default-deny with no allowlist is the one case we can genuinely
        # enforce; preflight() has already warned about the allowlist case.
        if spec.network.egress.value == "deny" and not spec.network.allow:
            args += ["--network", "none"]

        for key, value in spec.runtime.env.items():
            args += ["--env", f"{key}={value}"]
        # Secrets go in via --env at create time. They are not in the spec, not
        # in the lockfile, and never reach the journal.
        for key, value in (secrets or {}).items():
            args += ["--env", f"{key}={value}"]

        for item in spec.workspace:
            if item.path is not None:
                host = Path(item.path.host).expanduser().resolve()
                args += ["--volume", f"{host}:{item.path.path}:{item.path.mode}"]

        args += [image, "sleep", "infinity"]
        result = await _run(*args)
        container_id = result.stdout.strip()

        return {
            "provider": self.name,
            "instance_id": instance_id,
            "container": container_id,
            "workdir": spec.runtime.workdir,
            "image": image,
        }

    async def start(self, handle: Handle) -> None:
        await _run("start", handle["container"])

    async def stop(self, handle: Handle) -> None:
        # --time is a deprecated alias for --timeout on current docker CLIs;
        # use the name that will still exist next release.
        await _run("stop", "--timeout", "5", handle["container"], check=False)

    async def destroy(self, handle: Handle) -> None:
        """Idempotent -- ``--force`` plus unchecked exit covers 'already gone'."""
        await _run("rm", "--force", "--volumes", handle["container"], check=False)
        handle["destroyed"] = True

    async def status(self, handle: Handle) -> InstanceStatus:
        result = await _run(
            "inspect", "--format", "{{.State.Status}}", handle["container"], check=False
        )
        if not result.ok:
            return InstanceStatus.STOPPED
        state = result.stdout.strip()
        return {
            "running": InstanceStatus.RUNNING,
            "created": InstanceStatus.PENDING,
            "paused": InstanceStatus.QUIESCED,
            "exited": InstanceStatus.STOPPED,
            "dead": InstanceStatus.FAILED,
        }.get(state, InstanceStatus.PENDING)

    # -- interaction -----------------------------------------------------

    async def open_channel(self, handle: Handle, argv: list[str]) -> Channel:
        proc = await asyncio.create_subprocess_exec(
            DOCKER_BIN,
            "exec",
            "--interactive",
            "--workdir",
            handle["workdir"],
            handle["container"],
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # PipeChannel only ever reads stdout. A PIPE here that nobody
            # drains fills its OS buffer and deadlocks the supervisor the
            # moment it writes more than ~64KB of stderr; local.py's
            # open_channel avoids exactly this by inheriting stderr instead.
            stderr=sys.stderr,
        )
        return PipeChannel(proc)

    async def exec(self, handle: Handle, argv: list[str]) -> ExecResult:
        return await _run(
            "exec", "--workdir", handle["workdir"], handle["container"], *argv, check=False
        )

    def _abs(self, handle: Handle, path: str) -> str:
        """Resolve a relative path against the instance workdir.

        Callers use relative paths so that one call site works across every
        provider; ``local`` resolves them against its working directory and this
        does the same against the container's.
        """
        return path if path.startswith("/") else f"{handle['workdir'].rstrip('/')}/{path}"

    async def put_file(self, handle: Handle, path: str, data: bytes) -> None:
        """Copy bytes in via a one-entry tar, which is what ``docker cp`` speaks."""
        path = self._abs(handle, path)
        with tempfile.TemporaryDirectory() as tmp:
            tar_path = Path(tmp) / "payload.tar"
            name = Path(path).name
            payload = Path(tmp) / name
            payload.write_bytes(data)
            with tarfile.open(tar_path, "w") as tar:
                tar.add(payload, arcname=name)
            dest_dir = str(Path(path).parent) or "/"
            await _run("cp", "--", str(tar_path), f"{handle['container']}:/tmp/.ctm-put.tar")
            # tar -C refuses to extract into a directory that doesn't exist yet,
            # and unlike the workdir itself (which docker create/start
            # materialises), a nested destination has no reason to already be
            # there -- local.py's put_file makes the same guarantee via mkdir.
            await _run("exec", handle["container"], "mkdir", "-p", dest_dir)
            await _run(
                "exec",
                handle["container"],
                "tar",
                "-xf",
                "/tmp/.ctm-put.tar",
                "-C",
                dest_dir,
            )

    async def get_file(self, handle: Handle, path: str) -> bytes:
        # Deliberately bypasses _run(): its ExecResult.stdout is str, decoded
        # with errors="replace", which is lossy for anything that is not
        # clean UTF-8. The interface promises bytes and local.py hands back
        # exact bytes via read_bytes() -- this needs to match, not just work
        # for the text fixtures the conformance suite happens to use.
        proc = await asyncio.create_subprocess_exec(
            DOCKER_BIN,
            "exec",
            handle["container"],
            "cat",
            self._abs(handle, path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise ProviderError(f"no such file in container: {path}")
        return out

    # -- tier-2 continuity -----------------------------------------------

    async def snapshot(self, handle: Handle, dest: Path) -> dict[str, Any]:
        """Commit the container's filesystem to an image tarball.

        Filesystem only. ``docker commit`` does not capture process memory, and
        this build deliberately does not reach for CRIU: with the agent quiesced
        at a journal event boundary there is no in-flight process state that the
        journal cannot rebuild.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tag = f"continuum-snapshot:{handle['instance_id']}"
        await _run("commit", handle["container"], tag)
        await _run("save", "--output", str(dest), tag)
        await _run("image", "rm", tag, check=False)
        return {
            "provider": self.name,
            "kind": "filesystem",
            "image_tag": tag,
            "workdir": handle["workdir"],
            "bytes": dest.stat().st_size,
        }

    async def restore(
        self, artifact: Path, *, instance_id: str, meta: dict[str, Any]
    ) -> Handle:
        load = await _run("load", "--input", str(artifact))
        tag = meta.get("image_tag") or _parse_loaded_tag(load.stdout)
        if not tag:
            raise ProviderError(f"could not determine image tag from: {load.stdout.strip()}")
        # See create(): the restored instance_id can just as easily collide
        # with a leftover container name.
        name = _container_name(instance_id)
        await _run("rm", "--force", "--volumes", name, check=False)
        result = await _run(
            "create",
            "--label",
            f"{LABEL}={instance_id}",
            "--name",
            name,
            "--workdir",
            meta.get("workdir", "/work"),
            "--interactive",
            tag,
            "sleep",
            "infinity",
        )
        return {
            "provider": self.name,
            "instance_id": instance_id,
            "container": result.stdout.strip(),
            "workdir": meta.get("workdir", "/work"),
            "image": tag,
        }


def _parse_loaded_tag(output: str) -> str | None:
    for line in output.splitlines():
        if "Loaded image:" in line:
            return line.split("Loaded image:", 1)[1].strip()
    return None


def _resolve_digest_sync(image: str) -> str | None:
    """Best-effort digest lookup for the lockfile.

    Returns ``None`` when the daemon is unreachable or the image is not present
    locally: ``plan`` should still work offline, it just cannot pin yet.
    """
    import subprocess

    try:
        proc = subprocess.run(
            [DOCKER_BIN, "inspect", "--format", "{{json .RepoDigests}}", image],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        digests = json.loads(proc.stdout.strip() or "[]")
    except json.JSONDecodeError:
        return None
    if not digests:
        return None
    first = str(digests[0])
    return first.split("@", 1)[1] if "@" in first else first


def docker_available() -> bool:
    """Is there a daemon we can actually talk to? Used to skip tests."""
    import subprocess

    try:
        proc = subprocess.run(
            [DOCKER_BIN, "info"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0
