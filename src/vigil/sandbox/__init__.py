"""Where untrusted head-revision code runs.

Three implementations, chosen by what is available, all satisfying the same protocol:

* `DockerSandbox`  -- the hardened container. Preferred, and the only one that isolates.
* `ProcessSandbox` -- a plain subprocess, used when the image or the daemon is missing.
* `RecordedSandbox` -- replays a recorded run, for the keyless judge path.

The fallback is not a quiet downgrade: the run records `degraded{capability:"verify"}` and the
review says the tests were NOT run in isolation. A claim of isolation that is not true is worse than
saying there was none.
"""

from vigil.sandbox.base import ExecResult, SandboxCaps, Workspace
from vigil.sandbox.docker import DockerSandbox
from vigil.sandbox.process import ProcessSandbox, select_sandbox

__all__ = [
    "DockerSandbox",
    "ExecResult",
    "ProcessSandbox",
    "SandboxCaps",
    "Workspace",
    "select_sandbox",
]
