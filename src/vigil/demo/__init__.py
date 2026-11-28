"""Demo verification: proving a recorded take shows what it says it shows.

A screen recording is easy to stage and impossible to audit. This package makes a take checkable: the
trace of the run that was filmed is examined for the events the narration claims, so "watch it stage a
review and then get killed" is a claim with a command behind it rather than a story about a video.
"""

from vigil.demo.packet import (
    REQUIREMENTS,
    Finding,
    PacketReport,
    check_evidence_matches_head,
    check_packet,
)
from vigil.demo.verify_take import BEATS, TakeReport, verify_take

__all__ = [
    "BEATS",
    "REQUIREMENTS",
    "Finding",
    "PacketReport",
    "TakeReport",
    "check_evidence_matches_head",
    "check_packet",
    "verify_take",
]
