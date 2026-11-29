"""Suite-wide isolation: no test reads or writes the real Vigil home, or the operator's keys.

The kill channels are files in the Vigil home (``STOP``, ``kill/<run_id>``), and several components
default to ``Path.home() / ".vigil"``. Before this fixture, the suite shared the developer's real
home: on 29 Nov a ``make judge`` left ``~/.vigil/STOP`` behind, and 30 watcher tests then failed with
an immediate ``halted`` -- they were reading a latch that belonged to a different command. A test
that passes or fails depending on what ran on the machine yesterday is not a test of the code.

Every test now gets its own ``HOME`` and ``VIGIL_HOME`` under pytest's temporary directory, so the
defaults still resolve the way production resolves them, just somewhere disposable.

The seal's key paths are module constants computed at IMPORT time, before any per-test ``HOME``
exists, so they are pointed into the same temporary home explicitly. Without that, a test exercising
key generation or the signed-seal path could read or create the developer's real operator key.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolated_vigil_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VIGIL_HOME", str(home / ".vigil"))
    for name in ("VIGIL_OPERATOR_KEY", "VIGIL_VERIFY_PUBKEY"):
        monkeypatch.delenv(name, raising=False)

    from vigil.security import seal

    monkeypatch.setattr(seal, "KEY_PATH", home / ".config" / "vigil" / "operator.key")
    monkeypatch.setattr(seal, "VERIFY_PUB_PATH", home / ".config" / "vigil" / "verify.pub")
    yield
