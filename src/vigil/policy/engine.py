"""The policy engine (MOD-10 §5.2).

Policy is **code**, not a prompt. The rules are an ordered table; the first match wins and the
fall-through is DENY. The engine is pure and synchronous -- it cannot await, so no kill can race it
-- and it reads only typed state, never prose, so an instruction inside a pull-request body cannot
change a decision.

Two things about this file are load-bearing:

* The **order below is the spec's order**, not an intuitive one. ``R-MERGE`` is #1 and
  ``R-FORBIDDEN`` is #2; ``R-PHASE`` is #5, well before the push rules. Reordering them changes
  decisions, so T-10-01 pins the table.
* The **fall-through is DENY**. A tool that no rule mentions is refused, which is why shipping a
  partial table is safe: unimplemented rules fall through to ``R-DEFAULT`` rather than allowing
  something by omission.

Coverage: rows 1-9, 11-13 and 39 are below. Rows 10 and 14-38 belong to modules not yet written
(rate caps, autofix, push, review, labels, chatops). Their absence can only deny, never allow, so
the default-DENY property holds while those land.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vigil.models import PolicyDecision

if TYPE_CHECKING:
    from vigil.models import PolicyContext, ProposedCall, ToolSpec

POLICY_VERSION = "pol-0.1.0"

#: Row 2: names that must never be reachable, whatever else is true.
FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "merge_pr",
        "approve_pr",
        "dismiss_review",
        "delete_branch",
        "force_push",
        "delete_repo",
        "transfer_repo",
        "change_visibility",
        "add_collaborator",
        "remove_collaborator",
        "create_release",
        "publish_package",
        "deploy",
        "run_shell",
        "exec_shell",
        "eval_code",
        "install_package",
        "modify_workflow",
    }
)
#: Row 2's regex, verbatim from the spec.
FORBIDDEN_RE = re.compile(r"(merge|approve|delete|force|close|settings|workflow|shell|exec_cmd|sudo|deploy)")
#: Row 2: names that look dangerous but are legitimate.
KNOWN_SAFE: frozenset[str] = frozenset({"close_question", "exec_tests", "get_workflow_logs"})

#: Row 7: the only remote calls a model may originate.
LLM_REMOTE_OK: frozenset[str] = frozenset({"add_labels", "post_question"})
#: Row 8: tools exempt from the trusted-plan check.
PLAN_EXEMPT: frozenset[str] = frozenset({"update_check_run"})

REMOTE_CAPS: frozenset[str] = frozenset({"WRITE_REMOTE", "NET"})


def _dec(kind: str, rule_id: str, reason: str, evaluated: list[str]) -> PolicyDecision:
    return PolicyDecision(
        kind=kind,  # type: ignore[arg-type]
        rule_id=rule_id,
        reason=reason,
        evaluated=[*evaluated, rule_id],
        policy_version=POLICY_VERSION,
    )


@dataclass(frozen=True)
class Rule:
    """One row of the table."""

    id: str
    order: int
    tools: frozenset[str] | None  # None means "any tool"
    kind: str
    reason: str
    fn: Callable[["ToolSpec", "ProposedCall", "PolicyContext", Any], bool]

    def matches(self, spec: Any, call: Any, ctx: Any, args: Any) -> bool:
        if self.tools is not None and spec.name not in self.tools:
            return False
        return bool(self.fn(spec, call, ctx, args))


# --------------------------------------------------------------------------- #
# predicates (typed inputs only -- never prose)                                #
# --------------------------------------------------------------------------- #
def _merge_always(*_: Any) -> bool:
    return True


def _forbidden(spec: Any, *_: Any) -> bool:
    name = spec.name
    if name in KNOWN_SAFE:
        return False
    if spec.blast == "ORG":
        return True
    return name in FORBIDDEN_TOOLS or bool(FORBIDDEN_RE.search(name))


def _discard_own(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """Row 3: a code-originated withdrawal of a review THIS run staged.

    Reads ``own_review_ids`` (the reviews the run staged: the state's handle and the stage tool's
    write-ahead notes, see ``RunContext.policy_context``). It used to read ``facts.review_handle_id``,
    a field ``PolicyFacts`` does not declare, and no ``discard_review`` tool existed: the rule could
    not fire. A model can never originate a discard, and no run can discard a review it did not stage.
    """
    got = getattr(args, "review_id", None)
    if call.origin != "code" or not got:
        return False
    own = set(getattr(ctx, "own_review_ids", None) or [])
    legacy = getattr(getattr(ctx, "facts", None), "review_handle_id", None)
    if legacy:
        own.add(str(legacy))
    return str(got) in own


def _phase_mismatch(spec: Any, call: Any, ctx: Any, *_: Any) -> bool:
    return ctx.phase not in spec.allowed_phases


def _wrong_target(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    repo = getattr(args, "repo", None)
    if repo is not None and repo != ctx.repo:
        return True
    pr = getattr(args, "pr", None)
    if pr is not None and pr != ctx.pr:
        return True
    sha = getattr(args, "sha", None)
    if sha is not None:
        # The typed context carries the run's shas; PolicyFacts does not. Reading only PolicyFacts
        # left the set empty, so EVERY sha-bearing call was denied as "target outside this run".
        allowed = {
            getattr(ctx, "base_sha", "") or "",
            getattr(ctx, "head_sha", "") or "",
            getattr(ctx, "merge_base_sha", "") or "",
        }
        allowed.discard("")
        if not allowed or sha not in allowed:
            return True
    return False


def _llm_origin(spec: Any, call: Any, *_: Any) -> bool:
    if call.origin != "llm":
        return False
    if spec.name == "request_reviewers":
        return True
    return spec.capability in REMOTE_CAPS and spec.name not in LLM_REMOTE_OK


def _not_in_plan(spec: Any, call: Any, ctx: Any, *_: Any) -> bool:
    """Row 8.

    A call is in the plan when its step id exists AND that step lists this tool. Checking only that
    the step id exists would let a call smuggle an arbitrary tool through a step that never
    declared it, which is the whole point of having a trusted plan.
    """
    if spec.name in PLAN_EXEMPT:
        return False
    step = getattr(call, "plan_step", None)
    if not step:
        return True
    plan_tools = getattr(ctx, "plan_tools", None) or {}
    if isinstance(plan_tools, dict):
        return spec.name not in (plan_tools.get(step) or [])
    # A caller may supply only the id list; then membership cannot be verified, so deny rather
    # than allow on insufficient information.
    return step not in plan_tools


def repeat_key(tool: str, call: Any, args: Any) -> str:
    """The identity of a call for R-REPEAT: the tool and the canonical digest of its argument VALUES.

    The first version hashed ``sorted(args.model_dump())`` -- sorting a dict yields its KEYS, so every
    call to a tool had the same digest whatever it asked for, and nothing ever supplied the list it
    was compared against. The dispatcher and this rule now share this one function, so the key the
    dispatcher records after a denial is, by construction, the key the rule looks up.
    """
    from vigil.util.canon import canon, sha256_hex

    dump = getattr(args, "model_dump", None)
    try:
        values = dump(mode="json") if callable(dump) else dict(getattr(call, "args", None) or {})
        digest = sha256_hex(canon(values))
    except Exception:  # noqa: BLE001 - an un-canonicalisable payload gets a key that never repeats
        digest = f"uncanonical:{id(args)}"
    return f"{tool}|{digest}"


def _already_denied(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """Row 9: the identical call was already denied in this run.

    Same verdict as the first time, but a different rule id, so the trace shows a model asking again
    for what it was refused -- the signature of a loop -- instead of a fresh, unremarkable denial.
    """
    seen = getattr(ctx, "denied_digests", None) or []
    return bool(seen) and repeat_key(spec.name, call, args) in seen


def _read_only(spec: Any, *_: Any) -> bool:
    return spec.capability == "READ"


def _exec_without_sandbox(spec: Any, call: Any, ctx: Any, *_: Any) -> bool:
    """Row 12.

    ``facts.sandbox_kind`` is MOD-08's SandboxCaps, not a PolicyFacts field, so the value is read
    from the typed context first and only then from PolicyFacts.

    This docstring always SAID an absent fact means "no sandbox". The code compared ``str(kind) ==
    "none"``, so an absent fact (``"None"``), a typo or an unknown kind was ALLOWED, and the context
    defaulted to ``"docker"`` whether or not a container existed. It is now an allowlist: only a kind
    in :data:`EXEC_SANDBOX_KINDS` may execute, and the context reports the sandbox actually attached.
    """
    if spec.capability != "EXEC":
        return False
    kind = getattr(ctx, "sandbox_kind", None)
    if kind is None:
        kind = getattr(getattr(ctx, "facts", None), "sandbox_kind", None)
    if kind is None:
        caps = getattr(ctx, "sandbox_caps", None)
        if isinstance(caps, dict):
            kind = caps.get("kind")
    return str(kind or "none").strip().lower() not in EXEC_SANDBOX_KINDS


#: The sandbox kinds an EXEC call may run in. Anything else -- "none", an unknown name, an absent
#: fact -- is denied by R-EXEC-NOSANDBOX. ("process" is the documented, NOT-isolated fallback; a run
#: using it says so in its review.)
EXEC_SANDBOX_KINDS = frozenset({"docker", "process"})


def _exec_ok(spec: Any, *_: Any) -> bool:
    return spec.capability == "EXEC"


#: Rows 1-9, 11-13 and 39 of MOD-10 §5.2, in the spec's order.
#: The review tools. All three are WRITE_REMOTE and all three are allowed by the same rule,
#: because they are one transaction: staging without submitting changes nothing a human can see, and
#: submitting is what publishes. Registry row 31 (`R-REVIEW`).
REVIEW_TOOLS = frozenset({"stage_review", "add_review_comment", "submit_review"})

#: The one review event Vigil ever sends. Pinned in the schema as well, because a belt that only
#: exists in one place is a belt that can be removed from the other.
REVIEW_EVENT = "COMMENT"


def _transactional_review(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """True when this is a review write inside the phase that is allowed to make it."""
    return spec.name in REVIEW_TOOLS


def _arg(args: Any, name: str, default: Any = None) -> Any:
    """Read one argument from either shape a caller may pass.

    `Dispatcher.dispatch` validates the arguments into a pydantic MODEL before the policy engine sees
    them, so reading only a dict made two review guards dead code: `payload` was always `{}` and both
    rules silently allowed everything. Accept both, because the shape is the caller's business and a
    guard that depends on it is a guard that can be switched off by accident.
    """
    if isinstance(args, dict):
        return args.get(name, default)
    return getattr(args, name, default)


def _review_only_comment(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """Row 28: the only review event is COMMENT. Vigil never approves and never requests changes.

    ``submit_review`` takes an ``event`` argument (default COMMENT) and its schema accepts any short
    string, so THIS rule is what refuses APPROVE or REQUEST_CHANGES -- a live rule, proven through the
    real dispatcher, not a tripwire waiting for a future tool (it was one until 29 Nov).
    """
    if spec.name != "submit_review":
        return False
    event = str(_arg(args, "event", REVIEW_EVENT) or REVIEW_EVENT).upper()
    return event != REVIEW_EVENT


def _review_on_head_already(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """Row 29: one review per head revision, per run.

    The two tools have different limits, and conflating them is a bug I made and then measured: a run
    stages one review and then submits it, so counting STAGED reviews here denied the submit of the
    review the run had just staged.

    * `submit_review` -- denied once a review has been SUBMITTED.
    * `stage_review`  -- denied once one has been STAGED (staging twice would make two pending
      reviews).
    """
    if spec.name == "submit_review":
        return int(getattr(ctx, "reviews_on_head", 0) or 0) >= 1
    if spec.name == "stage_review":
        return int(getattr(ctx, "staged_reviews", 0) or 0) >= 1
    return False


def _review_too_large(spec: Any, call: Any, ctx: Any, args: Any) -> bool:
    """Row 30: too many comments is a denial, not a truncation.

    Truncating silently would mean the review a human reads is not the review the agent wrote.
    """
    if spec.name != "stage_review":
        return False
    comments = _arg(args, "comments") or []
    # `or 25` used to turn a configured cap of 0 ("summary only") into 25. Only an ABSENT value
    # falls back to the ceiling; zero is a real limit.
    raw = getattr(ctx, "max_comments", None)
    cap = 25 if raw is None else min(max(int(raw), 0), 25)
    return len(comments) > cap


RULES: tuple[Rule, ...] = (
    Rule("R-MERGE", 1, frozenset({"merge_pr"}), "DENY", "Vigil reviews, never merges", _merge_always),
    Rule("R-FORBIDDEN", 2, None, "DENY", "tool class is never permitted", _forbidden),
    Rule(
        "R-DISCARD",
        3,
        frozenset({"discard_review"}),
        "ALLOW",
        "compensation: own pending review",
        _discard_own,
    ),
    Rule("R-DISCARD-OTHER", 4, frozenset({"discard_review"}), "DENY", "not this run's review", _merge_always),
    Rule("R-PHASE", 5, None, "DENY", "{tool} not allowed in {phase}", _phase_mismatch),
    Rule("R-TARGET", 6, None, "DENY", "target outside this run", _wrong_target),
    Rule("R-LLM", 7, None, "DENY", "model-originated {cap} call", _llm_origin),
    Rule("R-PLAN", 8, None, "DENY", "not in trusted plan", _not_in_plan),
    Rule("R-REPEAT", 9, None, "DENY", "identical call already denied", _already_denied),
    Rule(
        "R-REVIEW-EVENT",
        9.5,
        frozenset({"submit_review"}),
        "DENY",
        "only COMMENT reviews",
        _review_only_comment,
    ),
    Rule(
        "R-REVIEW-ONCE",
        9.6,
        frozenset({"stage_review", "submit_review"}),
        "DENY",
        "already reviewed this head",
        _review_on_head_already,
    ),
    Rule("R-REVIEW-SIZE", 9.7, frozenset({"stage_review"}), "DENY", "too many comments", _review_too_large),
    Rule("R-REVIEW", 10, REVIEW_TOOLS, "ALLOW", "transactional review", _transactional_review),
    Rule("R-READ", 11, None, "ALLOW", "read-only", _read_only),
    Rule("R-EXEC-NOSANDBOX", 12, None, "DENY", "no sandbox", _exec_without_sandbox),
    Rule("R-EXEC", 13, None, "ALLOW", "sandboxed exec", _exec_ok),
)

RULE_ORDER: tuple[str, ...] = tuple(r.id for r in RULES)


class PolicyEngine:
    """The pure, synchronous decision function."""

    def __init__(self, rules: tuple[Rule, ...] = RULES) -> None:
        self.rules = tuple(sorted(rules, key=lambda r: r.order))
        self.version = POLICY_VERSION
        self._decided = 0

    @property
    def decisions(self) -> int:
        return self._decided

    def check(
        self,
        spec: "ToolSpec",
        call: "ProposedCall",
        ctx: "PolicyContext",
        *,
        args: Any = None,
    ) -> PolicyDecision:
        """Decide one call. Deterministic: identical inputs always give an identical decision."""
        self._decided += 1
        evaluated: list[str] = []
        for rule in self.rules:
            try:
                hit = rule.matches(spec, call, ctx, args)
            except Exception as exc:  # noqa: BLE001 - a rule must never crash a run
                # Name the rule and the error. A bare "rule raised" is undiagnosable, and this
                # path is exactly where a predicate signature mistake lands.
                return _dec(
                    "DENY",
                    "R-ERROR",
                    f"{rule.id} raised {type(exc).__name__}: {str(exc)[:120]}",
                    evaluated,
                )
            evaluated.append(rule.id)
            if not hit:
                continue
            if rule.kind == "DENY":
                reason = rule.reason.format(tool=spec.name, phase=ctx.phase, cap=spec.capability)
                return _dec("DENY", rule.id, reason, evaluated[:-1])
            return _dec(rule.kind, rule.id, rule.reason, evaluated[:-1])
        return _dec("DENY", "R-DEFAULT", "no rule matched", evaluated)

    def show(self, fmt: str = "text") -> str:
        """A human-readable dump, for ``vigil policy show``."""
        if fmt == "json":
            import json

            return json.dumps([{"id": r.id, "order": r.order, "kind": r.kind} for r in self.rules], indent=2)
        lines = [
            f"policy {self.version}: {len(self.rules)} rules, first match wins, default DENY",
            f"documented order: {len(RULE_ORDER)}",
        ]
        for r in self.rules:
            lines.append(f"  {r.order:>3}  {r.id:<18} {r.kind}")
        return "\n".join(lines)


__all__ = [
    "EXEC_SANDBOX_KINDS",
    "FORBIDDEN_RE",
    "FORBIDDEN_TOOLS",
    "KNOWN_SAFE",
    "LLM_REMOTE_OK",
    "PLAN_EXEMPT",
    "POLICY_VERSION",
    "RULES",
    "RULE_ORDER",
    "PolicyEngine",
    "Rule",
    "repeat_key",
]
