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
from vigil.sandbox.base import OUT, RW, TREE_RO, ExecResult, SandboxCaps, Workspace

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
        workdir = self._host_path(ws, cwd)
        if not workdir.is_dir():
            # Say WHAT was wrong: a bare reason costs a debugging round trip every time.
            raise SandboxUnavailable(
                "no_workspace",
                f"working directory {workdir} does not exist (tree_ro={ws.tree_ro}, patched={ws.patched})",
            )

        # The caller writes `python3 -m pytest ... /w` because that is what the CONTAINER provides:
        # its own interpreter, and a workspace mounted at /w. This sandbox has neither, so both are
        # translated -- the interpreter to the configured one, and any mount-path argument or cwd to
        # the host directory it stands for. Without this, a run degrades with "file or directory not
        # found: /w", which looks like a broken repository rather than a missing mount.
        argv = [self._bind_interpreter(argv[0]), *argv[1:]] if argv else argv
        argv = [self._bind_path(ws, arg) for arg in argv]
        cwd = self._bind_path(ws, str(cwd)) if cwd is not None else None

        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(workdir),
                env=dict(SANDBOX_ENV),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,  # its own process group, so a kill reaches children
            )
        except FileNotFoundError as exc:
            # Every other cannot-run path raises SandboxUnavailable, which the dispatcher
            # catches. A bare FileNotFoundError escapes as an unexpected exception class.
            raise SandboxUnavailable("program_missing", f"{argv[0]}: {exc}") from exc
        timed_out = False
        killed = False
        collector = _OutputCollector(proc, max_output)
        collector.start()
        try:
            out_b, err_b, dropped = await asyncio.wait_for(
                self._wait_then_collect(proc, collector), timeout=timeout_s
            )
        except TimeoutError:
            timed_out = True
            await self._kill(proc)
            # KEEP what the child printed before it was killed. A timeout's traceback is the most
            # useful output there is, and the previous version discarded it while reporting
            # `truncated: False`.
            out_b, err_b, dropped = await collector.stop()
            dropped = True
        except asyncio.CancelledError:
            killed = True
            await self._kill(proc)
            raise
        finally:
            if proc.returncode is None:
                await self._kill(proc)

        stdout = (out_b or b"").decode("utf-8", "replace")
        stderr = (err_b or b"").decode("utf-8", "replace")
        # The reader enforced the cap, so what arrived is already the tail. `truncated` must come
        # from the reader: otherwise 20 MB could be discarded and the flag still said False.
        cut_out = cut_err = False
        return ExecResult(
            argv=list(argv),
            exit_code=None if timed_out else proc.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_s=time.monotonic() - t0,
            timed_out=timed_out,
            truncated=bool(dropped) or cut_out or cut_err,
            killed=killed,
            caps=self.caps(),
        )

    def _bind_path(self, ws: Workspace, value: str) -> str:
        """Rewrite a container mount path inside ONE argument, preserving any suffix.

        Shared by both forms, which is the point: the plain form (`/w/x`) and the `key=/w/x` form
        (`--junitxml=/w/x`) must go through the SAME checks. They did not, and a sandboxed child wrote
        to the real `/tmp` through `--junitxml=/w//tmp/...` -- the absolute suffix replaced the mount
        base entirely, and no `..` test stood in the way on that branch.

        Two refusals, and both are reachable without a single dot:

        * a suffix containing `..` does not survive translation, because the container would resolve
          it inside its own rootfs while `Path(host) / "../.."` points outside the workspace;
        * an ABSOLUTE suffix would replace `host` rather than join it, so it is refused too.
        """
        mounts = {TREE_RO: ws.tree_ro, RW: ws.patched or ws.tree_ro, OUT: ws.out}
        for mount, host in mounts.items():
            # `key=/w/x` -- rewrite only the value part, through the same guard.
            if f"={mount}" in value:
                head, _, tail = value.partition(f"={mount}")
                suffix = tail[1:] if tail.startswith("/") else tail
                rewritten = self._join_mount(mount, host, suffix, whole=value)
                return f"{head}={rewritten}" if suffix else f"{head}={host}"
            if value == mount:
                return str(host)
            if value.startswith(f"{mount}/"):
                return self._join_mount(mount, host, value[len(mount) + 1 :], whole=value)
        return value

    @staticmethod
    def _join_mount(mount: str, host: Any, suffix: str, *, whole: str) -> str:
        """Join a mount-relative suffix onto its host directory, or refuse.

        The refusals are the whole reason this is one function: a `..` would escape the workspace, and
        an absolute suffix would discard the host directory instead of joining it.
        """
        if suffix.startswith("/"):
            raise SandboxUnavailable(
                "path_escape", f"{whole!r} has an absolute suffix; it would replace the mount base"
            )
        if ".." in Path(suffix).parts:
            raise SandboxUnavailable("path_escape", f"{whole!r} escapes the workspace mount {mount!r}")
        return str(Path(host) / suffix) if suffix else str(host)

    def _bind_interpreter(self, program: str) -> str:
        """Replace a bare python name with this sandbox's interpreter."""
        if program in ("python3", "python"):
            return self.python
        return program

    @staticmethod
    def _host_path(ws: Workspace, cwd: str | Path | None) -> Path:
        """Map a mount path the phase names onto the host directory it stands for.

        A phase asks for the CONTAINER path (``/w`` or ``/rw``) because that is what the Docker
        sandbox mounts. This sandbox has no mounts, so the names must be translated -- otherwise
        ``Path("/w")`` does not exist on the host and every run degrades for the wrong reason.
        """
        if cwd is None:
            return Path(ws.patched or ws.tree_ro)
        text = str(cwd)
        if text in (TREE_RO, "/w", "/w/", "."):
            return Path(ws.tree_ro)
        if text in (RW, "/rw", "/rw/"):
            return Path(ws.patched or ws.tree_ro)
        if text in (OUT, "/out", "/out/"):
            return Path(ws.out)
        candidate = Path(text)
        # An absolute path that does not exist here but whose basename matches a mount is a mount
        # path in disguise; a real host path is used as given.
        if candidate.is_absolute() and not candidate.exists():
            for mount in (TREE_RO, RW, OUT):
                # A BOUNDARY check: `startswith` alone made `/windows` a mount path in disguise
                # (`<tree_ro>/indows`), so a command ran in the wrong directory and reported exit 0.
                if text == mount or text.startswith(f"{mount}/"):
                    suffix = text[len(mount) :].lstrip("/")
                    base = {TREE_RO: ws.tree_ro, RW: ws.patched or ws.tree_ro, OUT: ws.out}[mount]
                    return Path(base) / suffix if suffix else Path(base)
        return candidate

    @staticmethod
    async def _wait_then_collect(proc: Any, collector: "_OutputCollector") -> tuple[bytes, bytes, bool]:
        """Wait for the process to exit, then read whatever the collector gathered."""
        await proc.wait()
        return await collector.finish()

    @staticmethod
    async def _kill(proc: Any) -> None:
        """Kill the process group AND every descendant, then give up quietly.

        Killing the process group is not enough: a child that calls `setsid()` starts a new session and
        leaves the group, so a test process could keep running after the sandbox returned -- measured,
        with `kill_all()` reporting nothing to do. Descendants are found by walking `/proc`, which is
        the only way to reach a re-parented process from here.
        """
        import signal

        # Descendants FIRST, while the parent can still tell us who they are. A re-parented process is
        # adopted by init and cannot be found from the child afterwards.
        for pid in _descendants(proc.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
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

    async def read_file(self, ws: Workspace, path: str | Path) -> str | None:
        """Read a file the run produced, by its mount path.

        The verify phase asks for the junit report by the path it told the runner to write, so the
        translation is the same as for argv. Without this, a run reports an exit code but no
        individual cases -- which is the difference between "the suite failed" and "these two tests
        failed".
        """
        target = Path(self._bind_path(ws, str(path)))
        try:
            # Off the event loop: reading a file is blocking, and this runs inside a phase.
            return await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
        except OSError:
            return None

    async def kill_all(self, reason: str = "kill") -> list[Any]:
        """Reap anything still running. Returns what was signalled, so a caller can record it.

        This used to return an empty list claiming the per-exec kill had handled everything -- which
        was untrue for a process that had escaped its group.
        """
        import signal

        killed: list[dict[str, Any]] = []
        for pid in _descendants(os.getpid()):
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append({"pid": pid, "reason": reason})
            except (ProcessLookupError, PermissionError, OSError):
                continue
        return killed

    async def close(self) -> None:
        self._closed = True


def _descendants(root_pid: int) -> list[int]:
    """Every live descendant of ``root_pid``, deepest first.

    `/proc/<pid>/stat` field 4 is the parent pid. A test that calls `setsid()` leaves the process
    group but not the parent chain, so this is how a re-parented child is still reachable.
    """
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:  # noqa: PTH123 - /proc is not a path
                fields = handle.read().decode("utf-8", "replace").rsplit(")", 1)[-1].split()
            parent = int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(parent, []).append(int(entry))

    out: list[int] = []

    def walk(pid: int) -> None:
        for child in children.get(pid, []):
            walk(child)
            out.append(child)

    walk(root_pid)
    return out


class _OutputCollector:
    """Drains both pipes in the background, keeping a bounded TAIL of each.

    `proc.communicate()` buffers everything before a cap is applied, so a cap applied afterwards
    bounded what was REPORTED and not what was allocated: a child printing in a loop cost the parent
    111 MB. This reads in chunks and keeps the newest bytes.

    It is a task rather than a single call so that a TIMEOUT can still read what was collected. The
    previous version returned empty strings on timeout, discarding a failing child's traceback -- the
    one thing a diagnosis needs -- and then reported `truncated: False` while doing it.
    """

    def __init__(self, proc: Any, cap: int) -> None:
        self.cap = cap
        self.dropped = False
        self._out = bytearray()
        self._err = bytearray()
        self._task: asyncio.Task[None] | None = None
        self._proc = proc

    async def _drain(self, stream: Any, into: bytearray) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(65_536)
            if not chunk:
                break
            into.extend(chunk)
            if len(into) > self.cap:
                del into[: len(into) - self.cap]
                self.dropped = True

    async def _run(self) -> None:
        await asyncio.gather(
            self._drain(self._proc.stdout, self._out),
            self._drain(self._proc.stderr, self._err),
        )

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def finish(self) -> tuple[bytes, bytes, bool]:
        """Wait for both pipes to close, then return what was read."""
        if self._task is not None:
            await self._task
        return bytes(self._out), bytes(self._err), self.dropped

    async def stop(self) -> tuple[bytes, bytes, bool]:
        """Give up waiting and return what was collected so far.

        Called on a timeout, AFTER the process group has been killed, so this cannot block for long.
        Whatever the child managed to print is kept: partial evidence beats none.
        """
        if self._task is not None and not self._task.done():
            # The kill closed the pipes, so a brief wait lets the drain finish; if it does not, the
            # bytes already collected are still returned.
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=2)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        return bytes(self._out), bytes(self._err), self.dropped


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


def select_sandbox(
    *, root: Path | None = None, image: str = "vigil/sandbox-py:0.1", settings: Any = None
) -> tuple[Any, str]:
    """Pick the best available sandbox. Returns ``(sandbox, why)``.

    The reason string is what goes in the trace when the answer is a downgrade, so the choice is
    never silent. ``settings`` may LOWER the container's resources (``VIGIL_SANDBOX_*``), never raise them.
    """
    from vigil.sandbox.base import resource_limits
    from vigil.sandbox.docker import DockerSandbox

    if not docker_available():
        return ProcessSandbox(root=root), "docker_unavailable"
    if image and not image_present(image):
        # Deliberately does NOT pull. The image is built by `make sandbox-image`, and a hot-path
        # pull would turn a missing image into an unbounded network wait.
        return ProcessSandbox(root=root), "image_missing"
    return DockerSandbox(image=image, root=root, resources=resource_limits(settings)), "ok"


__all__ = [
    "MAX_OUTPUT",
    "SANDBOX_ENV",
    "ProcessSandbox",
    "docker_available",
    "image_present",
    "select_sandbox",
]
