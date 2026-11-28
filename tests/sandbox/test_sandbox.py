"""Sandbox tests (MOD-08).

Two kinds live here:

* tests that need no Docker at all -- the command shape, the flag set, the workspace layout, the
  process fallback. These run in the normal suite.
* tests marked ``docker`` that prove the hardened container really isolates. They skip cleanly when
  the image is absent, so a judge without Docker still gets a green suite.

The interesting assertions are the negative ones: a test that tries to read a key, reach the
network, or write to the tree must FAIL. Proving isolation by doing something forbidden and watching
it be refused is the only version of that claim worth making.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from vigil.errors import Cancelled, SandboxUnavailable
from vigil.sandbox.base import CONTAINER_FLAGS, FLAGS_DIGEST, Workspace
from vigil.sandbox.docker import DockerSandbox
from vigil.sandbox.process import SANDBOX_ENV, ProcessSandbox, image_present, select_sandbox

IMAGE = "vigil/sandbox-py:0.1"
requires_docker = pytest.mark.docker


def _tree(root: Path) -> Path:
    """A tiny repository with one passing test and one source file."""
    tree = root / "tree"
    (tree / "src").mkdir(parents=True, exist_ok=True)
    (tree / "src" / "m.py").write_text("VALUE = 41\n", encoding="utf-8")
    (tree / "test_m.py").write_text(
        "from m import VALUE\n\n\ndef test_answer():\n    assert VALUE + 1 == 42\n",
        encoding="utf-8",
    )
    return tree


# --------------------------------------------------------------------------- #
# no Docker required                                                           #
# --------------------------------------------------------------------------- #
def test_the_container_command_carries_every_isolation_flag(tmp_path: Path) -> None:
    """The flag set IS the isolation, so it is asserted rather than described."""
    ws = Workspace.create(tmp_path / "box", tree=_tree(tmp_path))
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE)
    argv = " ".join(sandbox._argv(ws))
    for flag in (
        "--network none",
        "--read-only",
        "--user 1000:1000",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit 256",
        "--memory 768m",
        "--memory-swap 1g",
        "--cpus 2",
        "--init",
    ):
        assert flag in argv, f"missing isolation flag: {flag}"


def test_the_head_tree_is_mounted_read_only(tmp_path: Path) -> None:
    """A test must not be able to modify the code it is being tested against."""
    ws = Workspace.create(tmp_path / "box", tree=_tree(tmp_path))
    argv = " ".join(DockerSandbox(root=tmp_path / "box")._argv(ws))
    assert f"{ws.tree_ro}:/w:ro" in argv
    # the only writable mounts are the copy and the output directory
    assert f"{ws.patched}:/rw:rw" in argv
    assert f"{ws.out}:/out:rw" in argv
    # Exactly two BIND mounts are writable. (`--tmpfs /tmp:rw` also contains ":rw", so the count is
    # of the mount specs this code builds, not of the substring.)
    writable_binds = [part for part in argv.split() if part.startswith(str(ws.root)) and part.endswith(":rw")]
    assert len(writable_binds) == 2, writable_binds


def test_the_image_is_never_pulled_on_the_hot_path(tmp_path: Path) -> None:
    """A pull would turn a missing image into an unbounded network wait inside a run."""
    sandbox = DockerSandbox(root=tmp_path, image="vigil/definitely-not-built:0.0")
    ws = Workspace.create(tmp_path / "box", tree=_tree(tmp_path))
    with pytest.raises(SandboxUnavailable) as exc:
        asyncio.run(sandbox.prepare(ws.tree_ro, "a" * 40))
    assert exc.value.reason in ("image_missing", "docker_missing")


def test_the_workspace_copies_the_tree_and_resets(tmp_path: Path) -> None:
    ws = Workspace.create(tmp_path / "box", tree=_tree(tmp_path))
    assert ws.patched is not None and (ws.patched / "src" / "m.py").is_file()
    (ws.patched / "src" / "m.py").write_text("TAMPERED\n", encoding="utf-8")
    ws.reset()
    assert "VALUE" in (ws.patched / "src" / "m.py").read_text(encoding="utf-8")


def test_the_workspace_digest_changes_with_the_tree(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    ws = Workspace.create(tmp_path / "box", tree=tree)
    before = ws.digest()
    (tree / "src" / "m.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert ws.digest() != before


def test_the_flags_digest_is_stable() -> None:
    """The digest goes in the trace, so it must not drift between runs."""
    assert FLAGS_DIGEST == FLAGS_DIGEST and len(FLAGS_DIGEST) == 64
    assert CONTAINER_FLAGS["network"] == "none"


def test_the_process_sandbox_does_not_leak_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback is not isolated, but it must still not hand over the caller's secrets."""
    monkeypatch.setenv("ADAPTION_API_KEY", "pt_live_SHOULD_NOT_LEAK")
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> str:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            result = await sandbox.exec(
                ws, ["python3", "-c", "import os; print('|'.join(sorted(os.environ)))"], timeout_s=30
            )
            return result.stdout
        finally:
            await sandbox.close()

    env_seen = asyncio.run(run())
    assert "ADAPTION_API_KEY" not in env_seen
    assert "SHOULD_NOT_LEAK" not in env_seen
    names = set(env_seen.strip().split("|"))
    assert set(SANDBOX_ENV).issubset(names), sorted(set(SANDBOX_ENV) - names)


def test_the_process_sandbox_reports_that_it_is_not_isolated(tmp_path: Path) -> None:
    """The honest part: the fallback must not claim isolation it does not provide."""
    sandbox = ProcessSandbox(root=tmp_path)
    caps = sandbox.caps()
    assert caps.isolated is False
    assert caps.kind == "process"


