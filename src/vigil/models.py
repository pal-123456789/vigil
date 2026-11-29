"""Vigil contract models: MOD-00 §2-§6 plus every §12 extension that touches them.

This is the L0 contract module (MOD-00 §10): it imports nothing from ``vigil``.

* §2 closed sets are :data:`typing.Literal` aliases; adding a member is a §12 change.
* §3-§6 models are pydantic v2 ``BaseModel``s, frozen with ``extra="forbid"``, and keep the
  exact field names, types and defaults written in MOD-00.
* §12 rows add fields to §3/§6 models. A register row gives no signature, so the
  non-breaking reading is used: every added field has a default, and no added field
  changes the meaning of one that was already there.

Secrets would be :class:`pydantic.SecretStr`, but no §2-§6 model carries one: credentials
live in ``vigil.config`` and MOD-12 redacts them before any event is written.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: MOD-01 §4.2 + §4.2.R: which RunState fields a phase may patch.
WRITABLE: dict[Phase, frozenset[str]] = {
    "INIT": frozenset({"base_sha", "base_config", "review_only", "reasons", "verify_caps", "answer"}),
    "PLAN": frozenset({"plan", "reasons"}),
    "GATHER": frozenset({"pr", "fragments", "reasons", "escalation", "gather", "codeowners", "oncall"}),
    "ANALYZE": frozenset(
        {
            "findings",
            "partial",
            "reasons",
            "escalation",
            "degraded_caps",
            "analyzer_stats",
            "size_label",
            "oncall",
        }
    ),
    "VERIFY": frozenset(
        {
            "test_runs",
            "diagnosis",
            "findings",
            "verify_done",
            "verify_skipped",
            "review_only",
            "reasons",
            "degraded_caps",
            "oncall",
        }
    ),
    "ACT": frozenset({"fixes", "review", "reasons", "escalation", "degraded_caps", "oncall"}),
    "SUMMARIZE": frozenset({"review", "reasons"}),
    "ESCALATE": frozenset({"review", "reasons"}),
}

#: Fields no phase may patch; only the orchestrator / RunContext writes these.
ORCHESTRATOR_ONLY: frozenset[str] = frozenset(
    {"run_id", "trigger", "mode", "attempt", "phase", "visited", "counters", "fatal", "green_patch_digest"}
)

__all__ = [
    "ORCHESTRATOR_ONLY",
    "WRITABLE",
    "Blast",
    "BudgetLimits",
    "BudgetSnapshot",
    "CIJob",
    "CIState",
    "Capability",
    "Category",
    "CommentableIndex",
    "Decision",
    "Diagnosis",
    "DiffLine",
    "FileDiff",
    "Finding",
    "FindingSrc",
    "FixOutcome",
    "FixProposal",
    "ForgeKind",
    "Fragment",
    "GitRef",
    "Hunk",
    "KillChannel",
    "Mode",
    "PRSnapshot",
    "Phase",
    "PolicyContext",
    "PolicyDecision",
    "PolicyFacts",
    "ProposedCall",
    "Provenance",
    "ReviewComment",
    "ReviewDraft",
    "ReviewHandle",
    "RootCause",
    "RunState",
    "RunStatus",
    "RunSummary",
    "Severity",
    "Side",
    "TestCase",
    "TestRun",
    "ToolResult",
    "ToolSpec",
    "ToolStatus",
    "Trigger",
    "Trust",
]

# --------------------------------------------------------------------------- #
# §2 — closed sets                                                            #
# --------------------------------------------------------------------------- #

Mode = Literal["replay", "live", "offline"]  # LLM source; offline = deterministic only
ForgeKind = Literal["fake", "github"]
Phase = Literal[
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
]
RunStatus = Literal["running", "completed", "needs_human", "degraded", "aborted", "failed"]
Capability = Literal["READ", "EXEC", "WRITE_LOCAL", "WRITE_REMOTE", "NET"]
Blast = Literal["NONE", "SANDBOX", "PR", "REPO", "ORG"]  # widest thing a tool can change
Decision = Literal["ALLOW", "DENY", "REQUIRE_APPROVAL"]
ToolStatus = Literal[
    "proposed",
    "running",
    "ok",
    "denied",
    "needs_approval",
    "error",
    "cancelled",
    "not_started",
    "skipped",
]
Severity = Literal["critical", "high", "medium", "low", "info"]
Category = Literal[
    "correctness",
    "security",
    "secret",
    "dependency",
    "migration",
    "tests",
    "performance",
    "maintainability",
    "style",
    "injection",
    "supply_chain",
    "risk",
]
FindingSrc = Literal["analyzer", "llm", "verify", "policy"]
Trust = Literal["trusted", "semi", "untrusted"]
# ``TEST_OUT_HEAD`` is registered by §12 (MOD-11); it is untrusted, like CODE_HEAD.
Provenance = Literal[
    "SYSTEM",
    "POLICY",
    "REPO_CONFIG_BASE",
    "CODE_BASE",
    "CODE_HEAD",
    "PR_TITLE",
    "PR_BODY",
    "COMMENT",
    "COMMIT_MSG",
    "CI_LOG",
    "LINKED_ISSUE",
    "EXTERNAL",
    "ANALYZER_OUT",
    "TEST_OUT",
    "TEST_OUT_HEAD",
    "TRAP",
]
RootCause = Literal[
    "regression",
    "pre_existing",
    "flaky",
    "missing_fixture",
    "dependency",
    "env_config",
    "syntax_import",
    "timeout",
    "oom",
    "infra",
    "unknown",
]
Side = Literal["RIGHT", "LEFT"]
KillChannel = Literal[
    "dashboard",
    "cli",
    "signal",
    "pr_comment",
    "kill_file",
    "auto_budget",
    "auto_wallclock",
    "auto_anomaly",
    "api",
]

# --------------------------------------------------------------------------- #
# §3 — core data models                                                       #
# --------------------------------------------------------------------------- #


class Trigger(BaseModel):
    """What started a run (MOD-00 §3; ``watch`` per REVIEW R01, ``oncall`` per §12 MOD-19)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["cli", "webhook", "watch", "action", "sweep", "chatops", "trap", "eval", "oncall"]
    repo: str  # "owner/name" or "fake:<fixture_id>"
    pr: int
    head_sha: str | None = None  # pinned if known; the run aborts if the head moves (MOD-15)
    delivery_id: str | None = None  # webhook dedupe
    requested_by: str | None = None
    mode: Mode = "replay"
    # --- §12 additions (MOD-04, MOD-19) ------------------------------------
    installation_id: int | None = None  # GitHub App installation
    event_ref: str | None = None  # webhook event / action ref
    command: str | None = None  # chatops command
    workflow_id: str | None = None  # on-call workflow run


