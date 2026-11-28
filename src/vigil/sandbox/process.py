"""A plain subprocess sandbox, and the logic that chooses which sandbox to use.

This exists for one reason: a machine without a usable image still has to be able to run the tests,
and failing the whole run because Docker is absent would be worse than running them with less
isolation -- **as long as the difference is stated**. So this sandbox reports `isolated: False`, the
run records `degraded{capability:"verify"}`, and the review says the tests were not isolated.

What it does still enforce, because these cost nothing and matter:

* the command runs with a **minimal environment**, not the caller's. A test cannot read
  `ADAPTION_API_KEY` out of the environment because it is not there.
* a **wall-clock timeout** with a kill, so a hanging test cannot hang the run.
* an explicit **argv list**, never a shell string, so nothing is word-split or injected.
* output is bounded and the *tail* kept, because that is where the failure is.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vigil.errors import SandboxUnavailable
from vigil.sandbox.base import ExecResult, SandboxCaps, Workspace, clip_output

if TYPE_CHECKING:
    from vigil.cancel import CancelToken

#: The environment a sandboxed command sees. Deliberately tiny: no keys, no tokens, no HOME that
#: points at real configuration, and no proxy settings that could leak a request off the machine.
SANDBOX_ENV: dict[str, str] = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "PYTHONHASHSEED": "0",
    "LC_ALL": "C.UTF-8",
    "LANG": "C.UTF-8",
    "HOME": "/tmp",
    "TMPDIR": "/tmp",
}

#: Output kept per stream (2 MB, matching the contract).
MAX_OUTPUT = 2_000_000


class ProcessSandbox:
    """Runs commands in a subprocess with a clean environment and a hard timeout."""

    kind = "process"

    def __init__(self, *, root: Path | None = None, python: str | None = None) -> None:
        self.root = Path(root) if root is not None else Path("/tmp")
        self.python = python or "python3"
        self._closed = False

    # -- capabilities ----------------------------------------------------------
    def caps(self, image: str = "") -> SandboxCaps:
        """What this actually provides. `isolated` is False and says so in the trace."""
        return SandboxCaps(
            kind=self.kind,
            network="host",
            memory_mb=0,
            cpus=0.0,
            pids=0,
            read_only_root=False,
            user="",
            image="",
            image_digest="",
            isolated=False,
        )

    # -- lifecycle -------------------------------------------------------------
    async def prepare(self, repo_dir: Path, sha: str) -> Workspace:
        """Make a workspace: a read-only reference tree plus a writable copy."""
        ws = Workspace.create(self.root / "ws", tree=Path(repo_dir))
        ws.meta["sha"] = sha
        ws.meta["kind"] = self.kind
        return ws

    async def exec(
        self,
        ws: Workspace,
        argv: list[str],
        *,
        timeout_s: float,
        cancel: "CancelToken | None" = None,
        max_output: int = MAX_OUTPUT,
        cwd: Path | None = None,
    ) -> ExecResult:
        """Run one command. Never raises for a non-zero exit; raises only when it cannot run."""
        if self._closed:
            raise SandboxUnavailable("closed", "this sandbox has been closed")
        if not argv:
            raise SandboxUnavailable("empty_argv", "no command given")
        if cancel is not None:
            check = getattr(cancel, "check", None)
            if callable(check):
                check()
        workdir = Path(cwd) if cwd is not None else (ws.patched or ws.tree_ro)
        if not workdir.is_dir():
            raise SandboxUnavailable("no_workspace", f"{workdir} is not a directory")

        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            env=dict(SANDBOX_ENV),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True,  # its own process group, so a kill reaches children
        )
        timed_out = False
        killed = False
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            timed_out = True
            await self._kill(proc)
            out_b, err_b = b"", b""
        except asyncio.CancelledError:
            killed = True
            await self._kill(proc)
            raise
        finally:
            if proc.returncode is None:
                await self._kill(proc)

        stdout = (out_b or b"").decode("utf-8", "replace")
        stderr = (err_b or b"").decode("utf-8", "replace")
        stdout, cut_out = clip_output(stdout, max_output)
        stderr, cut_err = clip_output(stderr, max_output)
        return ExecResult(
            argv=list(argv),
            exit_code=None if timed_out else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_s=time.monotonic() - t0,
            timed_out=timed_out,
            truncated=cut_out or cut_err,
            killed=killed,
            caps=self.caps(),
        )

    @staticmethod
    async def _kill(proc: Any) -> None:
        """Kill the process group, then the process, then give up quietly."""
        import signal

        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (TimeoutError, ProcessLookupError):
            pass

    async def kill_all(self, reason: str = "kill") -> list[Any]:
        """No long-lived children to reap here; the per-exec kill already handled it."""
        return []

    async def close(self) -> None:
        self._closed = True


def docker_available() -> bool:
    """True when a Docker CLI and a reachable daemon are both present.

    Kept cheap and synchronous: it is called once, before a run, and a wrong answer only costs the
    fallback.
    """
    import shutil
    import subprocess

    exe = shutil.which("docker")
    if not exe:
        return False
    try:
        proc = subprocess.run(  # noqa: S603 - resolved path, literal args, short timeout
            [exe, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def image_present(image: str) -> bool:
    """True when the image exists locally. NEVER pulls: a pull on the hot path is a hang."""
    import shutil
    import subprocess

    exe = shutil.which("docker")
    if not exe or not image:
        return False
    try:
        proc = subprocess.run(  # noqa: S603 - resolved path, literal args
            [exe, "image", "inspect", image, "--format", "{{.Id}}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def select_sandbox(*, root: Path | None = None, image: str = "vigil/sandbox-py:0.1") -> tuple[Any, str]:
    """Pick the best available sandbox. Returns ``(sandbox, why)``.

    The reason string is what goes in the trace when the answer is a downgrade, so the choice is
    never silent.
    """
    from vigil.sandbox.docker import DockerSandbox

    if not docker_available():
        return ProcessSandbox(root=root), "docker_unavailable"
    if image and not image_present(image):
        # Deliberately does NOT pull. The image is built by `make sandbox-image`, and a hot-path
        # pull would turn a missing image into an unbounded network wait.
        return ProcessSandbox(root=root), "image_missing"
    return DockerSandbox(image=image, root=root), "ok"


__all__ = [
    "MAX_OUTPUT",
    "SANDBOX_ENV",
    "ProcessSandbox",
    "docker_available",
    "image_present",
    "select_sandbox",
]
