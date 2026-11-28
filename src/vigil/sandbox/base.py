"""The sandbox contract and its shared pieces (MOD-08 §4).

`Workspace` is the important idea here: the four mounts a container is given, named once so no
caller has to remember which one is writable. The head revision is mounted READ-ONLY, so a test
that tries to modify the code it is being tested against fails rather than silently succeeding.
"""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vigil.util.canon import canon, sha256_hex

#: The flags a container is started with. Hashed into the trace so a reader can see exactly what
#: isolation was requested, rather than trusting a sentence in a document.
CONTAINER_FLAGS: dict[str, Any] = {
    "network": "none",
    "read_only": True,
    "tmpfs": "/tmp:rw,size=64m",
    "user": "1000:1000",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges"],
    "pids_limit": 256,
    "memory": "768m",
    "memory_swap": "1g",
    "cpus": 2,
    "init": True,
}

#: The digest recorded as `flags_digest` in every `sandbox_spawn` event.
FLAGS_DIGEST = sha256_hex(canon(CONTAINER_FLAGS))

#: Where the mounts live inside the box.
TREE_RO = "/w"  # the head revision, read-only
RW = "/rw"  # a writable copy, where a patch is applied
OUT = "/out"  # junit xml, coverage, captured logs
DEPS_RO = "/deps"  # a read-only dependency cache


@dataclass
class SandboxCaps:
    """What this sandbox can do, recorded so a reader knows what a green result means."""

    kind: str = "none"
    network: str = "none"
    memory_mb: int = 0
    cpus: float = 0.0
    pids: int = 0
    read_only_root: bool = False
    user: str = ""
    image: str = ""
    image_digest: str = ""
    flags_digest: str = FLAGS_DIGEST
    isolated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "network": self.network,
            "memory_mb": self.memory_mb,
            "cpus": self.cpus,
            "pids": self.pids,
            "read_only_root": self.read_only_root,
            "user": self.user,
            "image": self.image,
            "image_digest": self.image_digest,
            "flags_digest": self.flags_digest,
            "isolated": self.isolated,
        }


@dataclass
class ExecResult:
    """One command's outcome. `timed_out` is separate from a non-zero exit: they mean different
    things to a diagnosis."""

    argv: list[str]
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    truncated: bool = False
    killed: bool = False
    caps: SandboxCaps | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.killed


@dataclass
class Workspace:
    """The mounts for one run, and the two directories a caller cares about."""

    root: Path
    tree_ro: Path
    rw: Path
    out: Path
    deps: Path | None = None
    #: A copy of the tree that a patch may be applied to.
    patched: Path | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(cls, base: Path, *, tree: Path | None = None) -> "Workspace":
        """Make the four directories, copying the tree into a writable `patched` copy."""
        base = Path(base)
        root = base
        tree_ro = Path(tree) if tree is not None else root / "tree"
        rw = root / "rw"
        out = root / "out"
        patched = rw / "patched"
        for d in (rw, out, patched):
            d.mkdir(parents=True, exist_ok=True)
        if tree_ro.exists() and not any(patched.iterdir()):
            shutil.copytree(tree_ro, patched, dirs_exist_ok=True)
        return cls(root=root, tree_ro=tree_ro, rw=rw, out=out, patched=patched)

    def reset(self) -> None:
        """Throw away the patched copy and take a fresh one from the read-only tree."""
        if self.patched is None or not self.tree_ro.exists():
            return
        shutil.rmtree(self.patched, ignore_errors=True)
        shutil.copytree(self.tree_ro, self.patched, dirs_exist_ok=True)

    def digest(self) -> str:
        """A digest of the tree contents, so a patch can be bound to the exact revision it saw."""
        h = hashlib.sha256()
        for path in sorted(Path(self.tree_ro).rglob("*")):
            if path.is_file():
                h.update(path.relative_to(self.tree_ro).as_posix().encode())
                h.update(path.read_bytes())
        return h.hexdigest()


def clip_output(text: str, limit: int) -> tuple[str, bool]:
    """Bound captured output, keeping the TAIL.

    A failing test's useful line is at the end (the assertion, the traceback summary), so clipping
    the head would throw away the part a diagnosis needs.
    """
    if len(text) <= limit:
        return text, False
    return text[-limit:], True


__all__ = [
    "CONTAINER_FLAGS",
    "DEPS_RO",
    "FLAGS_DIGEST",
    "OUT",
    "RW",
    "TREE_RO",
    "ExecResult",
    "SandboxCaps",
    "Workspace",
    "clip_output",
]
