"""The eight phase handlers. Each returns an Outcome; none names a target phase."""

from vigil.phases.registry import build_phases, default_phases

__all__ = ["build_phases", "default_phases"]
