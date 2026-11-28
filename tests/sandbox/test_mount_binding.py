"""Regression tests: the mount-path translator must not leak out of the workspace.

The translator rewrites a container mount path (`/w/x`) into the host directory it stands for, because
the process sandbox has no mounts. It had a plain form and a `key=/w/x` form, and only the plain form
was checked. A sandboxed child wrote to the real `/tmp` through `--junitxml=/w//tmp/...`:

* an ABSOLUTE suffix replaced the mount base instead of joining it, and needed no dots at all;
* a `..` suffix was refused in one form and joined in the other.

Both forms now go through one checked join.
"""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path

import pytest

from vigil.errors import SandboxUnavailable
from vigil.sandbox.process import ProcessSandbox

#: A counter so each call gets its own workspace. `Workspace.create` copies the tree into
#: `rw/patched`, and two sandboxes over one directory collide on that copy.
_SEQ = itertools.count()


def _sandbox(tmp_path: Path) -> tuple[ProcessSandbox, object]:
    base = tmp_path / f"s{next(_SEQ)}"
    base.mkdir(parents=True, exist_ok=True)
    tree = base / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "x").write_text("x", encoding="utf-8")
    sandbox = ProcessSandbox(root=base / "box")
    ws = asyncio.run(sandbox.prepare(tree, "a" * 40))
    return sandbox, ws


def _bind(value: str, tmp_path: Path) -> str:
    sandbox, ws = _sandbox(tmp_path)
    return sandbox._bind_path(ws, value)  # noqa: SLF001 - the unit under test


# --------------------------------------------------------------------------- #
# every escape shape is refused, in BOTH forms
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "value",
    [
        "/w/../etc/passwd",  # plain form, a dot-dot suffix
        "--junitxml=/w/../etc/passwd",  # =mount form, a dot-dot suffix -- was NOT refused
        "--junitxml=/w//tmp/escaped.txt",  # =mount form, an ABSOLUTE suffix -- was NOT refused
        "--out=/rw//tmp/escaped.txt",  # same, on the writable copy
        "--junitxml=/w/a/../../etc/passwd",  # a nested dot-dot
    ],
)
def test_a_path_that_escapes_the_workspace_is_refused(value: str, tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailable) as exc:
        _bind(value, tmp_path)
    assert exc.value.reason == "path_escape"


# --------------------------------------------------------------------------- #
# and the legitimate forms must all still work
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("value", "suffix"),
    [
        ("/w", "/tree"),
        ("/w/src", "/tree/src"),
        ("--junitxml=/w/out.xml", "/tree/out.xml"),
        ("/rw/x", "/patched/x"),
        ("/out", "/out"),
    ],
)
def test_a_legitimate_mount_path_is_translated(value: str, suffix: str, tmp_path: Path) -> None:
    got = _bind(value, tmp_path)
    assert got.endswith(suffix), f"{value!r} -> {got!r}, expected it to end with {suffix!r}"
    # and it must stay inside the sandbox's own root
    assert str(tmp_path) in got


def test_a_non_mount_argument_is_left_alone(tmp_path: Path) -> None:
    """/wx and /w2 share a PREFIX with /w but are not mount paths, and must pass through."""
    for value in ("/wx", "/w2", "plain", "--flag", "/tmp/absolute"):
        assert _bind(value, tmp_path) == value


def test_a_double_slash_mount_is_not_treated_as_a_mount(tmp_path: Path) -> None:
    """`//w/x` is a different path; leaving it alone lets it fail safe rather than rebinding it."""
    assert _bind("//w/x", tmp_path) == "//w/x"


def test_the_child_cannot_write_outside_the_workspace(tmp_path: Path) -> None:
    """The end-to-end property: routed through `exec`, the escaped write is refused."""
    sandbox, ws = _sandbox(tmp_path)
    target = tmp_path / "escaped.txt"

    async def attempt() -> object:
        return await sandbox.exec(
            ws,
            ["python3", "-c", "print(1)", f"--junitxml=/w//{str(target).lstrip('/')}"],
            timeout_s=10,
        )

    with pytest.raises(SandboxUnavailable):
        asyncio.run(attempt())
    assert not target.exists(), "nothing may be written outside the workspace"
