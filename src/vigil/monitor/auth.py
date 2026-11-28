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
from urllib.parse import urlsplit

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
    # CREATE it as 0600, not write-then-chmod. `write_text` creates the file at the process umask
    # (usually 0644), so for a moment between the write and the chmod any local user could read the
    # kill token. O_EXCL also makes two racing creators safe: the loser reads the winner's token.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def read_token(home: Path | None = None) -> str | None:
    """The token, or None when there is none. Never creates one on a read path.

    A token file that anyone else could read is treated as absent: it no longer proves who is calling,
    so it must not authorise a kill. (``ensure_token`` is the loud path that raises instead.)
    """
    path = token_path(home)
    try:
        if not path.exists() or (path.stat().st_mode & 0o077):
            return None
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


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


_DEFAULT_PORT = {"http": 80, "https": 443}


def same_origin(origin: str | None, host_header: str) -> bool:
    """True when there is no Origin, or the Origin is exactly the dashboard's own scheme://host:port.

    A browser always sends Origin on a cross-site POST, so this is what stops a page the user is
    merely *visiting* from killing their run. The PORT is part of an origin: comparing hosts alone let
    any other web app on this machine (a dev server on :3000, a page on :9999) pass as the dashboard.
    Anything that does not parse as a plain ``scheme://host[:port]`` is refused, never guessed at.
    """
    if not origin:
        return True
    try:
        o = urlsplit(origin.strip())
        oport = o.port
        hostname = o.hostname
    except ValueError:  # an out-of-range port, an unbalanced bracket
        return False
    if o.scheme not in _DEFAULT_PORT or not hostname:
        return False  # "null", "file://", "javascript:" ...
    if o.username is not None or o.password is not None or o.path not in ("", "/") or o.query or o.fragment:
        return False  # an Origin is scheme://host[:port] and nothing else
    origin_port = oport if oport is not None else _DEFAULT_PORT[o.scheme]
    try:
        h = urlsplit("//" + (host_header or "").strip())
        hport = h.port
        hhost = h.hostname
    except ValueError:
        return False
    if not hhost:
        return False
    host_port = hport if hport is not None else _DEFAULT_PORT[o.scheme]
    return (hostname, origin_port) == (hhost, host_port)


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
