"""The ``local`` provider: run the agent as a subprocess on this machine.

It offers no isolation worth the name, and says so through
:class:`~continuum.providers.base.Capabilities`. It exists for two good reasons:

* it is the zero-dependency path for development and for the test suite, so the
  whole vertical slice is exercisable without a container runtime; and
* having a *second* provider from day one is what keeps the abstraction honest.
  An interface with one implementation is a guess.

Use ``docker`` (or a future microVM provider) for anything running code you did
not write.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import tarfile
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


class PipeChannel:
    """Line channel over a subprocess's stdin/stdout."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    async def send(self, line: str) -> None:
        if self._proc.stdin is None or self._proc.stdin.is_closing():
            raise ProviderError("channel is closed")
        self._proc.stdin.write((line.rstrip("\n") + "\n").encode())
        await self._proc.stdin.drain()

    async def recv(self) -> str | None:
        if self._proc.stdout is None:
            return None
        raw = await self._proc.stdout.readline()
        if not raw:
            return None
        return raw.decode(errors="replace").rstrip("\n")

    async def close(self) -> None:
        if self._proc.stdin is not None and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
        if self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode


class LocalProvider(Provider):
    name = "local"
    version = "0.1.0"
    capabilities = Capabilities(
        network_isolation=False,
        resource_limits=False,
        snapshot=True,
        filesystem_isolation=False,
        isolation_note=(
            "none: the agent runs as an ordinary process with your privileges. "
            "Development only."
        ),
    )

    def __init__(self, root: Path | str | None = None) -> None:
        #: Where instance working directories live.
        self.root = Path(root) if root else Path(".continuum") / "instances"

    # -- planning --------------------------------------------------------

    def resolve(self, env: Environment) -> Resolution:
        """There is no image to pin, so the interpreter is what gets recorded."""
        return Resolution(
            image_digest=None,
            tool_versions={t.name: "unresolved" for t in env.spec.tools.mcp},
            provider_version=self.version,
            warnings=self.preflight(env),
        )

    # -- lifecycle -------------------------------------------------------

    async def create(
        self,
        env: Environment,
        *,
        instance_id: str,
        secrets: dict[str, str] | None = None,
        root: Path | None = None,
    ) -> Handle:
        base = Path(root) if root else self.root
        workdir = (base / instance_id).resolve()
        workdir.mkdir(parents=True, exist_ok=True)

        # Materialise the workspace. 'path' sources are copied rather than
        # symlinked so that a snapshot captures real bytes.
        for item in env.spec.workspace:
            if item.path is not None:
                src = Path(item.path.host).expanduser().resolve()
                dst = workdir / Path(item.path.path).name
                if not src.exists():
                    raise ProviderError(f"workspace source {src} does not exist")
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
            elif item.git is not None:
                src = Path(item.git.url).expanduser().resolve()
                dst = workdir / "repo"
                if src.exists():
                    shutil.copytree(
                        src,
                        dst,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".continuum", "__pycache__", ".venv"),
                    )

        environ = dict(env.spec.runtime.env)
        environ.update(secrets or {})

        return {
            "provider": self.name,
            "instance_id": instance_id,
            "workdir": str(workdir),
            "env": environ,
            "running": False,
        }

    async def start(self, handle: Handle) -> None:
        Path(handle["workdir"]).mkdir(parents=True, exist_ok=True)
        handle["running"] = True

    async def stop(self, handle: Handle) -> None:
        pid = handle.get("pid")
        if pid:
            with _suppress_process_errors():
                os.kill(int(pid), signal.SIGTERM)
        handle["running"] = False

    async def destroy(self, handle: Handle) -> None:
        """Idempotent: destroying an already-gone instance is not an error."""
        await self.stop(handle)
        workdir = handle.get("workdir")
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        handle["destroyed"] = True

    async def status(self, handle: Handle) -> InstanceStatus:
        if handle.get("destroyed"):
            return InstanceStatus.STOPPED
        if not Path(handle.get("workdir", "/nonexistent")).exists():
            return InstanceStatus.STOPPED
        return InstanceStatus.RUNNING if handle.get("running") else InstanceStatus.PENDING

    # -- interaction -----------------------------------------------------

    def _popen_env(self, handle: Handle) -> dict[str, str]:
        environ = os.environ.copy()
        environ.update({k: str(v) for k, v in handle.get("env", {}).items()})
        environ["CONTINUUM_INSTANCE"] = handle["instance_id"]
        environ["CONTINUUM_WORKDIR"] = handle["workdir"]
        return environ

    async def open_channel(self, handle: Handle, argv: list[str]) -> Channel:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=sys.stderr,
            cwd=handle["workdir"],
            env=self._popen_env(handle),
        )
        handle["pid"] = proc.pid
        handle["running"] = True
        return PipeChannel(proc)

    async def exec(self, handle: Handle, argv: list[str]) -> ExecResult:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=handle["workdir"],
            env=self._popen_env(handle),
        )
        out, err = await proc.communicate()
        return ExecResult(
            exit_code=proc.returncode or 0,
            stdout=out.decode(errors="replace"),
            stderr=err.decode(errors="replace"),
        )

    async def put_file(self, handle: Handle, path: str, data: bytes) -> None:
        target = self._resolve_in_workdir(handle, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    async def get_file(self, handle: Handle, path: str) -> bytes:
        target = self._resolve_in_workdir(handle, path)
        if not target.exists():
            raise ProviderError(f"no such file in instance: {path}")
        return target.read_bytes()

    def _resolve_in_workdir(self, handle: Handle, path: str) -> Path:
        """Join ``path`` under the instance workdir, refusing to escape it.

        The supervisor's paths come from a spec, but a spec can come from a
        repo someone else wrote, so ``../../.ssh/id_rsa`` must not resolve.
        """
        workdir = Path(handle["workdir"]).resolve()
        candidate = (workdir / path.lstrip("/")).resolve()
        if candidate != workdir and workdir not in candidate.parents:
            raise ProviderError(f"path {path!r} escapes the instance workdir")
        return candidate

    # -- tier-2 continuity -----------------------------------------------

    async def snapshot(self, handle: Handle, dest: Path) -> dict[str, Any]:
        """Tar the working directory.

        Filesystem state only -- no process memory. See ``docs/continuity.md``
        for why that is enough when the agent is quiesced at an event boundary.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        workdir = Path(handle["workdir"])
        with tarfile.open(dest, "w:gz") as tar:
            if workdir.exists():
                tar.add(workdir, arcname="workdir")
        return {
            "provider": self.name,
            "kind": "filesystem",
            "env": handle.get("env", {}),
            "bytes": dest.stat().st_size,
        }

    async def restore(
        self, artifact: Path, *, instance_id: str, meta: dict[str, Any]
    ) -> Handle:
        workdir = (self.root / instance_id).resolve()
        workdir.parent.mkdir(parents=True, exist_ok=True)
        if workdir.exists():
            shutil.rmtree(workdir)
        workdir.mkdir(parents=True)
        with tarfile.open(artifact, "r:gz") as tar:
            _safe_extract(tar, workdir.parent, expect_prefix="workdir")
        extracted = workdir.parent / "workdir"
        if extracted != workdir:
            if workdir.exists():
                shutil.rmtree(workdir)
            extracted.rename(workdir)
        return {
            "provider": self.name,
            "instance_id": instance_id,
            "workdir": str(workdir),
            "env": meta.get("env", {}),
            "running": False,
        }


def _safe_extract(tar: tarfile.TarFile, dest: Path, *, expect_prefix: str) -> None:
    """Extract, refusing entries that would land outside ``dest``.

    A snapshot bundle may have come from another machine or another person, so
    it is untrusted input: a crafted tar with ``../`` members would otherwise
    write anywhere the process can reach.
    """
    dest = dest.resolve()
    for member in tar.getmembers():
        name = member.name.lstrip("./")
        if not (name == expect_prefix or name.startswith(f"{expect_prefix}/")):
            raise ProviderError(f"snapshot contains unexpected entry {member.name!r}")
        target = (dest / name).resolve()
        if target != dest and dest not in target.parents:
            raise ProviderError(f"snapshot entry {member.name!r} escapes the destination")
        if member.issym() or member.islnk():
            raise ProviderError(f"snapshot contains a link entry {member.name!r}")
    tar.extractall(dest)  # noqa: S202 - every member validated above


class _suppress_process_errors:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: type[BaseException] | None, *rest: object) -> bool:
        return exc_type is not None and issubclass(exc_type, (ProcessLookupError, PermissionError))
