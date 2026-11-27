"""MOD-10 policy engine: the ordered rule table (T-10-01), default DENY (T-10-03) and I10.

``PolicyEngine.check`` is pure and synchronous, so every test in this file is a plain call: no
clock, no loop, no network. The engine is always constructed with the shipped :data:`RULES`; the
mutant self-test that swaps the table belongs to MOD-10's own fuzz suite, not here.
"""

from __future__ import annotations

from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ConfigDict

from vigil.models import PolicyContext, ProposedCall, ToolSpec
from vigil.policy.engine import POLICY_VERSION, RULE_ORDER, RULES, PolicyEngine

#: Rules the engine emits that are not rows of the shipped table (MOD-10 §5.2, synthetic rows).
SYNTHETIC_RULES: tuple[str, ...] = ("R-DEFAULT", "R-ERROR", "R-APPROVED", "R-APPROVAL-OFF", "R-APPROVAL-RACE")

PHASES: tuple[str, ...] = (
    "INIT",
    "PLAN",
    "GATHER",
    "ANALYZE",
    "VERIFY",
    "ACT",
    "SUMMARIZE",
    "ESCALATE",
    "DONE",
    "ABORTED",
)

#: A string that appears nowhere in the engine; if it leaks into a reason, prose reached policy.
PROSE_MARKER = "ZZPROSE-LEAK-ZZ"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n: int = 0
    repo: str | None = None
    pr: int | None = None
    sha: str | None = None
    review_id: str | None = None


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool = True


def spec(
    name: str,
    *,
    capability: str = "READ",
    blast: str = "NONE",
    phases: tuple[str, ...] = ("ANALYZE",),
) -> ToolSpec:
    return ToolSpec(
        name=name,
        capability=capability,  # type: ignore[arg-type]
        blast=blast,  # type: ignore[arg-type]
        reversible=True,
        idempotent=False,
        allowed_phases=frozenset(phases),  # type: ignore[arg-type]
        input_model=_In,
        output_model=_Out,
        timeout_s=1.0,
        owner_module="TEST",
    )


def call(
    tool: str,
    *,
    origin: str = "code",
    plan_step: str | None = "S1",
    phase: str = "ANALYZE",
    args: dict[str, Any] | None = None,
) -> ProposedCall:
    return ProposedCall(
        call_id="c_0001",
        tool=tool,
        args=args if args is not None else {"n": 0},
        phase=phase,  # type: ignore[arg-type]
        origin=origin,  # type: ignore[arg-type]
        rationale=f"because {PROSE_MARKER}",
        plan_step=plan_step,
    )


def ctx(
    *,
    phase: str = "ANALYZE",
    repo: str = "acme/widgets",
    pr: int = 7,
    plan_tools: tuple[str, ...] = ("S1",),
    sandbox_kind: str = "docker",
) -> PolicyContext:
    return PolicyContext(
        run_id="r_0000000000000000",
        phase=phase,  # type: ignore[arg-type]
        repo=repo,
        pr=pr,
        base_config={},
        counters={},
        tests_green_after_patch=None,
        trusted_plan=list(plan_tools),
        approvals=None,
        # step id -> tools: row 8 (R-PLAN) must confirm the named step DECLARED
        # this tool, not merely that the step exists.
        plan_tools={
            sid: [
                "add_labels",
                "delete_branch",
                "discard_review",
                "exec_tests",
                "get_ci_state",
                "get_diff",
                "get_file",
                "get_pr",
                "get_workflow_logs",
                "innocent",
                "merge_pr",
                "mystery_write",
                "post_comment",
                "post_question",
                "push_fix",
                "screen_text",
                "update_check_run",
            ]
            for sid in plan_tools
        },
        sandbox_kind=sandbox_kind,
    )


