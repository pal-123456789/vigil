"""``monitor/auth.py`` decides who may kill a run. It had no test of its own, and three weaknesses.

1. ``same_origin`` compared hosts and IGNORED the port, so any other web app on this machine (a dev server on
   :3000, a malicious page on :9999) counted as "same origin" as the dashboard on :8700.
2. A request whose peer address was unknown fell back to trusting the client-supplied ``Host`` header, which
   proves nothing about where the request came from.
3. ``ensure_token`` wrote the secret with the default umask (typically 0644) and only THEN chmod-ed it, so
   for a moment any local user could read the kill token.

Each test below fails on the previous implementation.
"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import httpx
import pytest

from vigil.monitor.active import RunManager
from vigil.monitor.auth import bearer_ok, ensure_token, host_of, is_loopback, read_token, same_origin
from vigil.monitor.bus import EventBus
from vigil.monitor.server import create_app


# --------------------------------------------------------------------------- #
# same_origin                                                                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("origin", "host", "expected"),
    [
        (None, "127.0.0.1:8700", True),  # no Origin: not a browser cross-site POST
        ("", "127.0.0.1:8700", True),
        ("http://127.0.0.1:8700", "127.0.0.1:8700", True),  # the dashboard itself
        ("http://127.0.0.1", "127.0.0.1", True),  # default port on both sides
        ("http://localhost:8700", "localhost:8700", True),
        ("http://[::1]:8700", "[::1]:8700", True),
        ("https://127.0.0.1", "127.0.0.1:443", True),  # an explicit default port is the same port
        # --- the ones the old code let through: same host, DIFFERENT port ---
        ("http://127.0.0.1:9999", "127.0.0.1:8700", False),
        ("http://127.0.0.1:3000", "127.0.0.1:8700", False),
        ("http://127.0.0.1", "127.0.0.1:8700", False),  # port 80 vs 8700
        ("http://localhost:8700", "127.0.0.1:8700", False),  # a different host name
        ("http://evil.example", "127.0.0.1:8700", False),
        ("http://127.0.0.1:8700.evil.example", "127.0.0.1:8700", False),
        ("http://127.0.0.1@evil.example:8700", "127.0.0.1:8700", False),  # userinfo trick
        ("null", "127.0.0.1:8700", False),  # sandboxed iframe / file:// page
        ("file://", "127.0.0.1:8700", False),
        ("javascript:alert(1)", "127.0.0.1:8700", False),
        ("http://127.0.0.1:99999", "127.0.0.1:8700", False),  # out-of-range port
        ("http://127.0.0.1:8700/path", "127.0.0.1:8700", False),  # an Origin has no path
    ],
)
def test_same_origin_compares_scheme_host_and_port(origin: str | None, host: str, expected: bool) -> None:
    assert same_origin(origin, host) is expected


def test_same_origin_refuses_an_unparseable_host_header() -> None:
    assert same_origin("http://127.0.0.1:8700", "") is False
    assert same_origin("http://127.0.0.1:8700", "bad host:xyz") is False


# --------------------------------------------------------------------------- #
# the route refuses a cross-port request and an unknown peer                    #
# --------------------------------------------------------------------------- #
def _post(path: str, *, origin: str, client: tuple[str, int] | None) -> httpx.Response:
    app = create_app(bus=EventBus(), manager=RunManager())
    transport = httpx.ASGITransport(app=app, client=client) if client else httpx.ASGITransport(app=app)

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8700") as c:
            return await c.post(path, headers={"X-Vigil-Kill": "1", "Origin": origin}, timeout=5)

    return asyncio.run(go())


def test_a_page_on_another_local_port_cannot_use_the_kill_route() -> None:
    response = _post("/kill-all", origin="http://127.0.0.1:9999", client=("127.0.0.1", 5555))
    assert response.status_code == 403
    assert "cross-origin" in response.json()["detail"]


def test_the_dashboard_itself_still_can() -> None:
    response = _post("/kill-all", origin="http://127.0.0.1:8700", client=("127.0.0.1", 5555))
    assert response.status_code != 403  # latch/ok depending on the home dir; the point is it is not refused


def test_a_request_from_a_non_loopback_peer_is_refused_even_with_a_loopback_host_header() -> None:
    response = _post("/kill-all", origin="http://127.0.0.1:8700", client=("203.0.113.9", 5555))
    assert response.status_code == 403


def test_a_request_with_no_peer_address_is_refused_not_trusted_on_its_host_header() -> None:
    """``request.client`` is None behind some servers and unix sockets. 'Unknown' is not 'loopback'."""
    from fastapi import HTTPException

    from vigil.monitor import server

    class FakeRequest:
        client = None

        def __init__(self) -> None:
            self.headers = {"host": "127.0.0.1:8700", "origin": "http://127.0.0.1:8700"}

    with pytest.raises(HTTPException) as info:
        server._guard_read(FakeRequest())  # type: ignore[arg-type]  # noqa: SLF001
    assert info.value.status_code == 403
    assert "peer" in str(info.value.detail)


# --------------------------------------------------------------------------- #
# token handling                                                               #
# --------------------------------------------------------------------------- #
def test_the_token_is_never_readable_by_anyone_else_not_even_for_an_instant(tmp_path: Path) -> None:
    """Created with mode 0600 from the first byte (O_EXCL), not written at the umask and then chmod-ed."""
    old = os.umask(0o000)  # the worst case: a permissive umask
    try:
        seen_modes: list[int] = []
        real_open = os.open

        def spy(path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777, **kw: object) -> int:
            seen_modes.append(mode)
            return real_open(path, flags, mode, **kw)  # type: ignore[arg-type]

        os.open = spy  # type: ignore[assignment]
        try:
            token = ensure_token(tmp_path)
        finally:
            os.open = real_open  # type: ignore[assignment]
    finally:
        os.umask(old)

    path = tmp_path / "monitor.token"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8").strip() == token
    assert seen_modes and all(m == 0o600 for m in seen_modes), seen_modes
    assert len(token) >= 40


def test_ensure_token_is_stable_and_refuses_a_loose_file(tmp_path: Path) -> None:
    first = ensure_token(tmp_path)
    assert ensure_token(tmp_path) == first
    (tmp_path / "monitor.token").chmod(0o644)
    with pytest.raises(PermissionError):
        ensure_token(tmp_path)


def test_a_loosely_permissioned_token_is_not_honoured_on_the_read_path(tmp_path: Path) -> None:
    """If anyone else could have read it, it proves nothing about who is calling."""
    path = tmp_path / "monitor.token"
    path.write_text("secret-token-value")
    path.chmod(0o644)
    assert read_token(tmp_path) is None
    path.chmod(0o600)
    assert read_token(tmp_path) == "secret-token-value"


def test_read_token_never_creates_a_token(tmp_path: Path) -> None:
    assert read_token(tmp_path) is None
    assert not (tmp_path / "monitor.token").exists()


def test_bearer_ok_is_strict() -> None:
    assert bearer_ok("Bearer abc", "abc") is True
    assert bearer_ok("bearer abc", "abc") is True
    assert bearer_ok("Bearer abd", "abc") is False
    assert bearer_ok("Bearer abc", None) is False
    assert bearer_ok("Bearer abc", "") is False  # no token configured must never authorise
    assert bearer_ok(None, "abc") is False
    assert bearer_ok("Basic abc", "abc") is False
    assert bearer_ok("Bearer", "abc") is False


# --------------------------------------------------------------------------- #
# host parsing                                                                 #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("value", "host"),
    [
        ("127.0.0.1:8700", "127.0.0.1"),
        ("LOCALHOST", "localhost"),
        ("[::1]:8700", "[::1]"),
        ("::1", "::1"),
        ("", ""),
    ],
)
def test_host_of_strips_the_port_and_keeps_ipv6_intact(value: str, host: str) -> None:
    assert host_of(value) == host


def test_is_loopback_trusts_the_peer_over_the_host_header() -> None:
    assert is_loopback("127.0.0.1:8700", "127.0.0.1") is True
    assert is_loopback("127.0.0.1:8700", "10.0.0.5") is False  # a loopback Host header on a LAN peer
    assert is_loopback("evil.example", "127.0.0.1") is False  # DNS rebinding: loopback peer, foreign Host
    assert is_loopback("localhost", "::1") is True