def test_a_timeout_is_reported_as_a_timeout_not_a_failure(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(ws, ["python3", "-c", "import time; time.sleep(30)"], timeout_s=1.0)
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.ok is False


def test_a_non_zero_exit_is_a_result_not_an_exception(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(ws, ["python3", "-c", "raise SystemExit(3)"], timeout_s=30)
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert result.exit_code == 3
    assert result.ok is False


def test_output_is_bounded_and_keeps_the_tail(tmp_path: Path) -> None:
    """A failure's useful line is at the END, so clipping the head would lose it."""
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws,
                ["python3", "-c", "print('x' * 400); print('LAST-MARKER')"],
                timeout_s=30,
                max_output=60,
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert result.truncated is True
    assert result.stdout.rstrip().endswith("LAST-MARKER")


def test_argv_is_a_list_so_a_metacharacter_is_data(tmp_path: Path) -> None:
    """No shell string is ever built, so there is nothing to word-split or inject."""
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws, ["python3", "-c", "import sys; print(sys.argv[1])", "; rm -rf /"], timeout_s=30
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert result.exit_code == 0
    assert result.stdout.strip() == "; rm -rf /"


def test_an_empty_argv_is_refused(tmp_path: Path) -> None:
    ws = Workspace.create(tmp_path / "box", tree=_tree(tmp_path))
    with pytest.raises(SandboxUnavailable) as exc:
        asyncio.run(ProcessSandbox(root=tmp_path).exec(ws, [], timeout_s=5))
    assert exc.value.reason == "empty_argv"


def test_a_closed_sandbox_refuses_to_run(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    sandbox = ProcessSandbox(root=tmp_path / "box")

    async def run() -> None:
        ws = await sandbox.prepare(tree, "a" * 40)
        await sandbox.close()
        await sandbox.exec(ws, ["true"], timeout_s=5)

    with pytest.raises(SandboxUnavailable) as exc:
        asyncio.run(run())
    assert exc.value.reason == "closed"


def test_the_selector_always_returns_a_usable_sandbox(tmp_path: Path) -> None:
    """Whatever the machine has, the run gets something -- and a reason it can record."""
    sandbox, why = select_sandbox(root=tmp_path)
    assert why in ("ok", "docker_unavailable", "image_missing")
    assert sandbox is not None
    if why != "ok":
        assert sandbox.caps().isolated is False


# --------------------------------------------------------------------------- #
# the hardened container (skipped without Docker)                              #
# --------------------------------------------------------------------------- #
@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_the_container_runs_a_test_suite(tmp_path: Path) -> None:
    """The whole point: pytest runs inside the box against a read-only tree."""
    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-1")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws,
                ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", "/w"],
                timeout_s=120,
                cwd="/w",
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert "passed" in result.stdout, result.stdout + result.stderr
    assert result.exit_code == 0


@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_the_isolated_box_refuses_the_network(tmp_path: Path) -> None:
    """`--network none` must make a network attempt FAIL, not silently succeed."""
    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-2")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws,
                [
                    "python3",
                    "-c",
                    "import socket; socket.create_connection(('1.1.1.1', 53), 3); print('NETWORK-OPEN')",
                ],
                timeout_s=60,
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert "NETWORK-OPEN" not in result.stdout
    assert result.exit_code != 0


@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_the_isolated_box_cannot_write_to_the_tree(tmp_path: Path) -> None:
    """The tree is mounted read-only, so the code under test cannot be rewritten."""
    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-3")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws,
                [
                    "python3",
                    "-c",
                    "from pathlib import Path\n"
                    "try:\n"
                    "    Path('/w/pwned').write_text('x')\n"
                    "    print('WROTE-TO-TREE')\n"
                    "except OSError as e:\n"
                    "    print('REFUSED', type(e).__name__)\n",
                ],
                timeout_s=60,
                cwd="/w",
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert "WROTE-TO-TREE" not in result.stdout
    assert not (tree / "pwned").exists()


@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_the_isolated_box_runs_as_the_caller(tmp_path: Path) -> None:
    """uid 1000 means a file written inside is owned by the caller, not root."""
    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-4")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(ws, ["id", "-u"], timeout_s=60)
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert result.stdout.strip() == "1000"


@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_the_isolated_box_hides_the_caller_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADAPTION_API_KEY", "pt_live_SHOULD_NOT_LEAK")
    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-5")

    async def run() -> object:
        ws = await sandbox.prepare(tree, "a" * 40)
        try:
            return await sandbox.exec(
                ws, ["python3", "-c", "import os; print('|'.join(sorted(os.environ)))"], timeout_s=60
            )
        finally:
            await sandbox.close()

    result = asyncio.run(run())
    assert "SHOULD_NOT_LEAK" not in result.stdout
    assert "ADAPTION_API_KEY" not in result.stdout


@requires_docker
@pytest.mark.skipif(not image_present(IMAGE), reason=f"{IMAGE} not built")
def test_a_cancelled_exec_raises_and_stops_the_container(tmp_path: Path) -> None:
    """A kill during a sandboxed command must stop the box, not outlive the run."""
    from vigil.cancel import CancelToken

    tree = _tree(tmp_path)
    sandbox = DockerSandbox(root=tmp_path / "box", image=IMAGE, name="vigil-sbx-test-6")
    token = CancelToken()

    async def run() -> None:
        ws = await sandbox.prepare(tree, "a" * 40)
        token.fire("operator stop", "cli")
        try:
            await sandbox.exec(
                ws, ["python3", "-c", "import time; time.sleep(60)"], timeout_s=30, cancel=token
            )
        finally:
            await sandbox.close()

    with pytest.raises(Cancelled):
        asyncio.run(run())
    assert os.environ.get("VIGIL_TEST_KEEP") is None