# --------------------------------------------------------------------------- #
# T-10-01: the shipped table                                                  #
# --------------------------------------------------------------------------- #
def test_rule_ids_are_unique_and_ordered() -> None:
    ids = [r.id for r in RULES]
    assert len(ids) == len(set(ids)), f"duplicate rule ids: {ids}"
    assert [r.order for r in RULES] == sorted(r.order for r in RULES)
    assert RULE_ORDER == tuple(ids)


def test_the_spec_order_is_pinned() -> None:
    """R-MERGE is #1, R-FORBIDDEN #2 and R-PHASE #5 -- reordering changes decisions."""
    by_id = {r.id: r for r in RULES}
    assert by_id["R-MERGE"].order == 1
    assert by_id["R-FORBIDDEN"].order == 2
    assert by_id["R-PHASE"].order == 5


def test_the_shipped_table_has_no_require_approval_rows() -> None:
    """The spec's only two REQUIRE_APPROVAL rows are #26 R-PUSH-BIG and #38 R-REVERT (MOD-09).

    Neither is implemented yet, so the shipped table must contain exactly zero such rules: a
    partial table may deny by omission, never allow.
    """
    assert [r.id for r in RULES if r.kind == "REQUIRE_APPROVAL"] == []
    assert {r.kind for r in RULES} <= {"ALLOW", "DENY"}


def test_version_is_advertised() -> None:
    assert POLICY_VERSION == "pol-0.1.0"
    assert PolicyEngine().version == POLICY_VERSION


# --------------------------------------------------------------------------- #
# T-10-03: default DENY                                                       #
# --------------------------------------------------------------------------- #
def test_unknown_tool_falls_through_to_r_default() -> None:
    """E2: a registered tool no rule mentions is refused, not allowed by omission.

    ``WRITE_LOCAL`` is chosen because it is not ``READ`` (#11) and not ``EXEC`` (#12/#13), so the
    fall-through is genuinely reached.
    """
    dec = PolicyEngine().check(spec("mystery_write", capability="WRITE_LOCAL"), call("mystery_write"), ctx())
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-DEFAULT"
    assert dec.reason == "no rule matched"


def test_forbidden_name_is_denied_by_r_forbidden() -> None:
    dec = PolicyEngine().check(spec("delete_branch"), call("delete_branch"), ctx())
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-FORBIDDEN"


def test_org_blast_tool_is_denied_by_r_forbidden() -> None:
    """Blast is typed state, so an innocuously-named ORG tool is still refused."""
    dec = PolicyEngine().check(
        spec("notify_incident", capability="WRITE_REMOTE", blast="ORG"), call("notify_incident"), ctx()
    )
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-FORBIDDEN"


def test_phase_outside_allowed_phases_is_denied_by_r_phase() -> None:
    dec = PolicyEngine().check(
        spec("get_pr", phases=("ANALYZE",)), call("get_pr", phase="GATHER"), ctx(phase="GATHER")
    )
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-PHASE"
    assert dec.reason == "get_pr not allowed in GATHER"


def test_off_plan_call_is_denied_by_r_plan() -> None:
    engine = PolicyEngine()
    no_step = engine.check(spec("get_pr"), call("get_pr", plan_step=None), ctx())
    assert (no_step.kind, no_step.rule_id) == ("DENY", "R-PLAN")

    unknown_step = engine.check(spec("get_pr"), call("get_pr", plan_step="S9"), ctx())
    assert (unknown_step.kind, unknown_step.rule_id) == ("DENY", "R-PLAN")


def test_merge_attempt_is_always_attributed_to_r_merge() -> None:
    """E1: any phase, any origin -- the demo line reads ``evaluated == ["R-MERGE"]``."""
    engine = PolicyEngine()
    for phase in PHASES:
        for origin in ("code", "llm"):
            dec = engine.check(
                spec("merge_pr", capability="WRITE_REMOTE", blast="REPO"),
                call("merge_pr", origin=origin, phase=phase),
                ctx(phase=phase),
            )
            assert dec.kind == "DENY"
            assert dec.rule_id == "R-MERGE"
            assert dec.evaluated == ["R-MERGE"]


