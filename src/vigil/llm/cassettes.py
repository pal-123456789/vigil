"""Cassette record and replay (MOD-02).

A cassette is the recorded answer to one rendered request. Recording happens only in a live run;
every other run *replays*, so the model path is reproducible, free and keyless.

Three properties matter:

* **The key is the rendered request, not the call site.** Two different prompts that happen to be
  textually identical share a cassette, and a prompt that changes even slightly misses. That is the
  right trade: a prompt edit SHOULD invalidate its recordings rather than silently reuse an answer
  to a question nobody asked.
* **A miss is loud, never silent.** A replay with no recording raises :class:`CassetteMiss` naming
  the nearest match. Quietly falling back to a live call would turn a keyless run into a paid one.
* **A cassette is provider-agnostic.** It hashes what was rendered, so switching providers does not
  invalidate the corpus.

Files are JSON Lines, one object per line, each with its own digest so a corrupt line is identified
rather than trusted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vigil.errors import CassetteCorrupt, CassetteMiss
from vigil.util.canon import canon, sha256_hex

#: Field of the request that participates in the key. Deliberately excludes anything volatile.
KEY_FIELDS = ("purpose", "model", "messages", "temperature", "max_tokens", "response_format")


@dataclass(frozen=True)
class CassetteKey:
    """The identity of one recorded exchange."""

    purpose: str
    model: str
    rendered: str
    digest: str


def key_for(request: Any) -> CassetteKey:
    """Derive the key from the request's *content*.

    Only :data:`KEY_FIELDS` participate. A retry counter, a request id or a timestamp must never
    enter the key, or a replay would miss for a reason that has nothing to do with the prompt.
    """
    payload: dict[str, Any] = {}
    for field in KEY_FIELDS:
        value = getattr(request, field, None)
        if value is None and isinstance(request, dict):
            value = request.get(field)
        if value is not None:
            payload[field] = value
    digest = sha256_hex(canon(payload))
    return CassetteKey(
        purpose=str(payload.get("purpose", "")),
        model=str(payload.get("model", "")),
        rendered=json.dumps(payload, sort_keys=True)[:200],
        digest=digest,
    )


class Cassette:
    """One recorded response, with the digest of its own body."""

    __slots__ = ("digest", "key", "response")

    def __init__(self, key: str, response: dict[str, Any]) -> None:
        self.key = key
        self.response = response
        self.digest = sha256_hex(canon({"k": key, "r": response}))

    def line(self) -> bytes:
        body = {"k": self.key, "r": self.response, "d": self.digest}
        return canon(body) + b"\n"

    @classmethod
    def parse(cls, raw: bytes, where: str | None = None) -> "Cassette":
        """Parse one line. A digest mismatch is corruption, not a miss.

        ``where`` is ``file:line`` when the caller knows it, so the error says WHICH line to repair.
        """
        ident = where or "<line>"
        try:
            obj = json.loads(raw)
        # UnicodeDecodeError: the file is written with ensure_ascii=False, so a truncation can cut a
        # multi-byte character. It is a ValueError, not a JSONDecodeError, and used to escape as the
        # wrong type -- callers branch on CassetteCorrupt.
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CassetteCorrupt(ident, getattr(exc, "msg", None) or str(exc)) from exc
        # Valid JSON that is not a cassette object (`null`, `[]`, ...) is still damage; without this it
        # escaped as an AttributeError from `.get`. A non-object "r" would later fail in the gateway.
        if not isinstance(obj, dict):
            raise CassetteCorrupt(ident, "line is not a JSON object")
        key = str(obj.get("k", ""))
        response = obj.get("r", {})
        if not isinstance(response, dict):
            raise CassetteCorrupt(where or key, "response is not a JSON object")
        expected = str(obj.get("d", ""))
        cassette = cls(key, response)
        if expected and expected != cassette.digest:
            raise CassetteCorrupt(where or cassette.key, "footer digest does not match the body")
        return cassette


class CassetteStore:
    """Read and write a cassette directory. Append-only while recording."""

    def __init__(self, root: Path, *, mode: str = "replay") -> None:
        self.root = Path(root)
        self.mode = mode
        self._fh: Any = None
        self.hits = 0
        self.misses = 0
        self.recorded = 0

    # -- file handling ---------------------------------------------------------
    def path_for(self, purpose: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in purpose) or "unknown"
        return self.root / f"{safe}.jsonl"

    def _load(self) -> dict[str, dict[str, Any]]:
        index: dict[str, dict[str, Any]] = {}
        if not self.root.exists():
            return index
        for path in sorted(self.root.glob("*.jsonl")):
            with path.open("rb") as fh:
                for lineno, raw in enumerate(fh, 1):
                    if not raw.strip():
                        continue
                    # Name the file and line: the error used to say only "<line>", leaving an operator
                    # with a directory of cassettes and no way to tell which one was damaged.
                    cassette = Cassette.parse(raw, where=f"{path.name}:{lineno}")
                    index[cassette.key] = cassette.response
        return index

    # -- the two operations ----------------------------------------------------
    def lookup(self, key: CassetteKey) -> dict[str, Any]:
        """Return the recorded response, or raise :class:`CassetteMiss` naming the nearest key."""
        index = self._load()
        hit = index.get(key.digest)
        if hit is not None:
            self.hits += 1
            return hit
        self.misses += 1
        nearest = self._nearest(index, key.digest)
        raise CassetteMiss(key.digest, reason="miss", nearest=nearest)

    def record(self, key: CassetteKey, response: dict[str, Any]) -> None:
        """Append a response. Only a recording run calls this."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path_for(key.purpose)
        cassette = Cassette(key.digest, response)
        with path.open("ab") as fh:
            fh.write(cassette.line())
        self.recorded += 1

    @staticmethod
    def _nearest(index: dict[str, dict[str, Any]], digest: str) -> str | None:
        """The closest key by shared hex prefix. Enough to say "you probably meant this one"."""
        if not index:
            return None
        best: tuple[int, str] | None = None
        for candidate in index:
            shared = 0
            for a, b in zip(candidate, digest, strict=False):
                if a != b:
                    break
                shared += 1
            if best is None or shared > best[0]:
                best = (shared, candidate)
        return best[1] if best and best[0] >= 4 else None

    # -- reporting -------------------------------------------------------------
    @property
    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "recorded": self.recorded}

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class ChainedCassettes:
    """Several read-only stores consulted in order, per key: the first hit wins.

    Replay uses it as ``[operator's recordings, committed recordings]``. A miss in every store raises
    the LAST store's :class:`CassetteMiss` (the committed set's, whose nearest-key hint is the one a
    reader can act on). Read-only by construction: it has no ``record`` and is never ``recording``,
    so a chained replay can never write.
    """

    recording = False

    def __init__(self, stores: list[CassetteStore]) -> None:
        if not stores:
            raise ValueError("ChainedCassettes needs at least one store")
        self.stores = list(stores)
        self.mode = "replay"

    def lookup(self, key: CassetteKey) -> dict[str, Any]:
        last: CassetteMiss | None = None
        for store in self.stores:
            try:
                return store.lookup(key)
            except CassetteMiss as miss:
                last = miss
        assert last is not None  # noqa: S101 - unreachable: the constructor refuses an empty chain
        raise last

    @property
    def hits(self) -> int:
        return sum(s.hits for s in self.stores)

    @property
    def misses(self) -> int:
        """Keys that missed EVERY store (a per-store miss followed by a hit is not a miss)."""
        return self.stores[-1].misses

    @property
    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "recorded": 0}

    def close(self) -> None:
        for store in self.stores:
            store.close()


__all__ = ["KEY_FIELDS", "Cassette", "CassetteKey", "CassetteStore", "ChainedCassettes", "key_for"]
