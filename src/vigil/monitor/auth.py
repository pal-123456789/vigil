"""Who may kill a run (MOD-14 §8).

Read-only streaming is guarded by where the request came from. A mutating route is not: it also
needs a bearer token, because "reachable from loopback" is not the same as "authorised", and a
browser on this machine can be made to issue a request the user did not intend.

The token lives in ``~/.vigil/monitor.token`` at mode 600. It is read per call, never cached in a
module global, and never logged.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

#: A LAN or loopback host, optionally with a port.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def token_path(home: Path | None = None) -> Path:
    """Where the monitor token lives."""
    base = home or Path(os.environ.get("VIGIL_HOME") or Path.home() / ".vigil")
    return Path(base) / "monitor.token"


def ensure_token(home: Path | None = None) -> str:
    """Return the monitor token, creating one at mode 600 if absent.

    Never returns a token stored in the environment: a token in the environment is a token in
    `ps e`, a crash dump and a bug report.
    """
    path = token_path(home)
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(f"{path} is mode {mode:o}; refusing a group/world-readable token")
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    path.chmod(0o600)
    return token


def read_token(home: Path | None = None) -> str | None:
    """The token, or None when there is none. Never creates one on a read path."""
    path = token_path(home)
    if not path.exists():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def host_of(value: str) -> str:
    """Strip a port from a Host header, keeping IPv6 intact.

    A bare IPv6 literal has multiple colons and no brackets, so splitting on the first one turned
    `::1` into `":"`. A value with more than one colon and no brackets is returned unchanged.
    """
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v.split("]", 1)[0] + "]"
    if v.count(":") > 1:
        return v  # a bare IPv6 literal; there is no port to strip
    return v.split(":", 1)[0]


def is_loopback(host_header: str, remote: str | None = None) -> bool:
    """True when the request came from this machine.

    ``remote`` (the peer address) is the honest signal; the Host header is supplied by the client
    and is never trusted on its own.
    """
    if remote and host_of(remote) not in LOOPBACK_HOSTS:
        return False
    return host_of(host_header) in LOOPBACK_HOSTS


def same_origin(origin: str | None, host_header: str) -> bool:
    """True when there is no Origin, or the Origin matches the Host.

    A browser always sends Origin on a cross-site POST, so this is what stops a page the user is
    merely *visiting* from killing their run.
    """
    if not origin:
        return True
    return host_of(origin.replace("http://", "").replace("https://", "")) == host_of(host_header)


def bearer_ok(header: str | None, expected: str | None) -> bool:
    """Constant-time comparison of a bearer token."""
    if not expected:
        return False
    if not header or not header.lower().startswith("bearer "):
        return False
    return secrets.compare_digest(header[7:].strip(), expected)


__all__ = [
    "LOOPBACK_HOSTS",
    "bearer_ok",
    "ensure_token",
    "host_of",
    "is_loopback",
    "read_token",
    "same_origin",
    "token_path",
]
