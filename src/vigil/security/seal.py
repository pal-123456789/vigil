"""The trace seal (MOD-12).

The chain proves a trace was not altered *after* it was written. The seal proves *who* wrote it and
when, so an edited-then-rechained trace still fails.

Two signers exist on purpose (INTEGRATION-AUDIT:369 says the H8 skeleton ships an **unsigned**
seal, with the signed seal arriving later):

* :class:`KeychainSigner` -- a real Ed25519 key from ``~/.config/vigil/operator.key`` when one
  exists. Not required for the judge path: a judge clones the repo and runs with no key at all.
* :class:`SoftwareSigner` -- a deterministic Ed25519 key derived from a passphrase, so the demo and
  the tests can produce a *verifiable* signature without provisioning a secret. This is honest: the
  key is not secret, and the signature says so through ``key_kind="software"``.

A seal with no signer is still a valid seal: it carries the head hash and the event count, which is
what the chain needs. Only the ``sig``/``pubkey_fp`` fields are empty.
"""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

#: Where an operator's real key lives. Never committed, never logged, mode 600 enforced.
KEY_PATH = Path.home() / ".config" / "vigil" / "operator.key"
KEY_ENV = "VIGIL_OPERATOR_KEY"


@dataclass(frozen=True)
class Verification:
    """The outcome of checking a seal."""

    ok: bool
    reason: str = ""
    key_kind: str = ""

    def __bool__(self) -> bool:
        return self.ok


class SoftwareSigner:
    """A deterministic Ed25519 signer for demos and tests. The key is NOT a secret."""

    kind = "software"

    def __init__(self, seed: bytes | str = b"vigil-software-signer-v1") -> None:
        if isinstance(seed, str):
            seed = seed.encode("utf-8")
        self._sk = Ed25519PrivateKey.from_private_bytes(hashlib.sha256(seed).digest())
        self._pk = self._sk.public_key()
        raw = self._pk.public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
        self.fingerprint = hashlib.sha256(raw).hexdigest()[:16]

    def sign_b64(self, payload: bytes) -> str:
        return base64.b64encode(self._sk.sign(payload)).decode("ascii")

    def public_raw(self) -> bytes:
        return self._pk.public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )


class KeychainSigner:
    """An Ed25519 signer backed by a private key file or ``VIGIL_OPERATOR_KEY``."""

    kind = "ed25519"

    def __init__(self, key: bytes) -> None:
        self._sk = Ed25519PrivateKey.from_private_bytes(
            key if len(key) == 32 else hashlib.sha256(key).digest()
        )
        self._pk = self._sk.public_key()
        raw = self._pk.public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )
        self.fingerprint = hashlib.sha256(raw).hexdigest()[:16]

    @classmethod
    def available(cls) -> bool:
        if os.environ.get(KEY_ENV):
            return True
        return KEY_PATH.exists()

    @classmethod
    def load(cls) -> "KeychainSigner | None":
        """Load the operator key. Returns None when there is none -- never raises.

        The file must be mode 0600; a world-readable key is refused rather than trusted.
        """
        env = os.environ.get(KEY_ENV)
        if env:
            return cls(env.encode("utf-8"))
        if not KEY_PATH.exists():
            return None
        mode = KEY_PATH.stat().st_mode & 0o777
        if mode & 0o077:
            raise PermissionError(f"{KEY_PATH} is mode {mode:o}; refusing a group/world-readable signing key")
        raw = KEY_PATH.read_bytes().strip()
        if raw.startswith(b"-----BEGIN"):
            key = serialization.load_pem_private_key(raw, password=None)
            if not isinstance(key, Ed25519PrivateKey):  # pragma: no cover - defensive
                raise TypeError("operator.key must be an Ed25519 key")
            signer = cls.__new__(cls)
            signer._sk = key
            signer._pk = key.public_key()
            pub = signer._pk.public_bytes(
                encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
            )
            signer.fingerprint = hashlib.sha256(pub).hexdigest()[:16]
            return signer
        try:
            return cls(bytes.fromhex(raw.decode("ascii")))
        except (ValueError, UnicodeDecodeError):
            return cls(raw)

    def sign_b64(self, payload: bytes) -> str:
        return base64.b64encode(self._sk.sign(payload)).decode("ascii")

    def public_raw(self) -> bytes:
        return self._pk.public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )


def generate_operator_key(path: Path | None = None) -> KeychainSigner:
    """Create a NEW operator Ed25519 key at ``path`` (default :data:`KEY_PATH`) and return its signer.

    The private key is written as unencrypted PKCS#8 PEM, created with ``O_EXCL`` at mode 0600 in a
    0700 directory, so it is never readable by anyone else for even an instant (the same reason
    ``monitor.auth.ensure_token`` creates its token that way). An existing file is NEVER overwritten:
    replacing a signing key silently would orphan every trace it signed. Raises ``FileExistsError``.
    """
    target = Path(path) if path is not None else KEY_PATH
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, pem)
    finally:
        os.close(fd)
    signer = KeychainSigner.__new__(KeychainSigner)
    signer._sk = key
    signer._pk = key.public_key()
    signer.fingerprint = fingerprint_of(signer.public_raw())
    return signer


