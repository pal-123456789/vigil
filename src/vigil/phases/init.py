"""INIT: validate the trigger and load the base configuration.

INIT may only patch ``base_sha``, ``base_config``, ``review_only``, ``reasons`` (plus the two
registered extensions). If the base configuration cannot be read, the run does not guess: it takes
the ``fatal`` transition, and the orchestrator marks the status ``failed``.

Where the configuration comes from matters more than what it says. ``.vigil.toml`` is read at the
pull request's BASE sha, never its head: a PR that edits the file to raise its own limits is
reviewing itself with the limits it wrote. The base sha is taken from the trigger when the trigger
carries one, and otherwise from the forge's view of the pull request (the trigger model has no
``base_sha`` field, so before this the file was never read at all and every repository ran on the
built-in defaults whatever it had committed).

The file is untrusted input even at the base sha. :func:`vigil.config.load_repo_config` is the only
parser: it fails closed on an unreadable file (defaults, review only, reason ``config_invalid``) and
refuses any key that would raise a limit above the operator's ceiling, recording each refusal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.errors import Cancelled, ConfigError
from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext

#: The one file name INIT reads. A constant so the docs, the tests and the code cannot disagree.
CONFIG_PATH = ".vigil.toml"


class InitPhase(BasePhase):
    phase = "INIT"

    async def run(self, ctx: "RunContext") -> object:
        trig = ctx.trigger
        if trig is None:
            return self.escalate("no_trigger")
        if not getattr(trig, "repo", "") or not getattr(trig, "pr", 0):
            return self.escalate("invalid_trigger")

        forge = ctx.deps.forge
        base_sha = await self._base_sha(ctx, forge)

        raw: bytes | None = None
        if forge is not None and base_sha:
            try:
                raw = await forge.get_file(trig.repo, base_sha, CONFIG_PATH)
            except ConfigError as exc:
                ctx.reasons(f"config_error:{exc.key}")
                raise

        from vigil.config import Settings, load_repo_config

        settings = ctx.settings if isinstance(ctx.settings, Settings) else None
        load = load_repo_config(raw, base_sha, settings=settings)

        patch: dict[str, Any] = {"base_sha": base_sha or None}
        reasons: list[str] = []
        tightened: list[str] = []
        if load.present:
            # The effective, already-clamped configuration. Phases read limits from here (see
            # RunContext.comment_cap / size_caps / ignored_paths), so a key the loader refused can
            # never reach a decision.
            patch["base_config"] = load.config.model_dump(mode="json")
            # `[budget]` binds NOW, before any spend: lower-only, so a repository can make a run
            # cheaper or shorter and never the opposite.
            budget = getattr(ctx, "budget", None)
            if budget is not None and hasattr(budget, "tighten"):
                tightened = budget.tighten(load.config.budget.model_dump())
        if load.fail_closed:
            # An unusable file is not a reason to stop reviewing; it is a reason to do the least.
            patch["review_only"] = True
            reasons.append("config_invalid")
        if not base_sha:
            # Said out loud: a run that could not tell where its configuration lives used defaults.
            reasons.append("config_base_unknown")
        if reasons:
            ctx.reasons(*reasons)

        ctx.record(
            "config_loaded",
            {
                "source": base_sha,
                "digest": load.digest,
                "present": load.present,
                "fail_closed": load.fail_closed,
                "sections": list(load.sections),
                "overrides_rejected": list(load.overrides_rejected),
                "budget_tightened": tightened,
            },
        )
        return self.ok(patch)

    @staticmethod
    async def _base_sha(ctx: "RunContext", forge: Any) -> str:
        """The base sha the configuration is read at: the trigger's, else the forge's.

        A failure to learn it is not fatal -- GATHER reads the pull request through the dispatcher
        and will fail loudly there if the forge is really down -- but it is recorded as a reason, so
        a run that fell back to defaults says so.
        """
        trig = ctx.trigger
        pinned = str(getattr(trig, "base_sha", None) or "")
        if pinned or forge is None:
            return pinned
        reader = getattr(forge, "get_pr", None)
        if not callable(reader):
            return ""
        try:
            pr = await reader(trig.repo, trig.pr)  # type: ignore[union-attr]
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001 - see the docstring: GATHER owns the loud failure
            return ""
        return str(getattr(getattr(pr, "base", None), "sha", "") or "")


__all__ = ["CONFIG_PATH", "InitPhase"]