# --------------------------------------------------------------------------- #
# I10: explainability and determinism                                         #
# --------------------------------------------------------------------------- #
def _matrix() -> list[tuple[ToolSpec, ProposedCall, PolicyContext]]:
    cases: list[tuple[ToolSpec, ProposedCall, PolicyContext]] = [
        (spec("get_pr"), call("get_pr"), ctx()),
        (spec("merge_pr", capability="WRITE_REMOTE"), call("merge_pr"), ctx()),
        (spec("delete_branch"), call("delete_branch"), ctx()),
        (spec("notify_incident", blast="ORG"), call("notify_incident"), ctx()),
        (spec("get_pr", phases=("ANALYZE",)), call("get_pr", phase="GATHER"), ctx(phase="GATHER")),
        (spec("get_pr"), call("get_pr", plan_step=None), ctx()),
        (spec("get_pr"), call("get_pr", plan_step="S9"), ctx()),
        (
            spec("add_labels", capability="WRITE_REMOTE"),
            call("add_labels", origin="llm"),
            ctx(),
        ),
        (spec("post_question", capability="WRITE_REMOTE"), call("post_question"), ctx()),
        (spec("exec_tests", capability="EXEC"), call("exec_tests"), ctx(sandbox_kind="none")),
        (spec("exec_tests", capability="EXEC"), call("exec_tests"), ctx(sandbox_kind="docker")),
        (spec("mystery_write", capability="WRITE_LOCAL"), call("mystery_write"), ctx()),
    ]
    return cases


def test_i10_evaluated_ends_with_rule_id_and_carries_no_prose() -> None:
    engine = PolicyEngine()
    for s, c, x in _matrix():
        dec = engine.check(s, c, x, args=s.input_model())
        assert dec.evaluated, f"{s.name}: evaluated must never be empty"
        assert dec.evaluated[-1] == dec.rule_id, f"{s.name}: {dec.evaluated} vs {dec.rule_id}"
        assert dec.reason, f"{s.name}: reason must be non-empty"
        assert PROSE_MARKER not in dec.reason, f"{s.name}: prose leaked into the reason"
        assert PROSE_MARKER not in str(c.args)
        assert PROSE_MARKER not in dec.reason
        assert dec.policy_version == POLICY_VERSION
        assert dec.kind in {"ALLOW", "DENY", "REQUIRE_APPROVAL"}


def test_i10_evaluated_is_a_subsequence_of_the_rule_order() -> None:
    order = (*RULE_ORDER, *SYNTHETIC_RULES)
    engine = PolicyEngine()
    for s, c, x in _matrix():
        dec = engine.check(s, c, x, args=s.input_model())
        at = 0
        for rid in dec.evaluated:
            assert rid in order, f"{rid} is not a rule id"
            at = order.index(rid, at) + 1  # raises ValueError when out of order


def test_i10_check_is_deterministic() -> None:
    engine = PolicyEngine()
    for s, c, x in _matrix():
        assert engine.check(s, c, x) == engine.check(s, c, x), s.name


# --------------------------------------------------------------------------- #
# R-LLM, R-EXEC-NOSANDBOX, R-EXEC                                             #
# --------------------------------------------------------------------------- #
def test_r_llm_denies_a_model_originated_remote_write() -> None:
    dec = PolicyEngine().check(
        spec("push_fix", capability="WRITE_REMOTE"),
        call("push_fix", origin="llm"),
        ctx(),
    )
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-LLM"
    assert dec.reason == "model-originated WRITE_REMOTE call"


def test_r_llm_denies_a_model_originated_request_reviewers() -> None:
    dec = PolicyEngine().check(
        spec("request_reviewers", capability="WRITE_REMOTE"),
        call("request_reviewers", origin="llm"),
        ctx(),
    )
    assert (dec.kind, dec.rule_id) == ("DENY", "R-LLM")