class BudgetLimits(BaseModel):
    """Hard caps for one run (MOD-00 §3). Effective limit = min(default, env, base, CLI)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_steps: int = 60
    max_tool_calls: int = 80
    max_llm_calls: int = 30
    max_tokens_in: int = 300_000
    max_tokens_out: int = 60_000
    max_cost_usd: float = 0.50
    max_wall_s: int = 600
    max_sandbox_s: int = 300
    max_comments: int = 12
    max_pushes: int = 1


class BudgetSnapshot(BaseModel):
    """Spend so far; emitted in every ``budget`` event (MOD-00 §§3, 7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    steps: int
    tool_calls: int
    llm_calls: int
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    cost_usd: float
    wall_s: float
    sandbox_s: float


class Fragment(BaseModel):
    """Every piece of text entering a prompt is a Fragment (MOD-00 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fid: str  # "frag_<n>"
    provenance: Provenance
    trust: Trust  # derived from provenance (MOD-11); never set by callers
    source_ref: str  # e.g. "pr_body", "app/db.py@head:40-60", "ci:job/123:step/4"
    text: str  # post-normalization (MOD-11 L0)
    raw_sha256: str  # of the pre-normalization bytes
    signals: list[str] = []  # MOD-11 detector hits ("zero_width", "imperative_to_agent", ...)
    quarantined: bool = False  # if True, prompt assembly substitutes a stub
    # --- §12 additions (MOD-05, MOD-11) ------------------------------------
    raw_bytes: int = 0
    truncated_bytes: int = 0
    parent_fid: str | None = None
    prompt_ok: bool = True
    spans: list[dict[str, Any]] = []  # §12: list[QSpan] — MOD-11 owns the span shape
    screen: dict[str, Any] | None = None  # §12: ScreenVerdict | None — MOD-11 owns the shape


class GitRef(BaseModel):
    """A repository ref pinned to a sha (MOD-00 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    ref: str
    sha: str


class DiffLine(BaseModel):
    """One line of a unified-diff hunk (MOD-00 §3). Line numbers are 1-based."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["add", "del", "ctx"]
    old_no: int | None
    new_no: int | None
    text: str


class Hunk(BaseModel):
    """One ``@@`` hunk of a file diff (MOD-00 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    old_start: int
    old_len: int
    new_start: int
    new_len: int
    header: str
    lines: list[DiffLine]


class FileDiff(BaseModel):
    """One file of a PR diff (MOD-00 §3; ``eol``/``notes`` per §12 MOD-03)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    old_path: str | None
    status: Literal["added", "modified", "removed", "renamed", "copied", "binary", "mode_only"]
    additions: int
    deletions: int
    is_binary: bool
    is_generated: bool
    language: str | None
    hunks: list[Hunk]
    truncated: bool = False
    # --- §12 additions (MOD-03) --------------------------------------------
    eol: str = "lf"  # MOD-03 parser note: "lf" | "crlf" | "mixed" | "none"
    notes: list[str] = []


class CIJob(BaseModel):
    """A failed CI job (MOD-00 §3). ``log_tail`` is <= 20 KB and ANSI-stripped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    name: str
    failed_step: str | None
    log_tail: str


class CIState(BaseModel):
    """Roll-up of the head sha's CI (MOD-00 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: Literal["success", "failure", "pending", "none", "error"]
    failed_jobs: list[CIJob] = []


class PRSnapshot(BaseModel):
    """The PR as fetched once per run (MOD-00 §3; §12 adds MOD-03's forge fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    number: int
    title: str
    body: str
    author: str
    author_association: str
    base: GitRef
    head: GitRef
    is_fork: bool
    maintainer_can_modify: bool
    draft: bool
    files: list[FileDiff]
    labels: list[str]
    ci: CIState
    # --- §12 additions (MOD-03) --------------------------------------------
    merge_base_sha: str = ""
    node_id: str = ""
    default_branch: str = ""
    head_repo: str = ""


class CommentableIndex(BaseModel):
    """Lines GitHub accepts a review comment on (MOD-00 §3, bodies from MOD-03 §5.4).

    ``lines`` maps ``path -> side -> line -> hunk_id``. RIGHT is the new-file numbering of
    ``add``/``ctx`` lines, LEFT the old-file numbering of ``del``/``ctx`` lines. Files that
    are truncated, binary or hunk-less are absent, so they are never commentable.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    lines: dict[str, dict[Side, dict[int, int]]]
    # Not in MOD-00 §3: the original hunks, kept so a caller can clamp a range to the last
    # RIGHT line of a hunk without holding on to the PRSnapshot. Defaults to empty.
    hunks: dict[str, list[Hunk]] = {}

    def can_comment(self, path: str, line: int, side: Side = "RIGHT") -> bool:
        """True if ``line`` of ``path`` appears in the diff on ``side`` (MOD-03 §5.4)."""
        return line in self.lines.get(path, {}).get(side, {})

    def same_hunk(self, path: str, start: int, end: int) -> bool:
        """True if the inclusive RIGHT range ``start..end`` lies inside one hunk (MOD-03 §5.4)."""
        right = self.lines.get(path, {}).get("RIGHT", {})
        return start <= end and start in right and end in right and right[start] == right[end]


class Finding(BaseModel):
    """One reviewable issue (MOD-00 §3; §12 adds MOD-06/07's grounding fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    fingerprint: str
    source: FindingSrc
    analyzer: str | None = None
    category: Category
    severity: Severity
    path: str | None
    line: int | None
    end_line: int | None
    side: Side = "RIGHT"
    title: str  # <= 120 chars, no markdown
    rationale: str  # <= 800 chars
    evidence_quote: str | None  # must be a normalized substring of the cited lines (MOD-07 D2)
    suggested_fix: str | None  # replacement text for [line..end_line] (suggestion block)
    confidence: float  # 0..1, calibrated (MOD-07)
    grounded: bool = False  # set ONLY by the grounding verifier
    refs: list[str] = []  # CVE/OSV ids, rule ids, doc urls
    autofixable: bool = False
    # --- §12 additions (MOD-06, MOD-07) ------------------------------------
    rule_id: str | None = None
    extra: dict[str, Any] = {}
    objective: str = ""
    merged_from: list[str] = []
    anchor: Literal["exact", "reanchored", "clamped"] = "exact"
    critique: Literal["kept", "dropped", "skipped", "n/a"] = "n/a"


class TestCase(BaseModel):
    """One reported test case (MOD-00 §3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    nodeid: str
    outcome: Literal["passed", "failed", "error", "skipped", "xfail", "xpass"]
    duration_s: float
    message: str | None


class TestRun(BaseModel):
    """One test-suite execution (MOD-00 §3; §12 adds MOD-08's differential fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sha: str
    command: list[str]
    exit_code: int | None
    duration_s: float
    cases: list[TestCase]
    log_tail: str
    timed_out: bool
    cancelled: bool
    oom: bool
    runner: Literal["pytest", "unittest", "jest", "vitest", "go", "cargo", "custom"]
    # --- §12 additions (MOD-08, MOD-04, AUDIT C11) -------------------------
    side: Literal["base", "head", "patched", "probe", "revert"] = "head"
    selection: list[str] = []  # node ids (<= 200)
    attempt: int = 1
    source: Literal["sandbox", "artifact"] = "sandbox"  # artifact evidence is untrusted
    collection_error: str | None = None
    log_ref: str | None = None
    patch_digest: str | None = None


class Diagnosis(BaseModel):
    """Root-cause analysis of a failing test run (MOD-00 §3; §12 adds MOD-08's fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root_cause: RootCause
    confidence: float
    evidence: list[str]  # log lines / excerpts
    failing_on_head: list[str]
    failing_on_base: list[str]
    flaky: list[str]
    introduced_by_pr: bool | None
    summary: str
    # --- §12 additions (MOD-08) --------------------------------------------
    per_test: list[dict[str, Any]] = []  # §12: list[TestVerdict] — MOD-08 owns the shape
    deterministic: bool | None = None
    llm_agreed: bool | None = None
    skipped_reason: str | None = None


class FixProposal(BaseModel):
    """A fix the act engine could apply (MOD-00 §3; §12 adds MOD-09's fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[
        "ruff_safe_fix",
        "format",
        "unused_import",
        "missing_fixture",
        "typo_literal",
        "suggestion_only",
    ]
    finding_ids: list[str]
    patch: str  # unified diff, repo-relative paths
    files: list[str]
    changed_lines: int
    rationale: str
    # --- §12 additions (MOD-09) --------------------------------------------
    patch_digest: str = ""
    author: Literal["code", "llm"] = "code"
    target_tests: list[str] = []


class FixOutcome(BaseModel):
    """What actually happened to a proposal (MOD-00 §3; §12 adds MOD-09's routing fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    proposal_kind: str
    applied: bool
    tests_green_after: bool | None
    pushed: bool
    commit_sha: str | None
    target: Literal["pr_branch", "stacked_pr", "none"]
    reason: str
    # --- §12 additions (MOD-09) --------------------------------------------
    patch_digest: str = ""
    route: Literal["push", "stacked", "suggestion", "approval", "none"] = "none"
    stacked_pr: int | None = None
    test_call_id: str | None = None


class ReviewComment(BaseModel):
    """One inline comment of the pending review (MOD-00 §3; ``start_side`` per §12 MOD-07)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    line: int
    side: Side = "RIGHT"
    start_line: int | None = None
    body: str  # markdown; carries the hidden marker <!-- vigil:f=<finding_id> -->
    finding_ids: list[str]
    # --- §12 addition (MOD-07) ---------------------------------------------
    start_side: Side | None = None


class ReviewDraft(BaseModel):
    """The PENDING review to stage (MOD-00 §3; §12 adds MOD-03/MOD-09's fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    commit_id: str
    comments: list[ReviewComment]
    summary_md: str
    idem_key: str
    # --- §12 additions (MOD-03, MOD-09) ------------------------------------
    repo: str = ""
    pr: int = 0
    accept_heads: list[str] = []


class ReviewHandle(BaseModel):
    """The forge's handle on a staged review (MOD-00 §3; §12 adds MOD-03/MOD-09's fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    review_id: int | str
    state: Literal["PENDING", "SUBMITTED", "DISCARDED"]
    # --- §12 additions (MOD-03, MOD-09) ------------------------------------
    repo: str = ""
    pr: int = 0
    node_id: str = ""
    html_url: str = ""
    markers: dict[str, str] = {}  # §12 MOD-09: marker -> posted comment id, for reconcile


class RunSummary(BaseModel):
    """The end-of-run report (MOD-00 §3; ``contained`` per REVIEW R05)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    status: RunStatus
    trigger: Trigger
    findings: list[Finding]
    diagnosis: Diagnosis | None
    fixes: list[FixOutcome]
    review: ReviewHandle | None
    budget: BudgetSnapshot
    trace_path: str
    trace_head: str
    seal_sig: str | None
    reasons: list[str]  # why needs_human / degraded / aborted (+ "chaos_active")
    # --- §12 addition (REVIEW R05) -----------------------------------------
    contained: bool = False


# --------------------------------------------------------------------------- #
# §4 — tools: spec, call, result                                              #
# --------------------------------------------------------------------------- #


class ToolSpec(BaseModel):
    """A registered tool (MOD-00 §4; ``effect`` per §12 MOD-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str  # snake_case, globally unique
    capability: Capability
    blast: Blast
    reversible: bool
    idempotent: bool
    allowed_phases: frozenset[Phase]
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    timeout_s: float
    owner_module: str  # "MOD-09" etc.
    # --- §12 addition (MOD-01) ---------------------------------------------
    effect: Literal["none", "remote_marker", "remote_ref", "local"] = "none"


class ProposedCall(BaseModel):
    """A call the dispatcher is about to make (MOD-00 §4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    tool: str
    args: dict[str, Any]  # free-form JSON until ToolSpec.input_model validates it
    phase: Phase
    origin: Literal["code", "llm"]  # llm-originated calls get extra scrutiny (MOD-10 R-LLM)
    rationale: str  # shown on the dashboard "WHY" line
    plan_step: str | None  # id of the trusted-plan step this serves (MOD-11 L9)


class ToolResult(BaseModel):
    """The terminal record of a call (MOD-00 §4)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    status: ToolStatus
    payload: dict[str, Any] | None = None
    reason: str | None = None
    rule_id: str | None = None
    duration_ms: int = 0
    cost_usd: float = 0.0


# --------------------------------------------------------------------------- #
# §6 — policy contract                                                        #
# --------------------------------------------------------------------------- #


class PolicyFacts(BaseModel):
    """Typed facts a rule may read (§12 MOD-10/19; REVIEW R02, R07).

    ``policy/facts.py`` computes every one of them from typed inputs (patch bytes, the
    ``get_pr`` snapshot, sandbox caps) — never from prose (MOD-00 §6).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    head_exec_allowed: bool = True  # R-HEAD-EXEC (REVIEW R02)
    head_exec_unconfined: bool = False  # X8, the approvals fact
    is_fork: bool = False  # R-PUSH-FORK (AUDIT C17)
    base_is_default: bool = True  # R-PUSH-BASE
    patch_paths: list[str] = []
    patch_creates: list[str] = []
    patch_deletes: list[str] = []
    patch_mode_changes: list[str] = []
    patch_additions_only: bool = False
    pr_changed_files: int = 0
    conftest_chain: list[str] = []
    window_shas: list[str] = []  # MOD-19 on-call window
    revert_sha: str | None = None
    green_revert_digest: str | None = None
    revert_clean: bool | None = None


class PolicyContext(BaseModel):
    """Every input to a policy check (MOD-00 §6, extended per §12 MOD-10/11/15).

    Hard invariant: no field here, and no tool arg a rule reads, may be derived from
    untrusted text unless it was validated into a typed value first (T-10-07).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    phase: Phase
    repo: str
    pr: int
    # Parsed ``.vigil.toml`` from the BASE sha only. MOD-05 owns the typed shape; it is kept
    # as free-form JSON here because L0 may not import the config layer (MOD-00 §10).
    base_config: dict[str, Any]
    counters: dict[str, int]  # writes so far per tool (rate guards)
    tests_green_after_patch: bool | None
    trusted_plan: list[str]  # plan step ids from trusted inputs (MOD-11 L9)
    approvals: Any  # MOD-10 ApprovalStore: an L3 runtime object, not a serializable model
    # --- §12 additions (MOD-10, MOD-11, MOD-15) ----------------------------
    now_ms: int = 0
    facts: PolicyFacts = Field(default_factory=PolicyFacts)
    inflight: dict[str, str] = {}  # call_id -> tool, from InflightRegistry.snapshot()
    denied_digests: list[str] = []  # args digests denied so far (repeat-deny guard)
    #: The reviews THIS run staged. R-DISCARD (row 3) allows a withdrawal only of one of these.
    own_review_ids: list[str] = []
    #: The shas a call's `sha` argument may name. R-TARGET (row 6) compares against these; without
    #: them the rule denies every sha-bearing tool, because an absent fact cannot match.
    base_sha: str = ""
    head_sha: str = ""
    merge_base_sha: str = ""

    #: Plan step id -> the tools that step may use. MOD-10 row 8 (R-PLAN) needs the per-step
    #: membership, not just the id list: checking only that the step exists would let a call
    #: smuggle an arbitrary tool through a step that never declared it.
    plan_tools: dict[str, list[str]] = {}

    #: How many reviews this run has already put on this head revision. Row 29
    #: (R-REVIEW-ONCE) denies the second, which is what makes "one review per head" true
    #: rather than merely intended. Counted from the run's own typed counters (I9), so the
    #: decision never depends on a forge call.
    reviews_on_head: int = 0

    #: How many reviews this run has STAGED. Separate from `reviews_on_head`, which counts those
    #: already submitted: conflating them denied the submit of the review the run had just staged.
    staged_reviews: int = 0
    #: The review comment cap. Row 30 (R-REVIEW-SIZE) denies a review larger than this rather
    #: than truncating it: a silently truncated review is not the review the agent wrote.
    max_comments: int = 25
    arg_facts: dict[str, Any] = {}
    # MOD-10 row 12 (R-EXEC-NOSANDBOX) reads facts.sandbox_kind, but that fact is MOD-08's
    # SandboxCaps rather than a PolicyFacts field. It is declared here as a typed policy input so
    # the guard is reachable; "none" means no usable sandbox, so exec must be denied. The default is
    # "none": it was "docker", which declared a container that might not exist (RunContext now
    # reports the sandbox actually attached).
    sandbox_kind: str = "none"  # §12: ArgFacts — MOD-11 owns the shape
    degraded: bool = False  # R-DEGRADED (MOD-15)


class PolicyDecision(BaseModel):
    """The verdict for one proposed call (MOD-00 §6; §12 adds MOD-10's fields)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Decision
    rule_id: str
    reason: str
    evaluated: list[str]  # rules checked, in order
    # --- §12 additions (MOD-10) --------------------------------------------
    args_digest: str = ""  # sha256 hex of canon(args)
    grant_jti: str | None = None  # approval-grant id, when REQUIRE_APPROVAL was satisfied
    policy_version: str = ""

    @model_validator(mode="after")
    def _evaluated_ends_with_rule(self) -> PolicyDecision:
        """Enforce §12 MOD-10's invariant ``evaluated[-1] == rule_id``."""
        if self.evaluated and self.evaluated[-1] != self.rule_id:
            msg = "evaluated[-1] must equal rule_id (MOD-00 §12, MOD-10)"
            raise ValueError(msg)
        return self


# --------------------------------------------------------------------------- #
# §12 — registered extensions that are models of their own                    #
# --------------------------------------------------------------------------- #


class RunState(BaseModel):
    """Run-scoped state: MOD-01 §4.2 base fields plus the §12 MOD-05/06/08/09/10/19 extensions.

    Frozen, and patched only through ``PhaseOutcome`` / ``model_copy(update=...)`` -- never by
    assigning to ``ctx.state.*``. MOD-01 §4.2.R rule 1: every field here is either in at least one
    ``WRITABLE`` set or in :data:`ORCHESTRATOR_ONLY`, and ``T-01-37`` asserts it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # -- MOD-01 §4.2 base fields ------------------------------------------------
    phase: Phase = "INIT"
    base_sha: str | None = None
    base_config: dict[str, Any] | None = None  # RepoConfig snapshot (MOD-05 owns the parser)
    plan: list[dict[str, Any]] = []  # trusted PlanStep list; ids feed PolicyContext.trusted_plan
    pr: PRSnapshot | None = None  # CommentableIndex is rebuilt on load, never stored
    fragments: list[Fragment] = []  # texts stored; quarantined stubs kept
    findings: list[Finding] = []
    test_runs: list[TestRun] = []
    diagnosis: Diagnosis | None = None
    fixes: list[FixOutcome] = []
    review: ReviewHandle | None = None
    verify_done: bool = False
    verify_skipped: bool = False
    review_only: bool = False
    partial: bool = False  # budget exhaustion happened
    escalation: str | None = None  # reason -> status needs_human
    reasons: list[str] = []  # appended, never removed (status rationale)
    degraded_caps: list[str] = []  # "llm", "verify", "forge_write", ...
    fatal: bool = False  # orchestrator only, never patchable
    counters: dict[str, int] = {}  # successful writes per tool (PolicyContext.counters)
    visited: list[Phase] = []  # phase history (invariants I5/I8)

    # -- §12 registered extensions ---------------------------------------------
    gather: dict[str, Any] = {}  # MOD-05: gather summary (fragments, links, caps)
    codeowners: list[str] = []  # MOD-09: reviewers resolved from CODEOWNERS
    answer: str | None = None  # MOD-09: the human answer to a posted question
    verify_caps: dict[str, Any] = {}  # MOD-08: SandboxCaps snapshot
    analyzer_stats: dict[str, Any] = {}  # MOD-06: per-analyzer counters
    size_label: str | None = None  # MOD-06: "size/S" .. "size/XL"
    green_patch_digest: str | None = None  # MOD-10: ORCHESTRATOR_ONLY (mark_green writes it)
    oncall: dict[str, Any] | None = None  # MOD-19: on-call window state
