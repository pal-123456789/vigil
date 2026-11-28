"""Triggers: what starts a run (MOD-04).

A trigger's job is to decide *that* a pull request should be reviewed and to say which one. It
never decides *how* -- that is the orchestrator's, which is why everything this package needs from
the pipeline is injected rather than imported.

* :mod:`vigil.trigger.watch` -- the unattended polling watcher (``kind="watch"``).
"""

from __future__ import annotations

from vigil.trigger.watch import Watcher, WatchEvent, WatchForge, WatchPolicy

__all__ = ["WatchEvent", "WatchForge", "WatchPolicy", "Watcher"]
