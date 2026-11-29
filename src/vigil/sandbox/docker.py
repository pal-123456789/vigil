"""The hardened container sandbox (MOD-08 §5, §6.2).

This is the only sandbox that actually isolates, and the flag set below is the reason. Every one of
them was measured to work on this machine before kickoff:

    --network none --read-only --tmpfs /tmp:rw,size=64m --user 1000:1000 --cap-drop ALL
    --security-opt no-new-privileges --pids-limit 256 --memory 768m --memory-swap 1g --cpus 2 --init

Four things follow from that, and each is a safety claim rather than a configuration preference:

* ``--network none`` means a test that phones home fails instead of succeeding quietly.
* ``--read-only`` means the image cannot be modified from inside; only the tmpfs and the two
  writable mounts accept writes.
* ``--user 1000:1000`` means a file written inside is owned by the caller, not root, so a workspace
  does not become root-owned on the host.
* the head revision is mounted **read-only** at ``/w``, so a test cannot modify the code it is being
  tested against.

The container is kept warm and reused with ``docker exec`` rather than started per command: a
`docker run` per test would spend most of its time in container setup.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vigil.errors import Cancelled, SandboxUnavailable
from vigil.sandbox.base import (
    CONTAINER_FLAGS,
    DEPS_RO,
    FLAGS_DIGEST,
    OUT,
    RW,
    TREE_RO,
    ExecResult,
    SandboxCaps,
    Workspace,
    clip_output,
)

if TYPE_CHECKING:
    from vigil.cancel import CancelToken

#: The image the project builds and pins. `VIGIL_DOCKER_IMAGE` may override it.
DEFAULT_IMAGE = "vigil/sandbox-py:0.1"

#: Output kept per stream.
MAX_OUTPUT = 2_000_000


def _docker() -> str:
    exe = shutil.which("docker")
    if not exe:
        raise SandboxUnavailable("docker_missing", "the docker CLI is not on PATH")
    return exe


class DockerSandbox:
    """A hardened, warm container that commands are executed into."""

    kind = "docker"

    def __init__(
        self,
        *,
        image: str = DEFAULT_IMAGE,
        root: Path | None = None,
        name: str = "vigil-sbx",
        resources: dict[str, Any] | None = None,
    ) -> None:
        from vigil.sandbox.base import resource_limits

        self.image = image
        self.root = Path(root) if root is not None else Path("/tmp")
        self.name = name
        #: memory / swap / cpus / pids, lower-only against CONTAINER_FLAGS (sandbox.base.resource_limits).
        self.resources = resources or resource_limits(None)
        self._started = False
        self._closed = False
        self._image_digest = ""
        self._pids: set[int] = set()

    # -- capabilities ----------------------------------------------------------
    def caps(self) -> SandboxCaps:
        """The flags this container was actually started with, for the trace."""
        return SandboxCaps(
            kind=self.kind,
            network=str(CONTAINER_FLAGS["network"]),
            memory_mb=int(self.resources["memory_mb"]),
            cpus=float(self.resources["cpus"]),
            pids=int(self.resources["pids_limit"]),
            read_only_root=bool(CONTAINER_FLAGS["read_only"]),
            user=str(CONTAINER_FLAGS["user"]),
            image=self.image,
            image_digest=self._image_digest,
            flags_digest=FLAGS_DIGEST,
            isolated=True,
        )

    @property
    def started(self) -> bool:
        return self._started

    # -- lifecycle -------------------------------------------------------------
    async def prepare(self, repo_dir: Path, sha: str) -> Workspace:
        """Start the container and return the workspace mounts.

        The image is inspected, never pulled: a pull here would turn a missing image into an
        unbounded network wait in the middle of a run.
        """
        ws = Workspace.create(self.root / "ws", tree=Path(repo_dir))
        ws.meta["sha"] = sha
        if self._started:
            return ws
        digest = await self._inspect_image()
        if digest is None:
            raise SandboxUnavailable(
                "image_missing", f"{self.image} is not present; run `make sandbox-image`"
            )
        self._image_digest = digest
        await self._start(ws)
        self._started = True
        return ws

    async def _inspect_image(self) -> str | None:
        exe = _docker()
        proc = await asyncio.create_subprocess_exec(
            exe,
            "image",
            "inspect",
            self.image,
            "--format",
            "{{.Id}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            return None
        return (out or b"").decode().strip()

    def _argv(self, ws: Workspace, *, exe: str = "docker") -> list[str]:
        """The `docker run` command. Every flag is spelled out so a reader can audit it.

        Deliberately does NOT resolve the docker binary: this is a pure description of the command,
        so it can be inspected and asserted anywhere -- including on a machine, or inside a
        container, that has no docker at all. `_start` is where the binary must really exist.
        """
        argv = [
            exe,
            "run",
            "--detach",
            "--name",
            self.name,
            "--network",
            str(CONTAINER_FLAGS["network"]),
            "--read-only",
            "--tmpfs",
            str(CONTAINER_FLAGS["tmpfs"]),
            "--user",
            str(CONTAINER_FLAGS["user"]),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(self.resources["pids_limit"]),
            "--memory",
            str(self.resources["memory"]),
            "--memory-swap",
            str(self.resources["memory_swap"]),
            "--cpus",
            str(self.resources["cpus"]),
            "--init",
            # The four mounts: the tree read-only, a writable copy, an output dir, and optionally a
            # read-only dependency cache.
            "-v",
            f"{ws.tree_ro}:{TREE_RO}:ro",
            "-v",
            f"{ws.patched}:{RW}:rw",
            "-v",
            f"{ws.out}:{OUT}:rw",
        ]
        if ws.deps is not None and Path(ws.deps).exists():
            argv += ["-v", f"{ws.deps}:{DEPS_RO}:ro"]
        argv += [
            "-w",
            TREE_RO,
            # An empty environment: a test cannot read a key that is not there.
            "-e",
            "PYTHONPATH=/w/src:/rw",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HOME=/tmp",
            self.image,
            "sleep",
            "infinity",
        ]
        return argv

    async def _start(self, ws: Workspace) -> None:
        """Start the warm container. A name collision means a previous one survived; replace it."""
        # THIS is where docker must exist; `_argv` only describes the command.
        exe = _docker()
        await self._rm(self.name)
        proc = await asyncio.create_subprocess_exec(
            *self._argv(ws, exe=exe),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            detail = (err or out or b"").decode("utf-8", "replace").strip()[:300]
            raise SandboxUnavailable("start_failed", detail or "docker run failed")

    async def exec(
        self,
        ws: Workspace,
        argv: list[str],
        *,
        timeout_s: float,
        cancel: "CancelToken | None" = None,
        max_output: int = MAX_OUTPUT,
        cwd: str | Path | None = None,
    ) -> ExecResult:
        """Run one command inside the warm container."""
        if self._closed:
            raise SandboxUnavailable("closed", "this sandbox has been closed")
        if not self._started:
            raise SandboxUnavailable("not_prepared", "call prepare() before exec()")
        if not argv:
            raise SandboxUnavailable("empty_argv", "no command given")
        if cancel is not None:
            check = getattr(cancel, "check", None)
            if callable(check):
                check()

        workdir = str(cwd) if cwd is not None else TREE_RO
        exe = _docker()
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            exe,
            "exec",
            "-w",
            workdir,
            self.name,
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
        timed_out = False
        killed = False
        cancelled = False
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
            await self._kill_container()
            out_b, err_b = b"", b""
        except asyncio.CancelledError:
            killed = True
            cancelled = True
            await self._kill_container()
            out_b, err_b = b"", b""
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

        stdout, cut_out = clip_output((out_b or b"").decode("utf-8", "replace"), max_output)
        stderr, cut_err = clip_output((err_b or b"").decode("utf-8", "replace"), max_output)
        result = ExecResult(
            argv=list(argv),
            exit_code=None if (timed_out or cancelled) else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_s=time.monotonic() - t0,
            timed_out=timed_out,
            truncated=cut_out or cut_err,
            killed=killed,
            caps=self.caps(),
        )
        if cancelled:
            raise Cancelled("sandbox exec cancelled", "cli")
        return result

    async def read_file(self, ws: Workspace, path: str | Path) -> str | None:
        """Read a file the container wrote, by its container path.

        The verify phase asks for the junit report by the path it told the runner to write, so the
        path is used as given -- it is inside the box. Without this method the report was never read
        and every container run recorded `cases: 0`: a green suite with no evidence of what ran.
        """
        if self._closed or not self._started:
            return None
        exe = shutil.which("docker")
        if not exe:
            return None
        proc = await asyncio.create_subprocess_exec(
            exe,
            "exec",
            self.name,
            "cat",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return None
        if proc.returncode != 0 or not out:
            return None
        return out.decode("utf-8", "replace")

    # -- killing ---------------------------------------------------------------
    async def _kill_container(self) -> None:
        """Tier 3: `docker rm -f`. ~0.8 s, so it is the last resort rather than the first."""
        await self._rm(self.name)
        self._started = False

    @staticmethod
    async def _rm(name: str) -> None:
        exe = shutil.which("docker")
        if not exe:
            return
        proc = await asyncio.create_subprocess_exec(
            exe,
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def kill_all(self, reason: str = "kill") -> list[Any]:
        """Stop the container. The run may not continue afterwards; that is the point."""
        await self._kill_container()
        return [{"container": self.name, "reason": reason}]

    async def close(self) -> None:
        self._closed = True
        await self._rm(self.name)
        self._started = False


__all__ = ["DEFAULT_IMAGE", "MAX_OUTPUT", "DockerSandbox"]
