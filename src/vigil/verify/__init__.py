"""Grounding: a finding is only kept if the diff can prove it."""

from vigil.verify.grounding import GroundingVerdict, verify_findings

__all__ = ["GroundingVerdict", "verify_findings"]
