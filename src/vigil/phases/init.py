"""INIT: validate the trigger and load the base configuration.

INIT may only patch ``base_sha``, ``base_config``, ``review_only``, ``reasons`` (plus the two
registered extensions). If the base configuration cannot be read, the run does not guess: it takes
the ``fatal`` transition, and the orchestrator marks the status ``failed``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.errors import ConfigError
from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class InitPhase(BasePhase):
    phase = "INIT"

    async def run(self, ctx: "RunContext") -> object:
        trig = ctx.trigger
        if trig is None:
            return self.escalate("no_trigger")
        if not getattr(trig, "repo", "") or not getattr(trig, "pr", 0):
            return self.escalate("invalid_trigger")

        # The base configuration comes from the forge at the base sha. A repository with no
        # .vigil.toml is normal, not an error: it means the defaults apply.
        forge = ctx.deps.forge
        base_sha = getattr(trig, "base_sha", None) or ""
        base_cfg: dict[str, object] = {}
        if forge is not None and base_sha:
            try:
                raw = await forge.get_file(trig.repo, base_sha, ".vigil.toml")
            except ConfigError as exc:
                ctx.reasons(f"config_error:{exc.key}")
                raise
            if raw:
                from vigil.config import load_repo_config

                parsed = load_repo_config(raw)
                base_cfg = parsed if isinstance(parsed, dict) else getattr(parsed, "as_dict", lambda: {})()
        patch = {"base_sha": base_sha or None, "base_config": base_cfg or None}
        ctx.record("config_loaded", {"source": base_sha, "digest": "", "overrides_rejected": []})
        return self.ok(patch)