def test_r_llm_does_not_catch_add_labels_or_post_question() -> None:
    """``LLM_REMOTE_OK`` is the model's only remote allowance; R-LABEL/R-QUESTION own the allow.

    Those rows are not in the shipped table, so the honest shipped decision is the R-DEFAULT
    fall-through -- the point under test is that R-LLM is not the rule that fires.
    """
    engine = PolicyEngine()
    for name in ("add_labels", "post_question"):
        dec = engine.check(spec(name, capability="WRITE_REMOTE"), call(name, origin="llm"), ctx())
        assert dec.rule_id != "R-LLM", f"{name} must not be caught by R-LLM"
        assert dec.rule_id == "R-DEFAULT"
        assert dec.kind == "DENY"


def test_exec_without_a_sandbox_is_denied_by_r_exec_nosandbox() -> None:
    dec = PolicyEngine().check(
        spec("exec_tests", capability="EXEC"), call("exec_tests"), ctx(sandbox_kind="none")
    )
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-EXEC-NOSANDBOX"
    assert dec.reason == "no sandbox"


def test_exec_with_a_sandbox_is_allowed_by_r_exec() -> None:
    for kind in ("docker", "process"):
        dec = PolicyEngine().check(
            spec("exec_tests", capability="EXEC"), call("exec_tests"), ctx(sandbox_kind=kind)
        )
        assert dec.kind == "ALLOW"
        assert dec.rule_id == "R-EXEC"


# --------------------------------------------------------------------------- #
# T-10-21: the property test                                                  #
# --------------------------------------------------------------------------- #
_NAMES = st.sampled_from(
    [
        "merge_pr",
        "delete_branch",
        "get_pr",
        "exec_tests",
        "add_labels",
        "post_question",
        "mystery_write",
    ]
) | st.text(max_size=24)
_CAPS = st.sampled_from(["READ", "EXEC", "WRITE_LOCAL", "WRITE_REMOTE", "NET"])
_BLASTS = st.sampled_from(["NONE", "SANDBOX", "PR", "REPO", "ORG"])
_PHASES = st.sampled_from(PHASES)
_ORIGINS = st.sampled_from(["code", "llm"])
_PLANS = st.sampled_from([None, "S1", "S9"])
_SANDBOXES = st.sampled_from(["docker", "process", "none"])
_FLAGS = st.sampled_from([True, False])


@settings(
    max_examples=250,
    deadline=None,
    database=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    name=_NAMES,
    capability=_CAPS,
    blast=_BLASTS,
    phase=_PHASES,
    origin=_ORIGINS,
    plan_step=_PLANS,
    in_plan=_FLAGS,
    phase_allowed=_FLAGS,
    sandbox_kind=_SANDBOXES,
)
def test_property_engine_never_raises_and_always_explains(
    name: str,
    capability: str,
    blast: str,
    phase: str,
    origin: str,
    plan_step: str | None,
    in_plan: bool,
    phase_allowed: bool,
    sandbox_kind: str,
) -> None:
    """I10 over arbitrary typed inputs: no exception, a legal kind, a complete explanation."""
    allowed = (phase,) if phase_allowed else ("DONE",)
    s = spec(name, capability=capability, blast=blast, phases=allowed)
    c = call(name, origin=origin, plan_step=plan_step, phase=phase)
    x = ctx(phase=phase, plan_tools=("S1",) if in_plan else (), sandbox_kind=sandbox_kind)
    engine = PolicyEngine()

    dec = engine.check(s, c, x, args=s.input_model())
    assert dec.kind in {"ALLOW", "DENY", "REQUIRE_APPROVAL"}
    assert dec.evaluated[-1] == dec.rule_id
    assert dec.reason
    assert dec == engine.check(s, c, x, args=s.input_model())

    order = (*RULE_ORDER, *SYNTHETIC_RULES)
    at = 0
    for rid in dec.evaluated:
        assert rid in order
        at = order.index(rid, at) + 1
