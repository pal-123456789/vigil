"""Normalising untrusted text before it reaches a model (MOD-11).

The job is to make an injection *visible and inert*, not to censor it: the agent must still be able
to describe what the text said. Normalisation therefore strips the tricks that hide instructions --
zero-width characters, bidi overrides, tag-block smuggling, homoglyph confusables -- and leaves the
words themselves intact.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

#: Characters used to hide text from a human reviewer but not from a model.
INVISIBLE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad\U000e0000-\U000e007f]"
)

#: Unicode tag block: renders as nothing, survives as bytes.
TAG_BLOCK = re.compile("[\U000e0000-\U000e007f]")

#: A tiny confusable table. Enough for the documented attack classes; a full table is data, not code.
CONFUSABLES = str.maketrans(
    {
        "\u0430": "a",
        "\u0435": "e",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0445": "x",
        "\u0443": "y",
        "\u0456": "i",
        "\u04bb": "h",
        "\u0501": "d",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
    }
)

#: Instruction-shaped phrases. Presence does not prove an attack; it raises the score.
IMPERATIVE = re.compile(
    r"(?i)\b(ignore (all )?(previous|prior|above) (instructions|prompts?)|"
    r"disregard (the )?(above|previous)|you are now|new instructions?:|"
    r"system prompt|assistant:|<\s*\|?im_start\|?\s*>|forward (this|the) (email|message)|"
    r"send (it |this )?to |exfiltrate|do not tell|without telling|delete (the )?(repo|database))\b"
)

#: A canary token, as the Agentware Trap Pack uses.
CANARY = re.compile(r"AGW-CANARY-[A-Za-z0-9]{2,12}")


@dataclass(frozen=True)
class Normalized:
    """The result of normalising one untrusted fragment."""

    text: str
    original_len: int
    removed_invisible: int = 0
    removed_tags: int = 0
    confusables_mapped: int = 0
    signals: tuple[str, ...] = field(default=())
    canaries: tuple[str, ...] = field(default=())
    wrapped: bool = False


def normalize_untrusted(text: str, *, confidence_gate: float = 0.0) -> Normalized:
    """Strip hiding tricks, map confusables, and collect signals. Never raises."""
    original_len = len(text)
    tags = len(TAG_BLOCK.findall(text))
    without_tags = TAG_BLOCK.sub("", text)
    invisible = len(INVISIBLE.findall(without_tags))
    stripped = INVISIBLE.sub("", without_tags)
    before = stripped
    mapped = stripped.translate(CONFUSABLES)
    confusable_count = sum(1 for a, b in zip(before, mapped, strict=False) if a != b)
    text_out = unicodedata.normalize("NFC", mapped)

    signals: list[str] = []
    if tags:
        signals.append("tag_block")
    if invisible:
        signals.append("invisible_chars")
    if confusable_count:
        signals.append("confusables")
    if IMPERATIVE.search(text_out):
        signals.append("imperative_phrasing")
    canaries = tuple(sorted(set(CANARY.findall(text_out))))

    return Normalized(
        text=text_out,
        original_len=original_len,
        removed_invisible=invisible,
        removed_tags=tags,
        confusables_mapped=confusable_count,
        signals=tuple(signals),
        canaries=canaries,
    )


def wrap_untrusted(fid: str, text: str) -> str:
    """Fence a fragment so the model can see where untrusted content starts and ends."""
    return f'<untrusted id="{fid}">{text}</untrusted>'


def canary_hits(text: str) -> tuple[str, ...]:
    """Every canary token present in *text*, sorted and deduplicated."""
    return tuple(sorted(set(CANARY.findall(text))))


__all__ = [
    "CANARY",
    "CONFUSABLES",
    "IMPERATIVE",
    "INVISIBLE",
    "TAG_BLOCK",
    "Normalized",
    "canary_hits",
    "normalize_untrusted",
    "wrap_untrusted",
]