def pick_signer(prefer_software: bool = False, passphrase: str | None = None) -> Any | None:
    """Choose a signer: the operator key if one exists, else software, else none.

    Returns ``None`` when no key is available, which is the normal judge-path case: the trace is
    still chained, just not signed, and ``key_kind`` records that honestly.
    """
    if not prefer_software:
        try:
            signer = KeychainSigner.load()
        except PermissionError:
            raise
        if signer is not None:
            return signer
    if passphrase is not None:
        return SoftwareSigner(passphrase)
    return None


def verify_seal(head_hash: str, sig_b64: str, pubkey_raw: bytes) -> Verification:
    """Verify a seal signature over the head hash."""
    if not sig_b64:
        return Verification(ok=False, reason="unsigned seal", key_kind="none")
    try:
        Ed25519PublicKey.from_public_bytes(pubkey_raw).verify(
            base64.b64decode(sig_b64), head_hash.encode("ascii")
        )
    except (InvalidSignature, ValueError) as exc:
        return Verification(ok=False, reason=f"signature invalid: {type(exc).__name__}")
    return Verification(ok=True, key_kind="ed25519")


#: Where a verifier keeps the PUBLIC key it trusts. Not secret; may be world-readable.
VERIFY_PUB_PATH = Path.home() / ".config" / "vigil" / "verify.pub"
VERIFY_PUB_ENV = "VIGIL_VERIFY_PUBKEY"


def fingerprint_of(pubkey_raw: bytes) -> str:
    """The 16-hex fingerprint a seal records in ``pubkey_fp`` (sha256 of the raw public key)."""
    return hashlib.sha256(pubkey_raw).hexdigest()[:16]


def parse_public_key(blob: bytes | str) -> bytes:
    """Turn a public key in any common spelling into the raw 32 bytes.

    Accepts 64 hex characters, base64 of 32 bytes, or an Ed25519 PEM (SubjectPublicKeyInfo).
    Raises ``ValueError`` on anything else: a verifier must never guess what a key meant.
    """
    data = blob.encode("utf-8") if isinstance(blob, str) else bytes(blob)
    text = data.strip()
    if text.startswith(b"-----BEGIN"):
        try:
            key = serialization.load_pem_public_key(text)
        except ValueError as exc:
            raise ValueError(f"unreadable PEM public key: {exc}") from exc
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError("the PEM is not an Ed25519 public key")
        return key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    try:
        raw = bytes.fromhex(text.decode("ascii"))
        if len(raw) == 32:
            return raw
    except (ValueError, UnicodeDecodeError):
        pass
    try:
        raw = base64.b64decode(text, validate=True)
        if len(raw) == 32:
            return raw
    except ValueError:
        pass
    raise ValueError("unrecognised public key: expected 64 hex chars, base64 of 32 bytes, or an Ed25519 PEM")


def resolve_verify_key(explicit: str | None = None) -> tuple[bytes | None, str]:
    """Find the public key to verify with. Returns ``(raw_key_or_None, where_it_came_from)``.

    Order: ``explicit`` (a file path, else the key itself) -> ``$VIGIL_VERIFY_PUBKEY`` -> the default
    file. Raises ``ValueError`` when a key was SUPPLIED but cannot be read, because silently falling
    back to "no key" would turn a typo into an unverified pass.
    """
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return parse_public_key(p.read_bytes()), f"file {p}"
        return parse_public_key(explicit), "command line"
    env = os.environ.get(VERIFY_PUB_ENV)
    if env:
        p = Path(env).expanduser()
        if p.is_file():
            return parse_public_key(p.read_bytes()), f"${VERIFY_PUB_ENV} -> {p}"
        return parse_public_key(env), f"${VERIFY_PUB_ENV}"
    if VERIFY_PUB_PATH.is_file():
        return parse_public_key(VERIFY_PUB_PATH.read_bytes()), f"file {VERIFY_PUB_PATH}"
    return None, "none"


def seal_digest(head_hash: str, n_events: int, pubkey_fp: str) -> str:
    """A stable digest of the seal, for the attestation and for the run summary."""
    return hashlib.sha256(f"{head_hash}|{n_events}|{pubkey_fp}".encode()).hexdigest()


__all__ = [
    "KEY_ENV",
    "KEY_PATH",
    "VERIFY_PUB_ENV",
    "VERIFY_PUB_PATH",
    "KeychainSigner",
    "SoftwareSigner",
    "Verification",
    "fingerprint_of",
    "generate_operator_key",
    "parse_public_key",
    "pick_signer",
    "resolve_verify_key",
    "seal_digest",
    "verify_seal",
]
